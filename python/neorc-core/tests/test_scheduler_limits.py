# Copyright 2026 The neorc Authors
# SPDX-License-Identifier: Apache-2.0

"""A sub-flow run's limit comes from its parent's inputs: no state is read."""

from __future__ import annotations

import uuid
from textwrap import dedent

from neorc_core import RunStatus, Scheduler
from neorc_core._planner import MAX_BRANCHES, TOP_LEVEL_LIMIT, BranchLimit
from neorc_core._runs import Run, RunId
from neorc_core._values import JsonValue
from neorc_core.flows import Address, FlowDefinition, RunState, Version, load_flow_yaml

PARENT = load_flow_yaml(
    dedent(
        """\
        name: parent
        version: 1.0.0
        inputs: {items: "list[number]"}
        steps:
          made: {handler: m:made}
          each:
            fan_out: {over: tasks.made}
            steps:
              plain: {flow: child, params: {made: tasks.made}}
          over:
            fan_out: {over: inputs.items}
            steps:
              inside: {flow: child, params: {made: tasks.made}}
        """
    )
)


class CountingClient:
    """Runs, flows and states by hand; counts every state it is asked for."""

    def __init__(self, runs: list[Run], states: dict[RunId, RunState]) -> None:
        self.runs = {run.id: run for run in runs}
        self.states = states
        self.state_reads: list[RunId] = []

    async def get_run(self, run_id: RunId) -> Run:
        return self.runs[run_id]

    async def get_flow(self, name: str, version: Version) -> FlowDefinition:
        assert name == PARENT.name
        return PARENT

    async def run_state(self, run_id: RunId) -> RunState:
        self.state_reads.append(run_id)
        return self.states[run_id]


def run(
    parent: Run | None = None,
    address: Address | None = None,
    inputs: dict[str, JsonValue] | None = None,
) -> Run:
    run_id = uuid.uuid4()
    return Run(
        id=run_id,
        flow=PARENT.name if parent is None else "child",
        version=PARENT.version,
        inputs=inputs or {},
        status=RunStatus.ACTIVE,
        root_id=run_id if parent is None else parent.root_id,
        parent_id=None if parent is None else parent.id,
        parent_address=address,
    )


async def test_no_parent_state_is_read_for_a_sub_flow_run_nothing_counts() -> None:
    """A top-level parent's limit is never None; its definition still decides."""
    parent = run()
    subs = [run(parent, Address("plain", (("each", i),))) for i in range(1, 4)]
    client = CountingClient([parent, *subs], {})
    scheduler = Scheduler(client)  # type: ignore[arg-type]

    limits = [await scheduler._limit(sub) for sub in subs]

    assert limits == [None, None, None]
    assert client.state_reads == []


async def test_no_parent_state_is_read_for_a_sub_flow_run_that_counts() -> None:
    """Its share comes from the inputs the parent run holds."""
    parent = run(inputs={"items": list(range(8))})
    sub = run(parent, Address("inside", (("over", 2),)))
    client = CountingClient([parent, sub], {})
    scheduler = Scheduler(client)  # type: ignore[arg-type]

    first = await scheduler._limit(sub)
    again = await scheduler._limit(sub)

    assert await scheduler._limit(parent) is TOP_LEVEL_LIMIT
    assert first == again == BranchLimit(MAX_BRANCHES // 8, frozenset(), True)
    assert client.state_reads == []
