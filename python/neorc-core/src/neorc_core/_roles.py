# Copyright 2026 The neorc Authors
# SPDX-License-Identifier: Apache-2.0

"""neorc's permissions, as plain data.

A permission is one operation of neorc, such as ``neorc/runs:start``. A
permission on one queue names the queue: ``neorc/queues/default:work`` lets a
worker take and run the tasks of ``default``, and
``neorc/queues/editors:respond`` lets a responder list and complete the
pending tasks of ``editors``.

The roles that hold the permissions are the deployment's, in its
``roles.toml`` (docs/specs/roles.md). This module names the permissions
alone, and imports nothing of the web application.
"""

from __future__ import annotations

from collections.abc import Iterable
from enum import StrEnum

QUEUE_PREFIX = "neorc/queues/"
"""Where a permission on one queue starts; the queue's name follows."""


class Permission(StrEnum):
    """One operation on every resource of a kind; a route needs one."""

    FLOWS_UPLOAD = "neorc/flows:upload"
    FLOWS_READ = "neorc/flows:read"
    RUNS_START = "neorc/runs:start"
    RUNS_READ = "neorc/runs:read"
    """Runs, their tasks, sub-runs and state, and a task by id."""
    RUNS_CANCEL = "neorc/runs:cancel"
    RUNS_RETRY = "neorc/runs:retry"
    """Retry by hand the failed tasks of a failed run, and go on with the run."""
    RUNS_SCHEDULE = "neorc/runs:schedule"
    """The scheduler's requests: publish tasks, start sub-runs, finish runs."""
    EVENTS_READ = "neorc/events:read"
    TASKS_COMPLETE = "neorc/tasks:complete"
    """End a pending task of any queue by its id, with no lease before."""
    QUEUES_READ = "neorc/queues:read"
    """The declared queues, and the tasks of any of them in any status."""
    QUEUES_DECLARE = "neorc/queues:declare"
    """Declare a new queue with its kind, or one again with the kind it has."""


class QueueAction(StrEnum):
    """What a permission on one queue allows."""

    WORK = "work"
    """Fetch the queue's task definitions; receive, claim, heartbeat and finish
    its tasks."""
    RESPOND = "respond"
    """List the queue's pending tasks, and complete them."""


def queue_permission(queue: str, action: QueueAction) -> str:
    """The permission of ``action`` on ``queue``: ``neorc/queues/<queue>:<action>``."""
    return f"{QUEUE_PREFIX}{queue}:{action.value}"


def queues_of(permissions: Iterable[str], action: QueueAction) -> frozenset[str]:
    """The queues that ``permissions`` allow ``action`` on."""
    tail = f":{action.value}"
    return frozenset(
        permission.removeprefix(QUEUE_PREFIX).removesuffix(tail)
        for permission in permissions
        if permission.startswith(QUEUE_PREFIX)
        and permission.endswith(tail)
        and len(permission) > len(QUEUE_PREFIX) + len(tail)
    )
