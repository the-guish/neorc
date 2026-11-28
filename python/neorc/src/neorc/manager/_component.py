# Copyright 2026 The neorc Authors
# SPDX-License-Identifier: Apache-2.0

"""The manager as a part of a FastAPI application.

``ManagerWebapp`` holds the manager's routes and what the manager starts and
stops: its stores, its notifiers and, if asked, a scheduler. A backend serves
it under ``/neorc/``: alone in standalone neorc (``_service.py``), or beside
another application's routes, as a host composes it. oneberth-access is
installed on the application, and its policy decides what each caller may do.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from dataclasses import dataclass

from fastapi import APIRouter, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from oneberth_access import Refusal

from neorc._errors import error_body, status_of
from neorc._roles import Decisions
from neorc.manager import _routes
from neorc_core import Manager, NeorcError, Scheduler
from neorc_core.local import DirectManagerClient, MemoryTaskNotifier

NAME = "neorc"
"""The first segment of the manager's addresses: ``/neorc/``."""

DEFAULT_LONG_POLL_TIMEOUT = 25.0
"""How long a receive waits before answering "nothing yet".

Must stay under the idle timeout of any proxy in front of the service; a worker
that hits it simply asks again.
"""

SCHEDULER_POLL_SECONDS = 30.0
"""How long the scheduler a manager runs waits for events before it asks again."""

_log = logging.getLogger("neorc.manager")

ManagerSource = Callable[[], AbstractAsyncContextManager[Manager]]
"""What opens a manager on its stores for the life of the backend."""


@dataclass(frozen=True)
class ManagerWebapp:
    """The manager's routes, and what it starts and stops.

    A host adds the routes with ``install``, enters ``lifespan`` in its own
    application's lifespan, and calls ``stop_waiting`` when it begins to stop,
    so that no long poll holds the server.
    """

    router: APIRouter
    lifespan: Callable[[], AbstractAsyncContextManager[None]]
    """Opens the manager's stores, and closes them. Entered once."""
    healthy: Callable[[], bool]
    """Whether the manager is started."""
    stop_waiting: Callable[[], None]
    """End the long polls: they answer "nothing yet"."""

    def install(self, app: FastAPI, prefix: str = f"/{NAME}") -> None:
        """Add the routes under ``prefix``, and the answers of neorc's errors.

        oneberth-access is installed on ``app`` too, by the host: the routes
        ask it who the caller is. A request FastAPI cannot read, such as an
        id that is no UUID, then answers in the shape of every refusal, on
        every route of ``app``.
        """
        app.include_router(self.router, prefix=prefix)
        app.add_exception_handler(NeorcError, _neorc_error)
        app.add_exception_handler(RequestValidationError, _invalid_request)


async def _neorc_error(request: Request, error: Exception) -> JSONResponse:
    assert isinstance(error, NeorcError)
    return JSONResponse(error_body(error), status_code=status_of(error))


async def _invalid_request(request: Request, error: Exception) -> JSONResponse:
    """A path or a query FastAPI cannot read, in the shape of every refusal."""
    assert isinstance(error, RequestValidationError)
    problems = "; ".join(
        f"{'.'.join(str(part) for part in problem.get('loc', ()))}: "
        f"{problem.get('msg')}"
        for problem in error.errors()
    )
    return JSONResponse(
        {"error": "InvalidValueError", "detail": problems or "invalid request"},
        status_code=422,
    )


def new_manager_webapp(
    policy: Decisions,
    *,
    database_url: str | None = None,
    database_file: str | os.PathLike[str] | None = None,
    manager: Manager | None = None,
    create_schema: bool = False,
    scheduler: bool = False,
    long_poll_timeout: float = DEFAULT_LONG_POLL_TIMEOUT,
) -> ManagerWebapp:
    """The manager, for a FastAPI application that oneberth-access guards.

    ``policy`` is what each role may do: ``Access.policy`` of the application.

    Name one place for the manager's records: ``database_url``, a PostgreSQL
    database; ``database_file``, a SQLite file, created with its tables if it
    is new; or ``manager``, a manager on stores the caller opens and closes,
    as a test's memory store. With ``create_schema``, the tables of a
    PostgreSQL database are created at the start.

    With ``scheduler``, a scheduler runs in the backend's process too, as a
    backend that composes neorc does. A deployment runs one scheduler.

    Raises ``ValueError`` unless exactly one place is named.
    """
    named = [database_url is not None, database_file is not None, manager is not None]
    if named.count(True) != 1:
        raise ValueError(
            "a manager keeps its records in one place: a database URL, a SQLite "
            "file, or a manager given"
        )
    source: ManagerSource
    if database_url is not None:
        source = _on_postgres(database_url, create_schema=create_schema)
    elif database_file is not None:
        source = _on_sqlite(database_file)
    else:
        assert manager is not None
        source = _given(manager)
    return manager_webapp(
        source, policy, scheduler=scheduler, long_poll_timeout=long_poll_timeout
    )


def manager_webapp(
    source: ManagerSource,
    policy: Decisions,
    *,
    scheduler: bool = False,
    long_poll_timeout: float = DEFAULT_LONG_POLL_TIMEOUT,
) -> ManagerWebapp:
    """The webapp around the manager ``source`` opens when the backend starts."""
    running: list[Manager] = []
    stops: list[asyncio.Event] = []

    def unavailable() -> Refusal:
        return Refusal(503, "Unavailable", "the manager is starting or stopping")

    def current() -> Manager:
        if not running:
            raise unavailable()
        return running[0]

    def stopping() -> asyncio.Event:
        if not stops:
            raise unavailable()
        return stops[0]

    router = _routes.routes_for(
        _routes.ManagerState(current, long_poll_timeout, stopping, policy)
    )

    @asynccontextmanager
    async def lifespan() -> AsyncIterator[None]:
        async with AsyncExitStack() as stack:
            manager = await stack.enter_async_context(source())
            if scheduler:
                await stack.enter_async_context(_scheduling(manager))
            running.append(manager)
            stops.append(asyncio.Event())
            try:
                yield
            finally:
                stops[0].set()
                running.clear()
                stops.clear()

    def stop_waiting() -> None:
        # The backend stops: the long polls end while the listener still
        # serves, so the server does not wait them out.
        if stops:
            stops[0].set()

    return ManagerWebapp(
        router=router,
        lifespan=lifespan,
        healthy=lambda: bool(running),
        stop_waiting=stop_waiting,
    )


@asynccontextmanager
async def _scheduling(manager: Manager) -> AsyncIterator[None]:
    """A scheduler on ``manager``, in this process, for the block."""
    moving = Scheduler(
        DirectManagerClient(manager), poll_timeout=SCHEDULER_POLL_SECONDS
    )
    task = asyncio.create_task(moving.run(), name="neorc-scheduler")
    try:
        yield
    finally:
        moving.stop()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


def _given(manager: Manager) -> ManagerSource:
    @asynccontextmanager
    async def opened() -> AsyncIterator[Manager]:
        yield manager

    return opened


def _on_postgres(dsn: str, *, create_schema: bool) -> ManagerSource:
    """The manager on PostgreSQL, its notifications through the database.

    A waiter on another manager process wakes too.
    """
    from neorc.postgres import PostgresStore, PostgresTaskNotifier
    from neorc.postgres import create_schema as create_postgres_schema
    from neorc.postgres._notifier import EVENTS_CHANNEL, TASKS_CHANNEL

    @asynccontextmanager
    async def opened() -> AsyncIterator[Manager]:
        if create_schema:
            await create_postgres_schema(dsn)
        async with (
            PostgresStore(dsn) as store,
            PostgresTaskNotifier(dsn, channel=TASKS_CHANNEL) as tasks,
            PostgresTaskNotifier(dsn, channel=EVENTS_CHANNEL) as events,
        ):
            yield Manager(store, tasks=tasks, events=events)

    return opened


def _on_sqlite(path: str | os.PathLike[str]) -> ManagerSource:
    """The manager on a SQLite file. One process holds the file, so it notifies
    in memory."""
    from neorc.sqlite import SqliteStore

    @asynccontextmanager
    async def opened() -> AsyncIterator[Manager]:
        async with SqliteStore(path) as store:
            yield Manager(
                store, tasks=MemoryTaskNotifier(), events=MemoryTaskNotifier()
            )

    return opened
