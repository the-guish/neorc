# Copyright 2026 The neorc Authors
# SPDX-License-Identifier: Apache-2.0

"""The manager as one FastAPI application, and its server.

oneberth-access signs people in and finds who is asking: ``Access.install``
adds ``/auth``, the session cookie and the checks on a request. The
application serves the manager's API under ``/neorc/``, the web UI under
``/ui/`` and ``/health``.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from oneberth_access import Access, Refusal
from starlette.exceptions import HTTPException
from starlette.responses import PlainTextResponse, Response
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from neorc._errors import error_body, status_of
from neorc.manager import _routes
from neorc_core import InvalidValueError, Manager, NeorcError
from neorc_core.local import MemoryTaskNotifier

PREFIX = "/neorc"
"""Where the manager's API is served."""

UI_PREFIX = "/ui"
"""Where the web UI is served."""

DEFAULT_LONG_POLL_TIMEOUT = 25.0
"""How long a receive waits before answering "nothing yet".

Must stay under the idle timeout of any proxy in front of the service; a worker
that hits it simply asks again.
"""

# A manager serves workers on other hosts, so it binds every interface.
DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8420

DATABASE_URL_ENV = "NEORC_DATABASE_URL"
"""Where the reference deployment keeps its flows, runs, tasks and events."""

CONTENT_SECURITY_POLICY = "; ".join(
    [
        "default-src 'none'",
        "script-src 'self'",
        # React sets style attributes.
        "style-src 'self' 'unsafe-inline'",
        "img-src 'self' data:",
        "font-src 'self'",
        "connect-src 'self'",
        "base-uri 'none'",
        "form-action 'none'",
    ]
)
"""What the UI's page may load: its own files alone. oneberth-access adds
``frame-ancestors`` beside it, with the shell's origin or ``'none'``."""

ManagerSource = Callable[[], AbstractAsyncContextManager[Manager]]
"""What opens a manager on its stores for the life of the application."""


def build_app(
    access: Access,
    *,
    database_url: str | None = None,
    database_file: str | os.PathLike[str] | None = None,
    manager: Manager | None = None,
    create_schema: bool = False,
    long_poll_timeout: float = DEFAULT_LONG_POLL_TIMEOUT,
    ui: Path | None = None,
) -> FastAPI:
    """The manager's application, signing people in with ``access``.

    Name one place for the manager's records: ``database_url``, a PostgreSQL
    database; ``database_file``, a SQLite file, created with its tables if it
    is new; or ``manager``, a manager on stores the caller opens and closes,
    as a test's memory store. With ``create_schema``, the tables of a
    PostgreSQL database are created at the start.

    With ``ui``, the built web UI in that directory is served at ``/ui/``;
    ``FileNotFoundError`` when it holds no ``index.html``.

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
    interface = None if ui is None else _interface(ui)

    running: list[Manager] = []
    stops: list[asyncio.Event] = []

    def current() -> Manager:
        if not running:
            raise Refusal(503, "Unavailable", "the manager is starting or stopping")
        return running[0]

    def stopping() -> asyncio.Event:
        if not stops:
            raise Refusal(503, "Unavailable", "the manager is starting or stopping")
        return stops[0]

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        async with source() as opened:
            running.append(opened)
            stops.append(asyncio.Event())
            try:
                yield
            finally:
                stops[0].set()
                running.clear()
                stops.clear()

    app = FastAPI(
        title="neorc manager",
        lifespan=lifespan,
        openapi_url=f"{PREFIX}/openapi.json",
        docs_url=None,
        redoc_url=None,
    )
    setattr(
        app.state,
        _routes.STATE_KEY,
        _routes.ManagerState(current, long_poll_timeout, stopping),
    )

    def stop_long_polls() -> None:
        for stop in stops:
            stop.set()

    app.state.stop_long_polls = stop_long_polls
    access.install(app)
    app.add_exception_handler(NeorcError, _neorc_error)
    app.add_exception_handler(RequestValidationError, _invalid_request)
    app.add_middleware(_SecurityHeaders)
    app.include_router(_routes.router, prefix=PREFIX)

    @app.get("/health", include_in_schema=False)
    async def health() -> Response:
        if not running:
            return JSONResponse({"status": "starting"}, status_code=503)
        return JSONResponse({"status": "ok"})

    if interface is not None:

        @app.get("/", include_in_schema=False)
        async def root() -> Response:
            return RedirectResponse(f"{UI_PREFIX}/")

        app.mount(UI_PREFIX, interface)
    return app


def _neorc_error(request: Request, error: Exception) -> Response:
    assert isinstance(error, NeorcError)
    return JSONResponse(error_body(error), status_code=status_of(error))


def _invalid_request(request: Request, error: Exception) -> Response:
    """A parameter FastAPI could not read, as the core error it is."""
    assert isinstance(error, RequestValidationError)
    problems = "; ".join(
        f"{'.'.join(str(part) for part in each['loc'])}: {each['msg']}"
        for each in error.errors()
    )
    return _neorc_error(request, InvalidValueError(f"request: {problems}"))


class _SecurityHeaders:
    """The policy of the UI's page, and the headers that keep a browser from
    guessing a type, on every answer."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                headers += [
                    (b"content-security-policy", CONTENT_SECURITY_POLICY.encode()),
                    (b"x-content-type-options", b"nosniff"),
                    (b"referrer-policy", b"same-origin"),
                ]
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, with_headers)


_IMMUTABLE = b"public, max-age=31536000, immutable"
_NO_CACHE = b"no-cache"


def _interface(directory: Path) -> ASGIApp:
    """The files of the built UI. A hashed asset is kept for a year, and
    ``index.html``, which names the hashes, is asked for each time."""
    if not (directory / "index.html").is_file():
        raise FileNotFoundError(f"{directory} holds no index.html to serve")
    files = StaticFiles(directory=directory, html=True)

    async def cached(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await files(scope, receive, send)
            return
        below = scope["path"].removeprefix(scope.get("root_path", ""))
        hashed = below.startswith("/assets/")

        async def with_cache(message: Message) -> None:
            if message["type"] == "http.response.start":
                # A 404 kept for a year would outlive the deploy that adds it.
                keep = hashed and message["status"] in (200, 304)
                headers = list(message.get("headers", []))
                headers.append((b"cache-control", _IMMUTABLE if keep else _NO_CACHE))
                message = {**message, "headers": headers}
            await send(message)

        try:
            await files(scope, receive, with_cache)
        except HTTPException as missing:
            answer = PlainTextResponse(
                str(missing.detail), status_code=missing.status_code
            )
            await answer(scope, receive, with_cache)

    return cached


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


class Server(uvicorn.Server):
    """uvicorn's server, which ends the manager's long polls as it begins to
    stop.

    A server waits for a handler in progress before it stops, so a long poll
    left waiting would hold up the stop.
    """

    def __init__(self, config: uvicorn.Config, app: FastAPI) -> None:
        super().__init__(config)
        self._app = app

    async def shutdown(self, sockets: Any = None) -> None:
        self._app.state.stop_long_polls()
        await super().shutdown(sockets)


def run(app: FastAPI, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> None:
    """Serve ``app`` until interrupted. Blocks."""
    config = uvicorn.Config(app, host=host, port=port)
    Server(config, app).run()
