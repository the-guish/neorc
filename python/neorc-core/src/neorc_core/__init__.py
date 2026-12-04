# Copyright 2026 The neorc Authors
# SPDX-License-Identifier: Apache-2.0

"""Core primitives for the neorc orchestration system."""

from importlib.metadata import PackageNotFoundError, version

from neorc_core._errors import (
    AccessError,
    AuthenticationError,
    CrossSiteRequestError,
    FlowDefinitionError,
    FlowNotFoundError,
    FlowVersionError,
    InvalidValueError,
    ManagerUnavailableError,
    NeorcError,
    PayloadTooLargeError,
    PermissionDeniedError,
    QueueKindError,
    ResolutionError,
    RunNotFoundError,
    RunStateError,
    TaskFailedError,
    TaskNotFoundError,
    TaskStateError,
)
from neorc_core._manager import Manager
from neorc_core._queues import Queue, QueueKind
from neorc_core._roles import (
    Permission,
    QueueAction,
    queue_permission,
    queues_of,
)
from neorc_core._runs import (
    Event,
    EventKind,
    QueueTask,
    Run,
    RunId,
    RunStarter,
    RunStatus,
    StarterKind,
    StoredFlow,
    Task,
    TaskDelivery,
)
from neorc_core._scheduler import Scheduler
from neorc_core._task import (
    LEASED_STATUSES,
    TERMINAL_STATUSES,
    TaskId,
    TaskStatus,
    ensure_completable,
    ensure_transition,
)
from neorc_core._worker import DEFAULT_CONCURRENCY, HandlerError, TaskResult, Worker
from neorc_core.ports import (
    ManagerClient,
    QueueClient,
    Store,
    Subscription,
    TaskNotifier,
)

try:
    __version__ = version("neorc-core")
except PackageNotFoundError:  # a source checkout on sys.path, not installed
    __version__ = "0+unknown"

__all__ = [
    "DEFAULT_CONCURRENCY",
    "LEASED_STATUSES",
    "TERMINAL_STATUSES",
    "AccessError",
    "AuthenticationError",
    "CrossSiteRequestError",
    "Event",
    "EventKind",
    "FlowDefinitionError",
    "FlowNotFoundError",
    "FlowVersionError",
    "HandlerError",
    "InvalidValueError",
    "Manager",
    "ManagerClient",
    "ManagerUnavailableError",
    "NeorcError",
    "PayloadTooLargeError",
    "Permission",
    "PermissionDeniedError",
    "Queue",
    "QueueAction",
    "QueueClient",
    "QueueKind",
    "QueueKindError",
    "QueueTask",
    "ResolutionError",
    "Run",
    "RunId",
    "RunNotFoundError",
    "RunStarter",
    "RunStateError",
    "RunStatus",
    "Scheduler",
    "StarterKind",
    "Store",
    "StoredFlow",
    "Subscription",
    "Task",
    "TaskDelivery",
    "TaskFailedError",
    "TaskId",
    "TaskNotFoundError",
    "TaskNotifier",
    "TaskResult",
    "TaskStateError",
    "TaskStatus",
    "Worker",
    "__version__",
    "ensure_completable",
    "ensure_transition",
    "queue_permission",
    "queues_of",
]
