# Copyright 2026 The neorc Authors
# SPDX-License-Identifier: Apache-2.0

"""Fixtures shared by every package's tests.

They live at the root because pytest and mypy see the whole repository as one
run, and two directories cannot both hold a module called ``conftest``.

A manager is served as standalone neorc composes it: its routes under
``/neorc/``, guarded by oneberth-access on a stand-in identity provider
(``oneberth_access.testing``). That provider signs the tokens the tests send.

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
import tempfile
import uuid
from collections.abc import AsyncIterator, Iterable, Iterator, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pytest

from neorc_core import (
    Manager,
    ManagerClient,
    QueueKind,
    Role,
    TaskNotFoundError,
)
from neorc_core.local import MemoryStore, MemoryTaskNotifier

if TYPE_CHECKING:
    import httpx
    from fastapi import FastAPI
    from oneberth_access import Access
    from oneberth_access.testing import StandInProvider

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


# A manager as standalone neorc composes it, and the credentials its callers send.

PUBLIC_URL = "http://127.0.0.1:8000"
"""The public URL of a manager composed in process."""

TEST_QUEUES = (
    "default",
    "voice",
    "other",
    "scoring",
    "elsewhere",
    "editors",
    "reviews",
    "approvals",
    "typo",
    "gone",
)
"""The queues whose workers and responders the tests' policy gives a role."""

_POLICIES = tempfile.TemporaryDirectory(prefix="neorc-policies-")


def policy_file(queues: Iterable[str] = TEST_QUEUES) -> Path:
    """neorc's default policy in a file, with the roles of ``queues``.

    A token's group is a role's name, so the file maps no group.
    """
    from neorc import default_policy

    path = Path(_POLICIES.name) / f"{uuid.uuid4().hex}.csv"
    path.write_text(default_policy(queues) + ANY_QUEUE_ROLES)
    return path


ANY_QUEUE_ROLES = """
# For a test's worker or responder of a queue the policy names no role for.
p, test/worker, neorc/queue, work
p, test/responder, neorc/queue, respond
"""


def stand_in_access(
    public_url: str = PUBLIC_URL,
    *,
    queues: Iterable[str] = TEST_QUEUES,
    idp: StandInProvider | None = None,
) -> tuple[Access, StandInProvider]:
    """oneberth-access on a stand-in identity provider, and that provider.

    The provider signs the tokens the tests send: ``person_token`` and
    ``service_token`` make them. ``idp`` is a provider made already, which a
    second manager of one deployment trusts too.
    """
    from oneberth_access import Access
    from oneberth_access.testing import StandInProvider

    idp = StandInProvider() if idp is None else idp
    config = idp.config(public_url, policy_file(queues))
    return Access(config, transport=idp.transport), idp


def built(
    database_url: str | None = None,
    *,
    public_url: str = PUBLIC_URL,
    idp: StandInProvider | None = None,
    **options: Any,
) -> FastAPI:
    """``neorc.manager.build_app`` on a stand-in identity provider.

    Its provider is ``provider_of(app)``.
    """
    from neorc.manager import build_app

    access, idp = stand_in_access(public_url, idp=idp)
    app = build_app(database_url, access=access, **options)
    app.state.idp = idp
    return app


async def composed(
    manager: Manager,
    *,
    public_url: str = PUBLIC_URL,
    long_poll_timeout: float = 2,
    interface: Path | None = None,
    queues: Iterable[str] = TEST_QUEUES,
) -> FastAPI:
    """Standalone neorc around ``manager``, on a stand-in identity provider.

    Start it with ``started(app)``. Its provider is ``provider_of(app)``.
    """
    from neorc.manager import compose, new_manager_webapp

    access, idp = stand_in_access(public_url, queues=queues)
    webapp = new_manager_webapp(
        access.policy, manager=manager, long_poll_timeout=long_poll_timeout
    )
    app = compose(webapp, access, interface=interface)
    app.state.idp = idp
    return app


def started(app: FastAPI) -> AbstractAsyncContextManager[None]:
    """The application's lifespan: its manager started, for the block."""
    return cast("AbstractAsyncContextManager[None]", app.router.lifespan_context(app))


def provider_of(app: FastAPI) -> StandInProvider:
    """The stand-in identity provider ``app`` trusts."""
    idp: StandInProvider = app.state.idp
    return idp


TOKEN_SECONDS = 3600


async def person_token(app: FastAPI, subject: str = "ada", name: str = "Ada") -> str:
    """An access token of a person who holds ``neorc/user``, Ada by default, as
    a script of theirs sends it."""
    return provider_of(app).access_token(
        subject, lifetime=TOKEN_SECONDS, name=name, groups=[Role.USER.value]
    )


async def service_token(
    app: FastAPI, role: Role, queue: str | None = None, *, name: str | None = None
) -> str:
    """An access token of a service that holds ``role``, on ``queue`` for a
    worker or a responder, as the identity provider issues one to its client."""
    from neorc._roles import queue_role

    if queue is None:
        held = role.value
    elif queue in TEST_QUEUES:
        held = queue_role(role, queue)
    else:  # a queue the policy names no role for: the manager's own refusal
        held = f"test/{role.value.removeprefix('neorc/')}"
    client = name or (
        f"{role.value.removeprefix('neorc/')}-{queue or 'any'}-{uuid.uuid4().hex[:6]}"
    )
    return provider_of(app).access_token(
        client, lifetime=TOKEN_SECONDS, cid=client, name=client, groups=[held]
    )


async def sign_in(
    client: httpx.AsyncClient, app: FastAPI, subject: str = "ada", name: str = "Ada"
) -> None:
    """Sign a person in through the stand-in provider, as a browser would.
    ``client`` holds the session cookie afterwards."""
    idp = provider_of(app)
    origin = f"{client.base_url.scheme}://{client.base_url.netloc.decode()}"
    login = await client.get(f"{origin}/auth/login/{idp.provider.id}")
    assert login.status_code == 302, login.text
    callback = idp.authorize(
        login.headers["location"], sub=subject, name=name, groups=[Role.USER.value]
    )
    answer = await client.get(callback)
    assert answer.status_code == 303, answer.text


@dataclass(frozen=True)
class Tokens:
    """A token for each process of a deployment, of its role, as roles.md has it."""

    ci: str
    """Uploads flows."""
    scheduler: str
    user: str
    """Starts runs and watches them: a person's own token, as their script sends."""
    workers: Mapping[str, str]
    """A worker token per queue, for that queue alone."""


async def role_tokens(app: FastAPI, queues: Iterable[str]) -> Tokens:
    """A token of each role, and a worker token per queue."""
    ci = await service_token(app, Role.CI)
    scheduler = await service_token(app, Role.SCHEDULER)
    user = await person_token(app)
    workers = {}
    for queue in queues:
        workers[queue] = await service_token(app, Role.WORKER, queue)
    return Tokens(ci, scheduler, user, workers)


_WORKER_PATHS = re.compile(r"/(?:queues/(?P<queue>[^/]+)|tasks/(?P<task>[^/]+))/")


def role_tokens_transport(
    app: FastAPI,
    manager: Manager | None = None,
    *,
    expect: str | None = None,
) -> httpx.AsyncBaseTransport:
    """A transport onto ``app`` that sends each request with a token of a role
    that may make it; see ``RoleTokens``.

    ``manager`` says which queue a task named by id is on; without it, a
    worker's request about a task is sent with a token of ``default``.
    """
    import httpx

    class RoleTokens(httpx.AsyncBaseTransport):
        """Sends each request on with a token of the role that may make it.

        A deployment gives each process a token of its own role; a test drives
        every request through one client, so here the role is picked per
        request, as the manager's routes say: a worker's for the queue in the
        path, or the queue of the task named. With ``expect``, every request
        must arrive carrying that one token, which is swapped.
        """

        def __init__(self) -> None:
            self._inner = httpx.ASGITransport(app=app)
            self._tokens: dict[tuple[Role, str | None], str] = {}

        async def _token(self, role: Role, queue: str | None = None) -> str:
            if (role, queue) not in self._tokens:
                if role is Role.USER:
                    self._tokens[role, queue] = await person_token(app)
                else:
                    self._tokens[role, queue] = await service_token(app, role, queue)
            return self._tokens[role, queue]

        async def _role_token(self, request: httpx.Request) -> str:
            path, method = request.url.path.removeprefix("/neorc"), request.method
            if path.startswith("/queues/") and method == "PUT":
                return await self._token(Role.CI)
            worker = _WORKER_PATHS.match(path + "/")
            if worker and worker["queue"] and not path.endswith("/recent"):
                if path.endswith("/pending"):
                    return await self._token(Role.RESPONDER, worker["queue"])
                return await self._token(Role.WORKER, worker["queue"])
            if worker and worker["task"] and method == "POST":
                if path.endswith("/complete"):
                    return await self._token(Role.USER)
                queue = "default"
                with contextlib.suppress(ValueError, TaskNotFoundError):
                    if manager is not None:
                        task = await manager.get_task(uuid.UUID(worker["task"]))
                        queue = task.queue
                return await self._token(Role.WORKER, queue)
            if path == "/flows" and method == "POST":
                return await self._token(Role.CI)
            if (
                path.startswith("/runs/")
                and method == "POST"
                and not path.endswith("/cancel")
            ):
                return await self._token(Role.SCHEDULER)
            return await self._token(Role.USER)

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if expect is not None:
                assert request.headers.get("authorization") == f"Bearer {expect}"
            token = await self._role_token(request)
            request.headers["authorization"] = f"Bearer {token}"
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
    client sends the token of its role: the client yielded a user's, and a
    CI token for uploads.
    """
    from neorc.http import HttpManagerClient, HttpQueueClient
    from neorc_core import Scheduler, Worker

    def token(role: str, queue: str | None = None) -> str | None:
        if tokens is None:
            return None
        return tokens.workers[queue] if queue is not None else getattr(tokens, role)

    class Deploying(HttpManagerClient):
        """A person's client, uploading as CI/CD does, with CI's token."""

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
