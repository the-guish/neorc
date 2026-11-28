# Copyright 2026 The neorc Authors
# SPDX-License-Identifier: Apache-2.0

"""neorc's permissions and its default roles, as plain data.

A permission is one operation of neorc on one kind of resource, such as
``neorc/runs:start``: the resource ``neorc/runs``, the action ``start``. A
role is a set of permissions, such as ``neorc/worker``. Every name starts with
``neorc/``, so that a host's policy holds neorc's beside its own.

This module is data alone. The ``neorc`` application decides who holds a
permission, from a policy file (docs/specs/roles.md). The core imports nothing
of it: what it needs of who is asking, such as the queue a worker serves, it
is given as a plain value.
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from types import MappingProxyType

APP = "neorc"
"""The application's name: the first part of every permission and role."""

QUEUE_RESOURCE = "neorc/queue"
"""Every queue, as a resource. One queue is ``neorc/queue/<name>``."""


class Role(StrEnum):
    """The roles of neorc's default policy; each is a set of permissions."""

    WORKER = "neorc/worker"
    """Takes and runs the tasks of one queue: ``neorc/worker/<queue>``."""
    RESPONDER = "neorc/responder"
    """Lists and completes the pending tasks of one queue:
    ``neorc/responder/<queue>``."""
    SCHEDULER = "neorc/scheduler"
    CI = "neorc/ci"
    """Uploads flows, and declares the queues they name."""
    USER = "neorc/user"
    """A person, signed in or with a token for their scripts.

    Bound to no queue: a person sees every queue and completes the pending
    tasks of any.
    """
    EXTERNAL_TRIGGER = "neorc/external-trigger"
    """Starts runs, and nothing else."""


class Permission(StrEnum):
    """One operation on one kind of resource; every route needs one."""

    FLOWS_UPLOAD = "neorc/flows:upload"
    FLOWS_READ = "neorc/flows:read"
    RUNS_START = "neorc/runs:start"
    RUNS_READ = "neorc/runs:read"
    """Runs, their tasks, sub-runs and state, and a task by id."""
    RUNS_CANCEL = "neorc/runs:cancel"
    RUNS_SCHEDULE = "neorc/runs:schedule"
    """The scheduler's requests: publish tasks, start sub-runs, finish runs."""
    EVENTS_READ = "neorc/events:read"
    QUEUE_WORK = "neorc/queue:work"
    """A worker's requests on a queue: its task definitions, receive, claim,
    heartbeat and report finished."""
    QUEUE_RESPOND = "neorc/queue:respond"
    """List a queue's pending tasks, taking no lease, and end one by its id."""
    QUEUES_READ = "neorc/queues:read"
    """The declared queues, and the tasks of any of them in any status."""
    QUEUES_DECLARE = "neorc/queues:declare"
    """Declare a new queue with its kind, or one again with the kind it has."""

    @property
    def resource(self) -> str:
        """What the operation is on, such as ``neorc/runs``."""
        return self.value.rpartition(":")[0]

    @property
    def action(self) -> str:
        """What the operation does, such as ``start``."""
        return self.value.rpartition(":")[2]


QUEUE_PERMISSIONS: frozenset[Permission] = frozenset(
    {Permission.QUEUE_WORK, Permission.QUEUE_RESPOND}
)
"""The permissions held on every queue, or on one: ``neorc/queue/<name>``."""

QUEUE_ROLES: frozenset[Role] = frozenset({Role.WORKER, Role.RESPONDER})
"""The roles the default policy gives one queue each."""

PERMISSIONS: Mapping[Role, frozenset[Permission]] = MappingProxyType(
    {
        Role.WORKER: frozenset({Permission.QUEUE_WORK}),
        Role.RESPONDER: frozenset({Permission.QUEUE_RESPOND}),
        Role.SCHEDULER: frozenset(
            {
                Permission.FLOWS_READ,
                Permission.RUNS_READ,
                Permission.RUNS_SCHEDULE,
                Permission.EVENTS_READ,
            }
        ),
        Role.CI: frozenset({Permission.FLOWS_UPLOAD, Permission.QUEUES_DECLARE}),
        Role.USER: frozenset(
            {
                Permission.FLOWS_READ,
                Permission.RUNS_START,
                Permission.RUNS_READ,
                Permission.RUNS_CANCEL,
                Permission.EVENTS_READ,
                Permission.QUEUES_READ,
                Permission.QUEUE_RESPOND,
            }
        ),
        Role.EXTERNAL_TRIGGER: frozenset({Permission.RUNS_START}),
    }
)
"""What each role of the default policy may do. A worker's and a responder's
permissions are on one queue; every other role's are on every resource of
their kind."""
