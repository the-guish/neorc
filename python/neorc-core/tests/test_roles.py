# Copyright 2026 The neorc Authors
# SPDX-License-Identifier: Apache-2.0

"""neorc's permissions, as docs/specs/roles.md lists them."""

from __future__ import annotations

from neorc_core import Permission, QueueAction, queue_permission, queues_of

PERMISSIONS = {
    "flows:upload",
    "flows:read",
    "runs:start",
    "runs:read",
    "runs:cancel",
    "runs:retry",
    "runs:schedule",
    "events:read",
    "tasks:complete",
    "queues:read",
    "queues:declare",
}
"""roles.md, written out here rather than read from ``Permission``."""


def test_every_permission_is_named_under_neorc() -> None:
    assert {p.value.removeprefix("neorc/") for p in Permission} == PERMISSIONS
    assert all(p.value.startswith("neorc/") for p in Permission)


def test_a_permission_on_a_queue_names_the_queue_and_the_action() -> None:
    assert queue_permission("default", QueueAction.WORK) == "neorc/queues/default:work"
    assert (
        queue_permission("editors", QueueAction.RESPOND)
        == "neorc/queues/editors:respond"
    )


def test_the_queues_of_an_action_are_read_from_the_permissions() -> None:
    held = {
        "neorc/queues/default:work",
        "neorc/queues/gpu:work",
        "neorc/queues/editors:respond",
        "neorc/queues/:work",
        "neorc/queues:read",
        "neorc/runs:start",
    }

    assert queues_of(held, QueueAction.WORK) == {"default", "gpu"}
    assert queues_of(held, QueueAction.RESPOND) == {"editors"}
    assert queues_of({"neorc/runs:start"}, QueueAction.WORK) == frozenset()
