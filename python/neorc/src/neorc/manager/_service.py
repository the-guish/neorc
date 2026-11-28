# Copyright 2026 The neorc Authors
# SPDX-License-Identifier: Apache-2.0

"""Standalone neorc: the manager as a FastAPI application, and its server.

The application serves the manager's routes under ``/neorc/``, sign-in and the
session under ``/auth``, the web UI under ``/ui/`` and ``/health``.
oneberth-access signs people in, checks the tokens of services, and decides
what each caller may do from the deployment's policy file.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from importlib import resources
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
from oneberth_access import Access, Config, Refusal
from starlette.exceptions import HTTPException

from neorc._roles import LOCAL_ROLE
from neorc.manager._component import (
    DEFAULT_LONG_POLL_TIMEOUT,
    NAME,
    ManagerWebapp,
    new_manager_webapp,
)
from neorc.manager._interface import SecurityHeaders, interface_app

# A manager serves workers on other hosts, so it binds every interface.
DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8420

DATABASE_URL_ENV = "NEORC_DATABASE_URL"
"""Where the reference deployment keeps its flows, runs, tasks and events."""

READY = "ready"
"""What the server prints once it accepts connections."""

GRACE_SECONDS = 10
"""How long a stopping server waits for the requests in progress."""

_HTTP_ERRORS = {404: "NotFound", 405: "MethodNotAllowed"}


def build_app(
    database_url: str | None = None,
    *,
    access: Access | Config,
    create_schema: bool = False,
    database_file: str | os.PathLike[str] | None = None,
    long_poll_timeout: float = DEFAULT_LONG_POLL_TIMEOUT,
    ui: bool | Path = True,
) -> FastAPI:
    """Compose standalone neorc: the manager, alone.

    ``access`` is the deployment's configuration of sign-in and roles, read
    from its TOML file with ``oneberth_access.load_config``, or an ``Access``
    built on it. It names the manager's public URL, its identity providers and
    its policy file. ``neorc.manager.local_access`` gives the one of the local
    mode: nobody signs in, and every request is the person's at the machine.

    The manager's records are in PostgreSQL, ``database_url`` or
    ``NEORC_DATABASE_URL``. With ``create_schema``, the tables are created at
    the start. With ``database_file``, the records are in that SQLite file,
    created if it is new.

    With ``ui``, the web UI from the ``neorc-ui`` distribution is served at
    ``/ui/``, or the built UI in the directory ``ui`` names;
    ``FileNotFoundError`` names the fix if there is none.
    """
    if database_file is not None and database_url is not None:
        raise ValueError("a manager keeps its data in one database: a file or a URL")
    access = access if isinstance(access, Access) else Access(access)
    if database_file is not None:
        webapp = new_manager_webapp(
            access.policy,
            database_file=database_file,
            long_poll_timeout=long_poll_timeout,
        )
    else:
        dsn = database_url or os.environ.get(DATABASE_URL_ENV)
        if not dsn:
            raise RuntimeError(
                f"no database to serve: pass one or set {DATABASE_URL_ENV}"
            )
        webapp = new_manager_webapp(
            access.policy,
            database_url=dsn,
            create_schema=create_schema,
            long_poll_timeout=long_poll_timeout,
        )
    interface = None
    if isinstance(ui, Path):
        interface = ui
    elif ui:
        import neorc_ui

        interface = neorc_ui.static_dir()
    return compose(webapp, access, interface=interface)


def local_access(host: str = "127.0.0.1", port: int = DEFAULT_PORT) -> Config:
    """The configuration of the local mode, for one person at this machine.

    Nobody signs in: every request is that person's, and may do everything.
    The manager then serves a loopback address alone, and
    ``oneberth_access.ConfigError`` refuses any other ``host``.
    """
    policy = resources.files("neorc.manager").joinpath("local-policy.csv")
    named = f"[{host}]" if ":" in host else host
    return Config(
        public_url=f"http://{named}:{port}",
        policy=Path(str(policy)),
        local_roles=(LOCAL_ROLE,),
    )


def compose(
    webapp: ManagerWebapp, access: Access, *, interface: Path | None = None
) -> FastAPI:
    """The application around ``webapp``: its routes, ``access``, the UI in
    the directory ``interface``, and ``/health``."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        try:
            async with webapp.lifespan():
                yield
        except Exception as error:
            # uvicorn logs a start that fails and passes none of it on.
            app.state.failure = error
            raise

    app = FastAPI(
        title="neorc manager",
        lifespan=lifespan,
        openapi_url=None,
        docs_url=None,
        redoc_url=None,
    )
    app.state.neorc = webapp
    access.install(app)
    webapp.install(app)
    app.add_exception_handler(HTTPException, _http_error)
    app.add_middleware(SecurityHeaders)

    document: dict[str, Any] = {}

    @app.get(f"/{NAME}/openapi.json", include_in_schema=False)
    async def openapi() -> JSONResponse:
        if not document:
            document.update(openapi_document(webapp))
        return JSONResponse(document, headers={"cache-control": "no-cache"})

    @app.get("/health", include_in_schema=False)
    async def health() -> JSONResponse:
        ok = webapp.healthy()
        return JSONResponse(
            {"status": "ok" if ok else "starting"}, status_code=200 if ok else 503
        )

    if interface is not None:

        @app.get("/", include_in_schema=False)
        async def to_interface() -> RedirectResponse:
            return RedirectResponse("/ui/")

        app.mount("/ui", interface_app(interface))
    return app


def openapi_document(webapp: ManagerWebapp) -> dict[str, Any]:
    """The OpenAPI document of the manager's routes, under ``/neorc/``."""
    described = FastAPI(title="neorc manager", version="0")
    described.include_router(webapp.router, prefix=f"/{NAME}")
    return described.openapi()


async def _http_error(request: Request, error: Exception) -> JSONResponse:
    """An address or a method nobody serves, in the shape of every refusal."""
    assert isinstance(error, HTTPException)
    name = _HTTP_ERRORS.get(error.status_code, f"HTTP{error.status_code}")
    return Refusal(error.status_code, name, str(error.detail)).response()


class _Server(uvicorn.Server):
    """uvicorn's server, which says when it accepts connections and leaves the
    signals to ``serve``."""

    def __init__(self, config: uvicorn.Config, ready: Callable[[], None]) -> None:
        super().__init__(config)
        self._ready = ready

    async def startup(self, sockets: list[Any] | None = None) -> None:
        await super().startup(sockets=sockets)
        if self.started:
            self._ready()

    @contextlib.contextmanager
    def capture_signals(self) -> Any:
        yield


def say_ready() -> None:
    print(READY, flush=True)


async def serve(
    app: FastAPI,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    *,
    ready: Callable[[], None] = say_ready,
    stop: asyncio.Event | None = None,
    log_level: str = "info",
    sockets: list[Any] | None = None,
) -> bool:
    """Serve ``app`` until SIGINT, SIGTERM or ``stop``. Whether it started.

    ``ready`` runs once the server accepts connections: it prints ``ready`` by
    default. When the server begins to stop, the manager's long polls end
    first, so no waiting worker holds it. ``sockets`` are sockets bound
    already, as a test has, in place of ``host`` and ``port``.
    """
    stop = asyncio.Event() if stop is None else stop
    config = uvicorn.Config(
        app,
        host=host,
        port=port,
        lifespan="on",
        log_level=log_level,
        timeout_graceful_shutdown=GRACE_SECONDS,
        proxy_headers=False,
    )
    server = _Server(config, ready)
    loop = asyncio.get_running_loop()
    handled: list[signal.Signals] = []
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
            loop.add_signal_handler(sig, stop.set)
            handled.append(sig)

    async def serving() -> None:
        # uvicorn exits when the lifespan's startup fails; it has logged why.
        with contextlib.suppress(SystemExit):
            await server.serve(sockets=sockets)

    task = asyncio.create_task(serving(), name="neorc-manager")
    stopping = asyncio.create_task(stop.wait())
    try:
        await asyncio.wait({task, stopping}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        stopping.cancel()
        webapp = getattr(app.state, "neorc", None)
        if isinstance(webapp, ManagerWebapp):
            webapp.stop_waiting()
        server.should_exit = True
        await asyncio.gather(task, return_exceptions=True)
        for sig in handled:
            loop.remove_signal_handler(sig)
    return server.started


def run(
    app: FastAPI,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    *,
    page: str | None = None,
) -> None:
    """Serve ``app`` until interrupted. Blocks.

    Prints ``ready`` once it serves, and then ``open <page>`` when ``page`` is
    given: the address a person opens, as the local mode says it. Exits 1,
    saying why, when the backend does not start, as when a database cannot be
    reached or is of another version.
    """

    def ready() -> None:
        say_ready()
        if page is not None:
            print(f"open {page}", flush=True)

    if not asyncio.run(serve(app, host, port, ready=ready)):
        failure = getattr(app.state, "failure", None)
        why = f": {failure}" if failure is not None else ""
        print(f"the manager did not start{why}", file=sys.stderr)
        raise SystemExit(1)
