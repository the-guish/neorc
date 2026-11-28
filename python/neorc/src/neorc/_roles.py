# Copyright 2026 The neorc Authors
# SPDX-License-Identifier: Apache-2.0

"""neorc's roles as a policy file, and the queues a caller holds.

``neorc_core`` names neorc's permissions and default roles as plain data. A
deployment says who holds which in a Casbin policy file, which oneberth-access
reads (docs/specs/roles.md). ``default_policy`` writes that file's start: the
default roles, and a worker's and a responder's role for each queue named.

A permission on a queue is held on every queue, ``neorc/queue``, or on one,
``neorc/queue/<name>``. ``queues_of`` reads which from the policy.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Protocol

from neorc_core import PERMISSIONS, QUEUE_RESOURCE, QUEUE_ROLES, Permission, Role
from neorc_core.flows import is_queue_name

LOCAL_ROLE = "neorc/local"
"""The role of the person at the machine, in the local mode: everything."""


class Decisions(Protocol):
    """What neorc reads of a policy: oneberth-access's ``Policy`` is one."""

    def allows(self, roles: Iterable[str], resource: str, action: str) -> bool: ...

    def grants(self, roles: Iterable[str]) -> list[tuple[str, str]]: ...


def queue_resource(queue: str) -> str:
    """One queue, as the policy names it: ``neorc/queue/<name>``."""
    return f"{QUEUE_RESOURCE}/{queue}"


def queue_role(role: Role, queue: str) -> str:
    """A worker's or a responder's role for one queue: ``neorc/worker/<queue>``."""
    return f"{role.value}/{queue}"


def queues_of(
    policy: Decisions, roles: Iterable[str], permission: Permission
) -> frozenset[str] | None:
    """The queues ``roles`` hold ``permission`` on; ``None`` for every queue."""
    roles = frozenset(roles)
    if policy.allows(roles, permission.resource, permission.action):
        return None
    prefix = QUEUE_RESOURCE + "/"
    return frozenset(
        resource.removeprefix(prefix)
        for resource, action in policy.grants(roles)
        if resource.startswith(prefix) and action in (permission.action, "*")
    )


def default_policy(queues: Iterable[str] = ()) -> str:
    """The start of a deployment's policy file, as text.

    It holds neorc's default roles, and for each of ``queues`` the role of its
    workers and the role of its responders. The deployment adds who holds each
    role: a ``g`` line per group of the identity provider, or per service.

    Raises ``ValueError`` for a name that is not a queue's.
    """
    lines = ["# What each role of neorc may do."]
    for role in Role:
        if role in QUEUE_ROLES:
            continue
        for permission in sorted(PERMISSIONS[role]):
            lines.append(f"p, {role.value}, {permission.resource}, {permission.action}")
    names = sorted(set(queues))
    for name in names:
        if not is_queue_name(name):
            raise ValueError(f"{name!r} is not a queue name: letters, digits, _ and -")
    if names:
        lines += ["", "# The workers and the responders of each queue."]
    for name in names:
        for role in sorted(QUEUE_ROLES):
            (permission,) = PERMISSIONS[role]
            lines.append(
                f"p, {queue_role(role, name)}, {queue_resource(name)}, "
                f"{permission.action}"
            )
    lines += [
        "",
        "# Who holds each role: 'g, <group or service>, <role>'. A group is one of",
        "# the identity provider's, as the token names it.",
        f"# g, neorc-users, {Role.USER.value}",
    ]
    return "\n".join(lines) + "\n"
