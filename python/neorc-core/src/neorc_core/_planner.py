# Copyright 2026 The neorc Authors
# SPDX-License-Identifier: Apache-2.0

"""What happens next for a run: pure, no I/O.

``plan`` looks at a run's definition and its state and returns the actions that
move it forward. It decides from the state alone, never from what happened
last, so asking twice, or after a redelivered event, plans the same actions;
publishing a task is idempotent by its address, so applying them twice is safe.

The scheduler gathers the input, calls ``plan`` and applies the actions. See
contributing/in-memory-first.md, rule 3.

A run tree plans ``MAX_BRANCHES`` fan-out branches at most, its sub-flow runs
included: a fan-out plans a branch per item at once, and the items of a list
input are picked by whoever starts the run. The top-level run may plan them
all; each of its sub-flow runs may plan an even share of what it leaves, which
``sub_run_branches`` tells the scheduler, and so on down the tree.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from neorc_core._errors import ResolutionError
from neorc_core._values import JsonValue
from neorc_core.flows import (
    Address,
    FanOutStep,
    FlowDefinition,
    LoopStep,
    Namespace,
    Outcome,
    Reference,
    RunState,
    Scope,
    Step,
    SubFlowStep,
    SwitchStep,
    TaskStep,
    fan_out_width,
    resolve,
    switch_case,
)

MAX_BRANCHES = 1024
"""The most fan-out branches a run tree plans, its sub-flow runs included."""

_FILLED_IN_LATER = frozenset({"task_id", "flow_run_id", "started_by", "attempts"})
"""Metadata the manager or the worker fills in, not the run's state."""


@dataclass(frozen=True, slots=True)
class PublishTask:
    """Publish the task at ``address``, its inputs still references."""

    address: Address
    queue: str
    handler: str
    params: Mapping[str, Reference]
    fixed_params: Mapping[str, JsonValue]


@dataclass(frozen=True, slots=True)
class StartSubRun:
    """Start a run of ``flow``'s latest version as the sub-flow at ``address``."""

    address: Address
    flow: str
    params: Mapping[str, Reference]
    fixed_params: Mapping[str, JsonValue]


@dataclass(frozen=True, slots=True)
class SucceedRun:
    """Mark the run succeeded, with ``output`` as its value if the flow has one."""

    output: Reference | None


@dataclass(frozen=True, slots=True)
class FailRun:
    """Mark the run failed, and with it the rest of its run tree."""

    reason: str


Action = PublishTask | StartSubRun | SucceedRun | FailRun


def plan(
    definition: FlowDefinition,
    state: RunState,
    *,
    max_branches: int = MAX_BRANCHES,
) -> list[Action]:
    """The actions that move a run forward from ``state``.

    Every task and sub-flow instance that is ready and not started yet is
    published or started, in file order, branches and iterations in increasing
    order. A switch runs the steps of the case its ``on`` names, and no other
    case. Once every step has finished, the run succeeds. A run that can go no
    further, because a task or sub-flow run failed or the flow cannot carry on,
    gets a single ``FailRun`` instead of anything else.

    A run may plan ``max_branches`` fan-out branches: ``MAX_BRANCHES`` for a
    top-level run, and what ``sub_run_branches`` of its parent says for a
    sub-flow run. One that would plan more fails before it starts any of them.
    """
    failed = sorted(
        address
        for address, result in state.steps.items()
        if result.outcome is Outcome.FAILED
    )
    if failed:
        return [FailRun(f"{failed[0]} failed")]
    planner = _Planner(definition, state)
    try:
        _Branches(definition, state, max_branches).count()
        if all(planner.finished(step, ()) for step in definition.steps):
            return [SucceedRun(definition.output)]
        planner.scope(definition.steps, ())
    except _RunFailed as failure:
        return [FailRun(failure.reason)]
    except ResolutionError as exc:
        return [FailRun(str(exc))]
    return planner.actions


def sub_run_branches(
    definition: FlowDefinition,
    state: RunState,
    max_branches: int = MAX_BRANCHES,
) -> int:
    """The fan-out branches each sub-flow run of a run may plan.

    The run may plan ``max_branches``. What its own fan-outs leave is shared
    evenly by every sub-flow instance it plans, started or not yet, so the
    branches of the whole tree stay within the top-level run's. A share
    shrinks as the run learns of more branches or sub-flow instances, and a
    sub-flow run already over its share then fails. ``0`` once the run plans
    more than ``max_branches`` itself, or can go no further.
    """
    branches = _Branches(definition, state, max_branches)
    try:
        branches.count()
    except (_RunFailed, ResolutionError):
        return 0
    return (max_branches - branches.branches) // max(branches.sub_flows, 1)


class _Branches:
    """Counts the fan-out branches and sub-flow instances a run plans.

    Every branch of a fan-out whose width is known, every step of the current
    iteration of a loop and of the chosen case of a switch: what ``plan``
    walks, as far as the state tells already. Raises ``_RunFailed`` as soon as
    the branches pass ``max_branches``, so counting costs no more than that.
    """

    def __init__(
        self, definition: FlowDefinition, state: RunState, max_branches: int
    ) -> None:
        self.definition = definition
        self.state = state
        self.max_branches = max_branches
        self.branches = 0
        self.sub_flows = 0

    def count(self) -> None:
        self.scope(self.definition.steps, ())

    def scope(self, steps: tuple[Step, ...], scope: Scope) -> None:
        for step in steps:
            self.step(step, scope)

    def step(self, step: Step, scope: Scope) -> None:
        if isinstance(step, SubFlowStep):
            self.sub_flows += 1
        elif isinstance(step, LoopStep):
            current = max(self.state.last(scope, step.name), 1)
            self.scope(step.steps, (*scope, (step.name, current)))
        elif isinstance(step, SwitchStep):
            case = switch_case(self.definition, self.state, step, scope)
            if case is not None:
                self.scope(case.steps, scope)
        elif isinstance(step, FanOutStep):
            width = fan_out_width(self.definition, self.state, step, scope)
            if width is None:
                return
            self.branches += width
            if self.branches > self.max_branches:
                raise _RunFailed(
                    f"{Address(step.name, scope)}: {width} more fan-out branches "
                    f"take the run past the {self.max_branches} it may plan; a "
                    f"run tree plans {MAX_BRANCHES} at most, its sub-flow runs "
                    "included"
                )
            for index in range(1, width + 1):
                self.scope(step.steps, (*scope, (step.name, index)))


class _RunFailed(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _Planner:
    def __init__(self, definition: FlowDefinition, state: RunState) -> None:
        self.definition = definition
        self.state = state
        self.actions: list[Action] = []

    def scope(self, steps: tuple[Step, ...], scope: Scope) -> None:
        """Advance every step of one scope whose dependencies have finished."""
        finished = {step.name: self.finished(step, scope) for step in steps}
        for step in steps:
            if finished[step.name]:
                continue
            if all(finished[name] for name in self.definition.waits_on(step.name)):
                self.advance(step, scope)

    def finished(self, step: Step, scope: Scope) -> bool:
        """Whether a step instance, and everything inside it, has succeeded."""
        if isinstance(step, TaskStep | SubFlowStep):
            result = self.state.get(Address(step.name, scope))
            return result is not None and result.outcome is Outcome.SUCCEEDED
        if isinstance(step, LoopStep):
            last = self.state.last(scope, step.name)
            if last == 0:
                return False
            iteration = (*scope, (step.name, last))
            return self.body_finished(step, iteration) and (
                self.exit_value(step, iteration) is True
            )
        if isinstance(step, SwitchStep):
            # The steps of the chosen case, in the switch's own scope: a
            # switch is no iteration or branch of its own.
            case = switch_case(self.definition, self.state, step, scope)
            return case is not None and all(
                self.finished(inner, scope) for inner in case.steps
            )
        width = fan_out_width(self.definition, self.state, step, scope)
        if width is None:
            return False
        return all(
            self.body_finished(step, (*scope, (step.name, index)))
            for index in range(1, width + 1)
        )

    def body_finished(self, container: LoopStep | FanOutStep, scope: Scope) -> bool:
        return all(self.finished(step, scope) for step in container.steps)

    def exit_value(self, loop: LoopStep, iteration: Scope) -> JsonValue:
        result = self.state.get(Address(loop.exit_condition, iteration))
        assert result is not None and result.outcome is Outcome.SUCCEEDED
        return result.value

    def advance(self, step: Step, scope: Scope) -> None:
        """Move a ready, unfinished step instance forward."""
        if isinstance(step, TaskStep | SubFlowStep):
            self.start(step, Address(step.name, scope))
        elif isinstance(step, LoopStep):
            self.advance_loop(step, scope)
        elif isinstance(step, FanOutStep):
            width = fan_out_width(self.definition, self.state, step, scope)
            for index in range(1, (width or 0) + 1):
                self.scope(step.steps, (*scope, (step.name, index)))
        elif isinstance(step, SwitchStep):
            case = switch_case(self.definition, self.state, step, scope)
            if case is not None:
                self.scope(case.steps, scope)

    def advance_loop(self, loop: LoopStep, scope: Scope) -> None:
        """Run the current iteration, or start the next one once it finished."""
        last = self.state.last(scope, loop.name)
        if last == 0:
            self.scope(loop.steps, (*scope, (loop.name, 1)))
            return
        iteration = (*scope, (loop.name, last))
        if not self.body_finished(loop, iteration):
            self.scope(loop.steps, iteration)
            return
        exit_value = self.exit_value(loop, iteration)
        where = Address(loop.exit_condition, iteration)
        if exit_value is not False:
            raise _RunFailed(
                f"{where}: the exit condition of {loop.name} returned "
                f"{exit_value!r}, not true or false"
            )
        if last >= loop.max_cycles:
            raise _RunFailed(
                f"{loop.name}: still not done after max_cycles, {loop.max_cycles} "
                "iterations"
            )
        self.scope(loop.steps, (*scope, (loop.name, last + 1)))

    def start(self, step: TaskStep | SubFlowStep, address: Address) -> None:
        """Publish a task, or start a sub-flow run, once its inputs resolve."""
        if self.state.get(address) is not None:
            return  # already started: running, or finished
        for reference in step.params.values():
            if (
                reference.namespace is Namespace.NEORC
                and reference.name in _FILLED_IN_LATER
            ):
                continue
            if resolve(self.definition, self.state, address, reference) is None:
                return
        if isinstance(step, SubFlowStep):
            self.actions.append(
                StartSubRun(
                    address,
                    flow=step.flow,
                    params=step.params,
                    fixed_params=step.fixed_params,
                )
            )
            return
        self.actions.append(
            PublishTask(
                address,
                queue=step.queue,
                handler=step.handler,
                params=step.params,
                fixed_params=step.fixed_params,
            )
        )
