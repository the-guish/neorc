# Copyright 2026 The neorc Authors
# SPDX-License-Identifier: Apache-2.0

"""The manager service. Install with ``pip install neorc[manager]``.

``build_app`` gives the manager as a FastAPI application, signing people in
with oneberth-access. ``run`` serves it.
"""

from neorc.manager._app import (
    DEFAULT_HOST,
    DEFAULT_LONG_POLL_TIMEOUT,
    DEFAULT_PORT,
    PREFIX,
    Server,
    build_app,
    run,
)

__all__ = [
    "DEFAULT_HOST",
    "DEFAULT_LONG_POLL_TIMEOUT",
    "DEFAULT_PORT",
    "PREFIX",
    "Server",
    "build_app",
    "run",
]
