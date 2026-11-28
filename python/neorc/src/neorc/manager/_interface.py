# Copyright 2026 The neorc Authors
# SPDX-License-Identifier: Apache-2.0

"""The built web UI under ``/ui/``, and the security headers of every answer.

The bundle uses hash routing, so ``index.html`` is the only page. A hashed
asset never changes under its name and is kept for a year. ``index.html``
names the current hashes, and a browser asks for it each time.
"""

from __future__ import annotations

from pathlib import Path

from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException
from starlette.responses import PlainTextResponse
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send

CONTENT_SECURITY_POLICY = "; ".join(
    [
        "default-src 'none'",
        "script-src 'self'",
        "style-src 'self' 'unsafe-inline'",
        "img-src 'self' data:",
        "font-src 'self'",
        "connect-src 'self'",
        "frame-src 'self'",
        "base-uri 'none'",
        "form-action 'none'",
        "frame-ancestors 'none'",
    ]
)
"""Scripts, styles and connections from the page's own origin; inline styles,
which the graph library sets; and no page of another site frames this one."""

SECURITY_HEADERS: tuple[tuple[str, str], ...] = (
    ("content-security-policy", CONTENT_SECURITY_POLICY),
    ("x-frame-options", "DENY"),
    ("x-content-type-options", "nosniff"),
    ("referrer-policy", "same-origin"),
    ("cache-control", "no-store"),
)
"""What every answer carries unless its route sets the header itself."""

_IMMUTABLE = b"public, max-age=31536000, immutable"
_NO_CACHE = b"no-cache"


class SecurityHeaders:
    """Adds ``SECURITY_HEADERS`` to every answer that does not set them."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in SECURITY_HEADERS:
                    headers.setdefault(name, value)
            await send(message)

        await self.app(scope, receive, with_headers)


def interface_app(directory: Path) -> ASGIApp:
    """The files of a built interface, with their cache headers.

    Raises ``FileNotFoundError`` for a directory without ``index.html``.
    """
    if not (directory / "index.html").is_file():
        raise FileNotFoundError(f"{directory} holds no index.html to serve")
    return _Cached(StaticFiles(directory=directory, html=True))


class _Cached:
    def __init__(self, files: ASGIApp) -> None:
        self._files = files

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._files(scope, receive, send)
            return
        below = scope["path"].removeprefix(scope.get("root_path", ""))
        hashed = below.startswith("/assets/")

        async def with_cache(message: Message) -> None:
            if message["type"] == "http.response.start":
                # A 404 kept for a year would outlive the deploy that adds the file.
                keep = hashed and message["status"] in (200, 304)
                headers = list(message.get("headers", []))
                headers.append((b"cache-control", _IMMUTABLE if keep else _NO_CACHE))
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self._files(scope, receive, with_cache)
        except HTTPException as missing:
            answer = PlainTextResponse(
                str(missing.detail), status_code=missing.status_code
            )
            await answer(scope, receive, with_cache)
