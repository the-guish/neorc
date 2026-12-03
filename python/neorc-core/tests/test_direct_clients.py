# Copyright 2026 The neorc Authors
# SPDX-License-Identifier: Apache-2.0

"""The direct clients, on the in-memory adapters, held to the client contracts."""

import pytest

from neorc_core import (
    FlowDefinitionError,
    Manager,
    ManagerClient,
    QueueClient,
    QueueKind,
    RunStarter,
    StarterKind,
    StoredFlow,
)
from neorc_core._values import JsonValue
from neorc_core.flows import parse_flow
from neorc_core.local import (
    DirectManagerClient,
    DirectQueueClient,
    MemoryStore,
    MemoryTaskNotifier,
)
from neorc_core.testing.contracts import ManagerClientContract, QueueClientContract

SCRIPT = RunStarter(StarterKind.SERVICE, "1", "a deploy script")
"""Who the direct client asks for, as a token would name a service over HTTP."""


@pytest.fixture
def manager() -> Manager:
    return Manager(
        MemoryStore(
            queues=dict.fromkeys(
                (
                    "default",
                    "voice",
                ),
                QueueKind.WORKER,
            )
        ),
        tasks=MemoryTaskNotifier(),
        events=MemoryTaskNotifier(),
    )


class _Direct:
    @pytest.fixture
    def manager_client(self, manager: Manager) -> ManagerClient:
        return DirectManagerClient(manager, started_by=SCRIPT)

    @pytest.fixture
    def queue_client(self, manager: Manager) -> QueueClient:
        return DirectQueueClient(manager)


class TestDirectManagerClient(_Direct, ManagerClientContract):
    pass


class TestDirectQueueClient(_Direct, QueueClientContract):
    pass


OVER_A_STRING: JsonValue = {
    "name": "a",
    "version": "1.0.0",
    "inputs": {"x": "string"},
    "steps": {
        "l": {"fan_out": {"over": "inputs.x"}, "steps": {"t": {"handler": "m:f"}}}
    },
}
"""A version stored before a fan-out over an input had to be over a list."""


async def test_a_stored_flow_a_later_upload_rule_refuses_is_read() -> None:
    with pytest.raises(FlowDefinitionError, match="a fan-out runs over a list"):
        parse_flow(OVER_A_STRING)
    store = MemoryStore(queues={"default": QueueKind.WORKER})
    await store.store_flows(
        [StoredFlow(parse_flow(OVER_A_STRING, stored=True), OVER_A_STRING)]
    )
    manager = Manager(store, tasks=MemoryTaskNotifier(), events=MemoryTaskNotifier())

    read = await DirectManagerClient(manager, started_by=SCRIPT).get_flow("a")

    assert read == parse_flow(OVER_A_STRING, stored=True)
