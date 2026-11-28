# Copyright 2026 The neorc Authors
# SPDX-License-Identifier: Apache-2.0

"""The manager service. Install with ``pip install neorc[manager]``.

``new_manager_webapp`` gives the manager's routes and what it starts and
stops, for a FastAPI application that oneberth-access guards. ``build_app``
and ``run`` compose standalone neorc and serve it.
"""

from neorc.manager._component import (
    DEFAULT_LONG_POLL_TIMEOUT,
    NAME,
    ManagerWebapp,
    manager_webapp,
    new_manager_webapp,
)
from neorc.manager._interface import CONTENT_SECURITY_POLICY
from neorc.manager._service import (
    build_app,
    compose,
    local_access,
    openapi_document,
    run,
    serve,
)

__all__ = [
    "CONTENT_SECURITY_POLICY",
    "DEFAULT_LONG_POLL_TIMEOUT",
    "NAME",
    "ManagerWebapp",
    "build_app",
    "compose",
    "local_access",
    "manager_webapp",
    "new_manager_webapp",
    "openapi_document",
    "run",
    "serve",
]
