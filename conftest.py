# Copyright 2026 The neorc Authors
# SPDX-License-Identifier: Apache-2.0

"""Fixtures shared by every package's tests.

They live at the root because pytest and mypy see the whole repository as one
run, and two directories cannot both hold a module called ``conftest``.

A manager is served as ``neorc.manager.build_app`` builds it, with its routes
under ``/neorc/``. People sign in through the stand-in identity provider of
``oneberth_access.testing``, in memory, and programs call with the secret of
a caller.

The Postgres fixtures run against a real server. Point
``NEORC_TEST_DATABASE_URL`` at one to use your own; otherwise a private server
is started for the session with ``pgserver``, so a plain ``uv sync && uv run
pytest`` needs no Docker and no system Postgres. Where neither is possible,
those tests skip.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import sys
import uuid
from collections.abc import AsyncIterator, Iterable, Iterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from neorc_core import (
    Manager,
    ManagerClient,
    Permission,
    QueueAction,
    QueueKind,
    TaskNotFoundError,
    queue_permission,
)
from neorc_core.local import MemoryStore, MemoryTaskNotifier

if TYPE_CHECKING:
    import httpx
    from fastapi import FastAPI
    from oneberth_access import Access, Roles
    from oneberth_access.testing import StandInIdentityProvider

    from neorc.postgres import PostgresStore, PostgresTaskNotifier

# Before a test module imports the contract suites, so their asserts explain a
# failure the way asserts in test modules do.
pytest.register_assert_rewrite("neorc_core.testing.contracts")
pytest.register_assert_rewrite("neorc_core.testing.examples")

DATABASE_URL_ENV = "NEORC_TEST_DATABASE_URL"


@pytest.fixture
def manager() -> Manager:
    """A manager on the memory store, holding nothing."""
    return Manager(
        MemoryStore(
            queues=dict.fromkeys(
                (
                    "default",
                    "voice",
                    "other",
                    "scoring",
                    "elsewhere",
                ),
                QueueKind.WORKER,
            )
        ),
        tasks=MemoryTaskNotifier(),
        events=MemoryTaskNotifier(),
    )


@pytest.fixture(scope="session")
def database_url(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """A Postgres to test against, from the environment or started for us."""
    configured = os.environ.get(DATABASE_URL_ENV)
    if configured:
        yield configured
        return

    pgserver = pytest.importorskip(
        "pgserver", reason=f"no Postgres: set {DATABASE_URL_ENV} or install pgserver"
    )
    data_dir: Path = tmp_path_factory.mktemp("pgdata")
    server = pgserver.get_server(str(data_dir), cleanup_mode="stop")
    try:
        yield str(server.get_uri())
    finally:
        server.cleanup()


@pytest.fixture
async def pg_schema(database_url: str) -> str:
    """The database URL, its neorc tables created and emptied."""
    from neorc.postgres import create_schema
    from neorc.postgres._driver import connected
    from neorc.postgres._schema import TABLES

    await create_schema(database_url)
    async with connected(database_url) as conn:
        await conn.execute(f"TRUNCATE {', '.join(TABLES)}")
    return database_url


async def declare_queues(
    database_url: str, *names: str, kind: QueueKind = QueueKind.WORKER
) -> None:
    """Declare queues on the database, as ``neorc queues declare`` does."""
    from neorc.postgres import PostgresStore

    async with PostgresStore(database_url, max_size=1) as store:
        for name in names:
            await store.declare_queue(name, kind)


@pytest.fixture
async def pg_store(pg_schema: str) -> AsyncIterator[PostgresStore]:
    """An open store for flows on empty flow tables."""
    from neorc.postgres import PostgresStore

    async with PostgresStore(pg_schema) as store:
        yield store


@pytest.fixture
async def pg_notifier(database_url: str) -> AsyncIterator[PostgresTaskNotifier]:
    from neorc.postgres import PostgresTaskNotifier

    async with PostgresTaskNotifier(database_url) as notifier:
        yield notifier


# A manager on a real socket, and the examples deployed against it.

EXAMPLES = Path(__file__).parent / "examples"


def free_port() -> int:
    import socket

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port: int = probe.getsockname()[1]
        return port


@asynccontextmanager
async def serve_app(app: Any, *, port: int | None = None) -> AsyncIterator[str]:
    """Serve an ASGI app on uvicorn, at ``port`` or a free one, for the block.

    Yields its address. A port chosen first lets an app be told its own
    address before it is served, as a public URL is.
    """
    import uvicorn

    port = free_port() if port is None else port
    config = uvicorn.Config(
        app, host="127.0.0.1", port=port, log_level="warning", lifespan="on"
    )
    server = uvicorn.Server(config)
    serving = asyncio.create_task(server.serve())
    try:
        async with asyncio.timeout(20):
            while not server.started:
                await asyncio.sleep(0.05)
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(20):
                await serving


@pytest.fixture
def own_tasks_module(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Each example has a ``tasks`` module: import this one's, not another's."""
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.delitem(sys.modules, "tasks", raising=False)
    yield
    sys.modules.pop("tasks", None)


# A manager on oneberth-access, and the credentials its callers send.

PUBLIC_URL = "http://127.0.0.1:8000"
"""The public URL of a manager built in process."""

TEST_QUEUES = (
    "default",
    "voice",
    "other",
    "scoring",
    "elsewhere",
    "editors",
    "editors_e",
    "billing",
    "reviews",
    "slow",
    "typo",
    "a",
    "a.b",
    "no",
    "nobody",
    "gpu",
)
"""The queues a test may name; each has a worker caller and a responder caller."""

USER_PERMISSIONS = frozenset(
    {
        Permission.FLOWS_READ,
        Permission.RUNS_START,
        Permission.RUNS_READ,
        Permission.RUNS_CANCEL,
        Permission.RUNS_RETRY,
        Permission.EVENTS_READ,
        Permission.QUEUES_READ,
        Permission.TASKS_COMPLETE,
    }
)
"""What a person holds, as the roles file of examples/manager gives it."""

CI = "ci"
SCHEDULER = "scheduler"
TRIGGER = "bookings-webhook"
SCRIPT = "script"
"""A program a person runs, calling with the permissions of a person."""


def worker(queue: str) -> str:
    """The caller of a worker of ``queue``."""
    return f"worker-{queue}"


def responder(queue: str) -> str:
    """The caller of a responder of ``queue``."""
    return f"responder-{queue}"


def secret_of(caller: str) -> str:
    """The secret of a caller of the test's manager: 32 characters or more."""
    return f"the secret of {caller}".ljust(40, ".")


def neorc_roles() -> Roles:
    """The roles of the test's manager: docs/specs/roles.md, with a worker role
    and a responder role for every queue of ``TEST_QUEUES``."""
    from oneberth_access import Role, Roles

    roles = [
        Role("user", frozenset(USER_PERMISSIONS)),
        Role("script", frozenset(USER_PERMISSIONS), applications=frozenset({SCRIPT})),
        Role(
            "ci",
            frozenset({Permission.FLOWS_UPLOAD, Permission.QUEUES_DECLARE}),
            applications=frozenset({CI}),
        ),
        Role(
            "scheduler",
            frozenset(
                {
                    Permission.FLOWS_READ,
                    Permission.RUNS_READ,
                    Permission.RUNS_SCHEDULE,
                    Permission.EVENTS_READ,
                }
            ),
            applications=frozenset({SCHEDULER}),
        ),
        Role(
            "external-trigger",
            frozenset({Permission.RUNS_START}),
            applications=frozenset({TRIGGER}),
        ),
    ]
    for queue in TEST_QUEUES:
        roles += [
            Role(
                worker(queue),
                frozenset({queue_permission(queue, QueueAction.WORK)}),
                applications=frozenset({worker(queue)}),
            ),
            Role(
                responder(queue),
                frozenset({queue_permission(queue, QueueAction.RESPOND)}),
                applications=frozenset({responder(queue)}),
            ),
        ]
    return Roles(tuple(roles), default_role="user")


def callers() -> list[str]:
    """Every caller of the test's manager."""
    queued = [each(queue) for queue in TEST_QUEUES for each in (worker, responder)]
    return [CI, SCHEDULER, TRIGGER, SCRIPT, *queued]


def access_for(idp: StandInIdentityProvider, public_url: str = PUBLIC_URL) -> Access:
    """oneberth-access on the stand-in identity provider, with the test's roles
    and callers."""
    from oneberth_access import Access

    config = idp.config(
        public_url,
        roles=neorc_roles(),
        callers={name: secret_of(name) for name in callers()},
    )
    return Access(config, transport=idp.transport)


def served(
    manager: Manager | None = None,
    *,
    public_url: str = PUBLIC_URL,
    long_poll_timeout: float = 2,
    ui: Path | None = None,
    **where: Any,
) -> FastAPI:
    """``manager``'s application, on a stand-in identity provider of its own,
    kept in ``app.state.idp``. Without ``manager``, ``where`` names the
    database, as ``build_app`` takes it.

    Start it with ``running``.
    """
    from oneberth_access.testing import StandInIdentityProvider

    from neorc.manager import build_app

    idp = StandInIdentityProvider()
    app = build_app(
        access_for(idp, public_url),
        manager=manager,
        long_poll_timeout=long_poll_timeout,
        ui=ui,
        **where,
    )
    app.state.idp = idp
    return app


@asynccontextmanager
async def running(app: FastAPI) -> AsyncIterator[FastAPI]:
    """The application started, as a server starts it, for the block."""
    async with app.router.lifespan_context(app):
        yield app


async def sign_in(
    app: FastAPI,
    *,
    public_url: str = PUBLIC_URL,
    subject: str = "ada",
    name: str = "Ada Lovelace",
    groups: Iterable[str] = (),
) -> str:
    """The ``cookie`` header of a person signed in at the stand-in identity
    provider, Ada by default, as a browser holds it."""
    import httpx

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=public_url
    ) as browser:
        login = await browser.get("/auth/login")
        assert login.status_code == 302, login.text
        callback = app.state.idp.authorize(
            login.headers["location"], sub=subject, name=name, groups=list(groups)
        )
        done = await browser.get(callback)
        assert done.status_code == 303, done.text
        return "; ".join(f"{name}={value}" for name, value in browser.cookies.items())


def as_person(cookie: str, public_url: str = PUBLIC_URL) -> dict[str, str]:
    """The headers of a browser's request with the session ``cookie``: a write
    names the manager's own origin."""
    return {"cookie": cookie, "origin": public_url}


@dataclass(frozen=True)
class Tokens:
    """A secret for each program of a deployment, of its role, as roles.md has it."""

    ci: str
    """Uploads flows."""
    scheduler: str
    user: str
    """Starts runs and watches them: a program with a person's permissions."""
    workers: Mapping[str, str]
    """A worker secret per queue."""


def role_tokens(queues: Iterable[str]) -> Tokens:
    """The secret of each role's caller, and a worker's per queue."""
    return Tokens(
        secret_of(CI),
        secret_of(SCHEDULER),
        secret_of(SCRIPT),
        {queue: secret_of(worker(queue)) for queue in queues},
    )


_WORKER_PATHS = re.compile(r"/(?:queues/(?P<queue>[^/]+)|tasks/(?P<task>[^/]+))/")


def role_tokens_transport(
    app: FastAPI,
    manager: Manager | None = None,
    *,
    expect: str | None = None,
    public_url: str = PUBLIC_URL,
) -> httpx.AsyncBaseTransport:
    """A transport onto ``app`` that sends each request as a caller that may
    make it; see ``RoleTokens``.

    ``manager`` says which queue a task named by id is on; without it, a
    worker's request about a task is sent as a worker of ``default``.
    """
    import httpx

    class RoleTokens(httpx.AsyncBaseTransport):
        """Sends each request on as the caller that may make it.

        A deployment gives each program a secret of its own; a test drives
        every request through one client, so here the caller is picked per
        request, as the manager's routes say: a worker of the queue in the
        path, or of the queue of the task named. A person's request carries
        Ada's session cookie. With ``expect``, every request must arrive
        carrying that one secret, which is swapped.
        """

        def __init__(self) -> None:
            self._inner = httpx.ASGITransport(app=app)
            self._cookie: str | None = None

        async def _caller(self, request: httpx.Request) -> str | None:
            """The caller of a request, or ``None`` for a person."""
            path, method = request.url.path.removeprefix("/neorc"), request.method
            if path.startswith("/queues/") and method == "PUT":
                return CI
            found = _WORKER_PATHS.match(path + "/")
            if found and found["queue"] and not path.endswith("/recent"):
                if path.endswith("/pending"):
                    return responder(found["queue"])
                return worker(found["queue"])
            if found and found["task"] and method == "POST":
                if path.endswith("/complete"):
                    return None
                queue = "default"
                with contextlib.suppress(ValueError, TaskNotFoundError):
                    if manager is not None:
                        task = await manager.get_task(uuid.UUID(found["task"]))
                        queue = task.queue
                return worker(queue)
            if path == "/flows" and method == "POST":
                return CI
            if (
                path.startswith("/runs/")
                and method == "POST"
                and not path.endswith(("/cancel", "/retry"))
            ):
                return SCHEDULER
            return None

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if expect is not None:
                assert request.headers.get("authorization") == f"Bearer {expect}"
            caller = await self._caller(request)
            if caller is None:
                if self._cookie is None:
                    self._cookie = await sign_in(app, public_url=public_url)
                request.headers.pop("authorization", None)
                request.headers.update(as_person(self._cookie, public_url))
            else:
                request.headers["authorization"] = f"Bearer {secret_of(caller)}"
            return await self._inner.handle_async_request(request)

    return RoleTokens()


@asynccontextmanager
async def deployed_example(
    manager_address: str,
    example: str,
    queues: list[str],
    *,
    scheduler: bool = True,
    tokens: Tokens | None = None,
) -> AsyncIterator[ManagerClient]:
    """A scheduler and a worker per queue on the HTTP clients, for the block.

    The client yielded reaches the same manager, to upload and start runs.
    Without ``scheduler``, only the workers: for more workers beside a block
    that already runs the deployment's one scheduler. With ``tokens``, each
    client sends the secret of its role: the client yielded a user's, and
    CI's for uploads.
    """
    from neorc.http import HttpManagerClient, HttpQueueClient
    from neorc_core import Scheduler, Worker

    def token(role: str, queue: str | None = None) -> str | None:
        if tokens is None:
            return None
        return tokens.workers[queue] if queue is not None else getattr(tokens, role)

    class Deploying(HttpManagerClient):
        """A person's script, uploading as CI/CD does, with CI's secret."""

        def __init__(self, uploader: HttpManagerClient) -> None:
            super().__init__(manager_address, poll_timeout=2, token=token("user"))
            self._uploader = uploader

        async def upload_flows(self, contents: Any) -> list[bool]:
            return await self._uploader.upload_flows(contents)

    async with contextlib.AsyncExitStack() as stack:
        uploader = await stack.enter_async_context(
            HttpManagerClient(manager_address, poll_timeout=2, token=token("ci"))
        )
        client = await stack.enter_async_context(Deploying(uploader))
        schedulers = []
        if scheduler:
            schedulers.append(
                Scheduler(
                    await stack.enter_async_context(
                        HttpManagerClient(
                            manager_address, poll_timeout=2, token=token("scheduler")
                        )
                    ),
                    poll_timeout=2,
                )
            )
        workers = [
            Worker(
                await stack.enter_async_context(
                    HttpQueueClient(
                        manager_address, poll_timeout=2, token=token("worker", queue)
                    )
                ),
                queue=queue,
                code_location=EXAMPLES / example,
                poll_timeout=2,
                lease_seconds=5,
            )
            for queue in queues
        ]
        running = [asyncio.create_task(s.run()) for s in schedulers]
        running += [asyncio.create_task(worker.run()) for worker in workers]
        try:
            yield client
        finally:
            for s in schedulers:
                s.stop()
            for worker in workers:
                worker.stop()
            await asyncio.wait_for(
                asyncio.gather(*running, return_exceptions=True), timeout=30
            )
