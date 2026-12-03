# Copyright 2026 The neorc Authors
# SPDX-License-Identifier: Apache-2.0

"""What happens next for a run: pure, no I/O.

``plan`` looks at a run's definition and its state and returns the actions that
move it forward. It decides from the state alone, never from what happened
last, so asking twice, or after a redelivered event, plans the same actions;
publishing a task is idempotent by its address, so applying them twice is safe.

The scheduler gathers the input, calls ``plan`` and applies the actions. See
contributing/in-memory-first.md, rule 3.

A run a caller starts plans ``MAX_BRANCHES`` branches at most over its list
inputs: a fan-out plans a branch per item at once, and the items of a list
input are picked by whoever starts the run, so fan-outs over them nested in one
another must not multiply them. A fan-out over a range or a task's output is
not held to it. Nor is a sub-flow run, unless its parent hands it a caller's
list, or calls it in a branch of a fan-out over one: ``sub_run_limit`` gives
what each sub-flow instance may then plan, so a sub-flow cannot multiply them
either.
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
"""The most fan-out branches a run a caller starts plans over its list inputs."""


@dataclass(frozen=True, slots=True)
class BranchLimit:
    """What a run may plan over the lists whoever started its tree picked.

    It plans ``max_branches`` branches at most: those of every fan-out over one
    of ``lists``, the list inputs that hold such a list, every list input for
    ``None``, and of every fan-out inside one. With ``every_fan_out``, those of
    every fan-out of the run: it is a sub-flow run its parent calls in a branch
    of such a fan-out, which would count them were they the parent's own.
    """

    max_branches: int = MAX_BRANCHES
    lists: frozenset[str] | None = None
    every_fan_out: bool = False

    def counts(self, definition: FlowDefinition, fan_out: FanOutStep) -> bool:
        """Whether ``fan_out`` runs over one of ``lists``."""
        over = fan_out.over
        if over is None or over.namespace is not Namespace.INPUTS:
            return False
        if self.lists is not None and over.name not in self.lists:
            return False
        declared = definition.inputs.get(over.name)
        return declared is not None and declared.is_list


TOP_LEVEL_LIMIT = BranchLimit()
"""What a run a caller starts may plan: ``MAX_BRANCHES`` over all its list inputs."""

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
    limit: BranchLimit | None = TOP_LEVEL_LIMIT,
) -> list[Action]:
    """The actions that move a run forward from ``state``.

    Every task and sub-flow instance that is ready and not started yet is
    published or started, in file order, branches and iterations in increasing
    order. A switch runs the steps of the case its ``on`` names, and no other
    case. Once every step has finished, the run succeeds. A run that can go no
    further, because a task or sub-flow run failed or the flow cannot carry on,
    gets a single ``FailRun`` instead of anything else.

    A run may plan what ``limit`` says over the lists a caller picked: the
    branches of every fan-out over one of them and of every fan-out inside
    one, as far as their widths are known. One that would plan more fails
    before it starts any of them. ``TOP_LEVEL_LIMIT`` for a run a caller starts,
    what ``sub_run_limit`` of its parent says for a sub-flow run; ``None``, no
    limit, for one none of whose fan-outs counts.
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
        if limit is not None:
            _ListBranches(definition, state, limit).count()
        if all(planner.finished(step, ()) for step in definition.steps):
            return [SucceedRun(definition.output)]
        planner.scope(definition.steps, ())
    except _RunFailed as failure:
        return [FailRun(failure.reason)]
    except ResolutionError as exc:
        return [FailRun(str(exc))]
    return planner.actions


def sub_run_counts(
    definition: FlowDefinition, address: Address, limit: BranchLimit | None
) -> bool:
    """Whether ``sub_run_limit`` gives the sub-flow run at ``address`` a limit.

    It needs the definition alone, not the state: a scheduler asks it before
    it reads the parent's state, which only the share needs.
    """
    return _counted(definition, address, limit) is not None


def sub_run_limit(
    definition: FlowDefinition,
    state: RunState,
    address: Address,
    limit: BranchLimit | None,
) -> BranchLimit | None:
    """What the sub-flow run at ``address`` of a run held to ``limit`` may plan.

    Its lists are the params its parent hands it straight from one of the
    parent's own, and every fan-out of it counts when the parent calls it in a
    branch of a fan-out that counts. Each instance of the sub-flow step may
    plan an even share of ``limit``: ``max_branches`` over the widths of every
    fan-out around it, a range or a task's output too, since each of their
    branches calls it once more. These widths are known once the sub-flow run
    starts and never change, so neither does its share. ``None`` when nothing
    of the sub-flow run counts, as ``sub_run_counts`` tells without the state.
    """
    counted = _counted(definition, address, limit)
    if counted is None or limit is None:
        return None
    lists, every_fan_out = counted
    share = limit.max_branches
    for depth, container in enumerate(definition.enclosing(address.step)):
        if not isinstance(container, FanOutStep):
            continue
        width = fan_out_width(definition, state, container, address.scope[:depth])
        # Known, and not 0, once a branch of it starts the sub-flow run.
        share = share // width if width else 0
    return BranchLimit(share, lists, every_fan_out)


def _counted(
    definition: FlowDefinition, address: Address, limit: BranchLimit | None
) -> tuple[frozenset[str], bool] | None:
    """The lists and ``every_fan_out`` of the sub-flow run at ``address``.

    From the definition alone; ``None`` when nothing of the sub-flow run counts.
    """
    if limit is None:
        return None
    step = definition.step(address.step)
    assert isinstance(step, SubFlowStep)
    every_fan_out = limit.every_fan_out or any(
        isinstance(container, FanOutStep) and limit.counts(definition, container)
        for container in definition.enclosing(address.step)
    )
    lists = frozenset(
        param
        for param, reference in step.params.items()
        if reference.namespace is Namespace.INPUTS
        and (limit.lists is None or reference.name in limit.lists)
        and (declared := definition.inputs.get(reference.name)) is not None
        and declared.is_list
    )
    if not lists and not every_fan_out:
        return None
    return lists, every_fan_out


class _ListBranches:
    """Counts the branches a run plans over its list inputs.

    Every branch of a fan-out the limit counts, and of every fan-out inside
    one, whose width is known; in the current iteration of a loop and the
    chosen case of a switch. Only the steps that hold such a fan-out are
    walked, so a flow with none walks no branch. Raises ``_RunFailed`` as soon
    as the branches pass ``max_branches``, so counting costs no more than that.
    """

    def __init__(
        self, definition: FlowDefinition, state: RunState, limit: BranchLimit
    ) -> None:
        self.definition = definition
        self.state = state
        self.limit = limit
        self.max_branches = limit.max_branches
        self.branches = 0
        self.holding: dict[int, bool] = {}

    def count(self) -> None:
        self.scope(self.definition.steps, (), counting=self.limit.every_fan_out)

    def scope(self, steps: tuple[Step, ...], scope: Scope, *, counting: bool) -> None:
        for step in steps:
            if counting or self.holds_list_fan_out(step):
                self.step(step, scope, counting=counting)

    def step(self, step: Step, scope: Scope, *, counting: bool) -> None:
        if isinstance(step, LoopStep):
            current = max(self.state.last(scope, step.name), 1)
            self.scope(step.steps, (*scope, (step.name, current)), counting=counting)
        elif isinstance(step, SwitchStep):
            case = switch_case(self.definition, self.state, step, scope)
            if case is not None:
                self.scope(case.steps, scope, counting=counting)
        elif isinstance(step, FanOutStep):
            counting = counting or self.over_list_input(step)
            width = fan_out_width(self.definition, self.state, step, scope)
            if width is None:
                return
            if counting:
                self.branches += width
                if self.branches > self.max_branches:
                    raise _RunFailed(
                        f"{Address(step.name, scope)}: {width} more fan-out "
                        "branches take the run past the "
                        f"{self.max_branches} it may plan over its list inputs"
                    )
            for index in range(1, width + 1):
                self.scope(step.steps, (*scope, (step.name, index)), counting=counting)

    def over_list_input(self, fan_out: FanOutStep) -> bool:
        return self.limit.counts(self.definition, fan_out)

    def holds_list_fan_out(self, step: Step) -> bool:
        """Whether ``step`` is, or holds, a fan-out over a list input."""
        known = self.holding.get(id(step))
        if known is None:
            known = self.holding[id(step)] = self.finds_list_fan_out(step)
        return known

    def finds_list_fan_out(self, step: Step) -> bool:
        if isinstance(step, FanOutStep):
            return self.over_list_input(step) or any(
                self.holds_list_fan_out(inner) for inner in step.steps
            )
        if isinstance(step, LoopStep):
            return any(self.holds_list_fan_out(inner) for inner in step.steps)
        if isinstance(step, SwitchStep):
            return any(
                self.holds_list_fan_out(inner)
                for case in step.cases
                for inner in case.steps
            )
        return False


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
