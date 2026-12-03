# Copyright 2026 The neorc Authors
# SPDX-License-Identifier: Apache-2.0

"""What happens next for a run: pure, no I/O.

``plan`` looks at a run's definition and its state and returns the actions that
move it forward. It decides from the state alone, never from what happened
last, so asking twice, or after a redelivered event, plans the same actions;
publishing a task is idempotent by its address, so applying them twice is safe.

The scheduler gathers the input, calls ``plan`` and applies the actions. See
contributing/in-memory-first.md, rule 3.

A run a caller starts may nest ``MAX_BRANCHES`` branches at most over its list
inputs: a fan-out plans a branch per item at once, and the items of a list
input are picked by whoever starts the run, so fan-outs over them nested in one
another must not multiply them. Nesting multiplies, and nothing else does:
fan-outs side by side, one after the other, in loop iterations or in cases of a
switch each get the whole of it. Only the widths of fan-outs over list inputs
and of ranges count, which the inputs and the definition decide, so
``branch_problem`` tells before the run starts whether it passes, and the
manager refuses such a run. A fan-out over a task's output is not held to it.
Nor is a sub-flow run, unless its parent hands it a caller's list, or calls it
in a branch of a fan-out over one: ``sub_run_limit`` gives what each sub-flow
instance may then plan, so a sub-flow cannot multiply them either.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from neorc_core._errors import ResolutionError
from neorc_core._values import JsonValue
from neorc_core.flows import (
    Address,
    Case,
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
"""The most fan-out branches a run a caller starts nests over its list inputs."""


@dataclass(frozen=True, slots=True)
class BranchLimit:
    """What a run may nest over the lists whoever started its tree picked.

    Fan-outs nested in one another may multiply to ``max_branches`` branches at
    most, where one of them runs over one of ``lists``, the list inputs that
    hold such a list, every list input for ``None``. With ``every_fan_out``,
    fan-outs nested in one another anywhere in the run count: it is a sub-flow
    run its parent calls in a branch of such a fan-out, which would count them
    were they the parent's own. Their widths count as they would there: a
    range's and a fan-out's over one of ``lists``, any other list's as one
    branch, like a task's output. ``share_of`` says, for a failure reason, whose
    share ``max_branches`` is: ``None`` for a run a caller starts.
    """

    max_branches: int = MAX_BRANCHES
    lists: frozenset[str] | None = None
    every_fan_out: bool = False
    share_of: str | None = field(default=None, compare=False)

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
"""What a run a caller starts may nest: ``MAX_BRANCHES`` over all its list inputs."""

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

    A run may nest what ``limit`` says over the lists a caller picked, as
    ``branch_problem`` counts them from its inputs alone. One that would nest
    more fails at its first plan, before it plans anything: the manager
    refuses to start such a run a caller starts, so this fails a sub-flow run.
    ``TOP_LEVEL_LIMIT`` for a run a caller starts, what ``sub_run_limit`` of
    its parent says for a sub-flow run; ``None``, no limit, for one none of
    whose fan-outs counts.
    """
    failed = sorted(
        address
        for address, result in state.steps.items()
        if result.outcome is Outcome.FAILED
    )
    if failed:
        return [FailRun(f"{failed[0]} failed")]
    if limit is not None:
        problem = branch_problem(definition, state.inputs, limit)
        if problem is not None:
            return [FailRun(problem)]
    planner = _Planner(definition, state)
    try:
        if all(planner.finished(step, ()) for step in definition.steps):
            return [SucceedRun(definition.output)]
        planner.scope(definition.steps, ())
    except _RunFailed as failure:
        return [FailRun(failure.reason)]
    except ResolutionError as exc:
        return [FailRun(str(exc))]
    return planner.actions


def branch_problem(
    definition: FlowDefinition,
    inputs: Mapping[str, JsonValue],
    limit: BranchLimit = TOP_LEVEL_LIMIT,
) -> str | None:
    """Why a run with ``inputs`` would nest more branches than ``limit``, or ``None``.

    Fan-outs nested in one another multiply: a run plans, down its deepest
    nesting, the product of their widths. The run's count is the largest such
    product among the nestings that hold a fan-out ``limit`` counts, or any
    nesting with ``every_fan_out``. Only the widths of fan-outs over list
    inputs and of ranges count; a fan-out over a task's output counts as one
    branch, its width being the flow's to decide. Fan-outs side by side, one
    after another, in iterations of a loop or in cases of a switch do not
    multiply one another: the largest counts. A switch choosing on an input
    counts the case it names, any other switch its largest case.

    From the definition and the inputs alone, which never change in a run: the
    manager asks it before it starts a run, the planner on every plan.
    """
    nesting = _nesting(
        definition, inputs, definition.steps, limit, counted=limit.every_fan_out
    )
    if nesting is None or nesting.branches <= limit.max_branches:
        return None
    names = " > ".join(name for name, _ in nesting.path) or definition.name
    if len(nesting.path) > 1:
        widths = " x ".join(str(width) for _, width in nesting.path)
        branches = f"{widths} = {nesting.branches} nested fan-out branches"
    else:
        branches = f"{nesting.branches} fan-out branches"
    if limit.share_of is None:
        allowed = "it may plan over its list inputs"
    else:
        allowed = f"it may plan: {limit.share_of}"
    return f"{names}: {branches}, past the {limit.max_branches} {allowed}"


def sub_run_counts(
    definition: FlowDefinition, address: Address, limit: BranchLimit | None
) -> bool:
    """Whether ``sub_run_limit`` gives the sub-flow run at ``address`` a limit.

    It needs the definition alone, not the parent's inputs, which only the
    share needs.
    """
    return _counted(definition, address, limit) is not None


def sub_run_limit(
    definition: FlowDefinition,
    inputs: Mapping[str, JsonValue],
    address: Address,
    limit: BranchLimit | None,
    *,
    parent_run: str | None = None,
) -> BranchLimit | None:
    """What the sub-flow run at ``address`` of a run held to ``limit`` may plan.

    Its lists are the params its parent hands it straight from one of the
    parent's own, and every fan-out of it counts when the parent calls it in a
    branch of a fan-out that counts. Each instance of the sub-flow step may
    nest an even share of ``limit``: ``max_branches`` over the product of the
    widths of the fan-outs around it that ``branch_problem`` counts, since each
    of their branches calls it once more. These widths come from the parent's
    ``inputs`` and definition alone, so its share never changes, and no state
    of the parent is needed. ``parent_run`` names the parent in the share's
    ``share_of``. ``None`` when nothing of the sub-flow run counts, as
    ``sub_run_counts`` tells without the inputs.
    """
    counted = _counted(definition, address, limit)
    if counted is None or limit is None:
        return None
    lists, every_fan_out = counted
    around = 1
    for container in definition.enclosing(address.step):
        if isinstance(container, FanOutStep):
            around *= _width(definition, inputs, container, limit)
    # Not 0, once a branch of each fan-out around it starts the sub-flow run.
    share = limit.max_branches // around if around else 0
    parent = "its parent" if parent_run is None else f"its parent run {parent_run}"
    share_of = f"its share of the {limit.max_branches} {parent} may plan, as {address}"
    if around > 1:
        share_of += f" inside {around} fan-out branches"
    return BranchLimit(share, lists, every_fan_out, share_of)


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


@dataclass(frozen=True, slots=True)
class _Nesting:
    """The most branches fan-outs nested in one another plan, and those fan-outs.

    ``path`` holds the fan-outs that multiply, outermost first, each with its
    width.
    """

    branches: int
    path: tuple[tuple[str, int], ...] = ()


def _nesting(
    definition: FlowDefinition,
    inputs: Mapping[str, JsonValue],
    steps: tuple[Step, ...],
    limit: BranchLimit,
    *,
    counted: bool,
) -> _Nesting | None:
    """The largest nesting among ``steps``, side by side: none multiplies another.

    ``counted`` when a fan-out around them counts, so that a nesting holding no
    counted fan-out counts too. ``None`` when none counts.
    """
    best = _Nesting(1) if counted else None
    for step in steps:
        found = _step_nesting(definition, inputs, step, limit, counted=counted)
        if found is not None and (best is None or found.branches > best.branches):
            best = found
    return best


def _step_nesting(
    definition: FlowDefinition,
    inputs: Mapping[str, JsonValue],
    step: Step,
    limit: BranchLimit,
    *,
    counted: bool,
) -> _Nesting | None:
    if isinstance(step, LoopStep):
        # One iteration at a time: iterations do not multiply.
        return _nesting(definition, inputs, step.steps, limit, counted=counted)
    if isinstance(step, SwitchStep):
        chosen = _chosen_case(step, inputs)
        cases = step.cases if chosen is None else (chosen,)
        best: _Nesting | None = None
        for case in cases:
            found = _nesting(definition, inputs, case.steps, limit, counted=counted)
            if found is not None and (best is None or found.branches > best.branches):
                best = found
        return best
    if isinstance(step, FanOutStep):
        inner = _nesting(
            definition,
            inputs,
            step.steps,
            limit,
            counted=counted or limit.counts(definition, step),
        )
        if inner is None:
            return None
        if step.over is not None and not _counts_width(definition, step, limit):
            return inner  # a task's output: the flow's own to decide
        width = _width(definition, inputs, step, limit)
        if inner.branches == 0:  # no branch inside: its own still count
            return _Nesting(width, ((step.name, width),))
        return _Nesting(width * inner.branches, ((step.name, width), *inner.path))
    return _Nesting(1) if counted else None


def _counts_width(
    definition: FlowDefinition, fan_out: FanOutStep, limit: BranchLimit
) -> bool:
    """Whether the width of ``fan_out`` multiplies the fan-outs inside it.

    A range's does, and a fan-out's over one of the caller's lists. Any other
    list, even with ``every_fan_out``, counts as one branch, like a task's
    output: a sub-flow run's lists its parent's tasks make are not counted.
    """
    if fan_out.over is None:
        return True  # a range
    return limit.counts(definition, fan_out)


def _width(
    definition: FlowDefinition,
    inputs: Mapping[str, JsonValue],
    fan_out: FanOutStep,
    limit: BranchLimit,
) -> int:
    """The width of ``fan_out`` that counts, from the inputs: ``1`` if it does not."""
    if not _counts_width(definition, fan_out, limit):
        return 1
    if fan_out.over is None:
        assert fan_out.range is not None
        return fan_out.range
    items = inputs.get(fan_out.over.name)
    # Not a list: the run fails when it reaches the fan-out.
    return len(items) if isinstance(items, list) else 0


def _chosen_case(switch: SwitchStep, inputs: Mapping[str, JsonValue]) -> Case | None:
    """The case a switch choosing on an input names, ``None`` if not known yet."""
    if switch.on.namespace is not Namespace.INPUTS:
        return None
    value = inputs.get(switch.on.name)
    return switch.case(value) if isinstance(value, str) else None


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
