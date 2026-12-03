# Copyright 2026 The neorc Authors
# SPDX-License-Identifier: Apache-2.0

"""The planner: plain data in, actions out."""

import importlib.util
from collections.abc import Callable, Mapping
from pathlib import Path
from textwrap import dedent
from types import ModuleType
from typing import Any

import pytest

from neorc_core import _values
from neorc_core._planner import (
    MAX_BRANCHES,
    TOP_LEVEL_LIMIT,
    Action,
    BranchLimit,
    FailRun,
    PublishTask,
    StartSubRun,
    SucceedRun,
    branch_problem,
    plan,
    sub_run_counts,
    sub_run_limit,
)
from neorc_core._values import JsonValue
from neorc_core.flows import (
    Address,
    FlowDefinition,
    Namespace,
    Outcome,
    Reference,
    RunState,
    StepResult,
    load_flow_yaml,
    load_flows,
    resolve,
)

EXAMPLES = Path(__file__).parents[3] / "examples"
WORDPLAY = {f.name: f for f in load_flows(EXAMPLES / "wordplay" / "flows")}
PICKER = WORDPLAY["word_picker"]
ROUNDS = WORDPLAY["word_picker_rounds"]


def ok(value: JsonValue = None) -> StepResult:
    return StepResult(Outcome.SUCCEEDED, value)


RUNNING = StepResult(Outcome.RUNNING)
FAILED = StepResult(Outcome.FAILED)


def at(step: str, *scope: tuple[str, int]) -> Address:
    return Address(step, tuple(scope))


def flow(steps: str) -> FlowDefinition:
    return load_flow_yaml(
        "name: f\nversion: 1.0.0\nsteps:\n"
        + "".join(f"  {line}\n" for line in dedent(steps).splitlines())
    )


def published(actions: list[Action]) -> list[str]:
    """The addresses of the tasks the actions publish, as text."""
    assert all(isinstance(action, PublishTask) for action in actions), actions
    return [
        str(action.address) for action in actions if isinstance(action, PublishTask)
    ]


def state(steps: Mapping[Address, StepResult]) -> RunState:
    return RunState({}, dict(steps))


def picker(steps: Mapping[Address, StepResult]) -> RunState:
    """word_picker's state, with its inputs."""
    inputs: dict[str, JsonValue] = {"sentence": "a: b c d", "preferred_letter": "b"}
    return RunState(inputs, dict(steps))


def load_handlers(path: Path) -> Callable[[str], Callable[..., Any]]:
    spec = importlib.util.spec_from_file_location(f"handlers_{path.parent.name}", path)
    assert spec is not None and spec.loader is not None
    module: ModuleType = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return lambda handler: getattr(module, handler.partition(":")[2])


def run_to_the_end(
    definition: FlowDefinition,
    handlers: Callable[[str], Callable[..., Any]],
    inputs: Mapping[str, JsonValue],
) -> tuple[RunState, Action]:
    """Apply every action at once, running tasks and sub-flows, until the run ends.

    Values cross the JSON boundary the way a worker's do: handlers get them
    decoded, and their results are encoded.
    """
    current = RunState(inputs, {})
    for _ in range(1000):
        actions = plan(definition, current)
        assert actions, "a run that is not over always has something to do"
        if isinstance(actions[0], SucceedRun | FailRun):
            assert len(actions) == 1
            return current, actions[0]
        steps = dict(current.steps)
        for action in actions:
            assert isinstance(action, PublishTask | StartSubRun)
            arguments: dict[str, JsonValue] = dict(action.fixed_params)
            # What the manager and the worker fill in.
            filled_in: dict[str, JsonValue] = {
                "flow_run_id": "run-1",
                "task_id": str(action.address),
                "attempts": 1,
            }
            for name, reference in action.params.items():
                if reference.namespace is Namespace.NEORC and (
                    reference.name in filled_in
                ):
                    arguments[name] = filled_in[reference.name]
                    continue
                resolved = resolve(definition, current, action.address, reference)
                assert resolved is not None, (action.address, reference)
                arguments[name] = resolved.value
            if isinstance(action, StartSubRun):
                steps[action.address] = sub_run(action.flow, handlers, arguments)
            else:
                function = handlers(action.handler)
                result = function(**_values.decode(arguments))
                steps[action.address] = ok(_values.encode(result))
        current = RunState(inputs, steps)
    raise AssertionError("the run did not settle")


def sub_run(
    flow_name: str,
    handlers: Callable[[str], Callable[..., Any]],
    inputs: Mapping[str, JsonValue],
) -> StepResult:
    """Run a sub-flow to its end, as the scheduler would a child run."""
    child = WORDPLAY[flow_name]
    final, ending = run_to_the_end(child, handlers, inputs)
    if isinstance(ending, FailRun):
        return FAILED
    assert isinstance(ending, SucceedRun)
    if ending.output is None:
        return ok()
    resolved = resolve(child, final, None, ending.output)
    assert resolved is not None
    return ok(resolved.value)


def test_word_picker_runs_to_the_end() -> None:
    handlers = load_handlers(EXAMPLES / "wordplay" / "tasks.py")

    final, ending = run_to_the_end(
        PICKER,
        handlers,
        {"sentence": "potato tomate berry watermelon", "preferred_letter": "t"},
    )

    assert ending == SucceedRun(Reference.parse("tasks.keep_matching_words"))
    assert final.last((), "rounds") == 4
    assert final.last((("rounds", 4),), "picking") == 3
    assert final.get(at("keep_matching_words")) == ok(["potato", "tomate"])


def test_a_run_starts_with_the_steps_that_wait_on_nothing() -> None:
    assert published(plan(PICKER, picker({}))) == ["compose_payload"]


def test_a_published_task_carries_its_definition() -> None:
    (action,) = plan(PICKER, picker({}))

    assert action == PublishTask(
        at("compose_payload"),
        queue="default",
        handler="tasks:compose_payload",
        params={"sentence": Reference.parse("inputs.sentence")},
        fixed_params={},
    )


def test_entering_a_loop_starts_its_first_iteration_and_every_branch() -> None:
    actions = plan(PICKER, picker({at("compose_payload"): ok("p")}))

    assert published(actions) == [
        "rounds[1].picking[1].pick_word",
        "rounds[1].picking[2].pick_word",
        "rounds[1].picking[3].pick_word",
    ]


def test_a_task_already_published_is_not_published_again() -> None:
    running = {
        at("compose_payload"): ok("p"),
        at("pick_word", ("rounds", 1), ("picking", 1)): RUNNING,
        at("pick_word", ("rounds", 1), ("picking", 2)): ok("x"),
    }

    actions = plan(PICKER, picker(running))

    assert published(actions) == [
        "rounds[1].picking[2].extract_word",
        "rounds[1].picking[3].pick_word",
    ]
    assert plan(PICKER, picker(running)) == actions


def one_round(number: int, done: JsonValue) -> dict[Address, StepResult]:
    """Every step of one word_picker iteration, finished."""
    loop = ("rounds", number)
    steps = {}
    for index in (1, 2, 3):
        steps[at("pick_word", loop, ("picking", index))] = ok("pick")
        steps[at("extract_word", loop, ("picking", index))] = ok(f"w{index}")
    steps[at("collect_words", loop)] = ok({"selected_words": [], "len": number})
    steps[at("enough_rounds", loop)] = ok(done)
    return steps


def test_a_fan_in_waits_for_every_branch() -> None:
    steps = {at("compose_payload"): ok("p"), **one_round(1, False)}
    del steps[at("collect_words", ("rounds", 1))]
    del steps[at("enough_rounds", ("rounds", 1))]
    steps[at("extract_word", ("rounds", 1), ("picking", 2))] = RUNNING

    assert published(plan(PICKER, picker(steps))) == []

    steps[at("extract_word", ("rounds", 1), ("picking", 2))] = ok("w2")

    assert published(plan(PICKER, picker(steps))) == ["rounds[1].collect_words"]


def test_an_exit_condition_returning_false_starts_the_next_iteration() -> None:
    steps = {at("compose_payload"): ok("p"), **one_round(1, False)}

    assert published(plan(PICKER, picker(steps))) == [
        "rounds[2].picking[1].pick_word",
        "rounds[2].picking[2].pick_word",
        "rounds[2].picking[3].pick_word",
    ]


def test_an_exit_condition_returning_true_leaves_the_loop() -> None:
    steps = {
        at("compose_payload"): ok("p"),
        **one_round(1, False),
        **one_round(2, True),
    }

    assert published(plan(PICKER, picker(steps))) == ["latest_round"]


def test_after_the_loop_the_run_carries_on_to_the_end() -> None:
    steps = {
        at("compose_payload"): ok("p"),
        **one_round(1, True),
        at("latest_round"): ok({"selected_words": []}),
    }

    assert published(plan(PICKER, picker(steps))) == [
        "grading[1].score_words",
        "grading[2].score_words",
        "grading[3].score_words",
    ]

    for index in (1, 2, 3):
        steps[at("score_words", ("grading", index))] = ok({})

    assert published(plan(PICKER, picker(steps))) == ["keep_matching_words"]

    steps[at("keep_matching_words")] = ok([])

    assert plan(PICKER, picker(steps)) == [
        SucceedRun(Reference.parse("tasks.keep_matching_words"))
    ]


LOOPING = flow(
    """\
    repeat:
      loop: {max_cycles: 2, exit_condition: check}
      steps:
        slow: {handler: m:slow}
        check: {handler: m:check}
    after: {handler: m:after, params: {checks: tasks.check}}
    """
)


def iteration(
    number: int, check: StepResult, slow: StepResult | None = None
) -> dict[Address, StepResult]:
    loop = ("repeat", number)
    return {at("slow", loop): slow or ok(), at("check", loop): check}


def test_the_next_iteration_waits_for_every_step_of_the_current_one() -> None:
    steps = iteration(1, ok(False), slow=RUNNING)

    assert plan(LOOPING, state(steps)) == []


def test_steps_of_one_iteration_that_wait_on_nothing_start_together() -> None:
    assert published(plan(LOOPING, state({}))) == [
        "repeat[1].slow",
        "repeat[1].check",
    ]


def test_a_loop_past_max_cycles_fails_the_run() -> None:
    steps = {**iteration(1, ok(False)), **iteration(2, ok(False))}

    assert plan(LOOPING, state(steps)) == [
        FailRun("repeat: still not done after max_cycles, 2 iterations")
    ]


def test_a_loop_may_leave_on_its_last_allowed_iteration() -> None:
    steps = {**iteration(1, ok(False)), **iteration(2, ok(True))}

    assert published(plan(LOOPING, state(steps))) == ["after"]


@pytest.mark.parametrize("value", [None, 0, 1, "true", [], {"done": True}])
def test_an_exit_condition_that_is_not_a_boolean_fails_the_run(
    value: JsonValue,
) -> None:
    (action,) = plan(LOOPING, state(iteration(1, ok(value))))

    assert isinstance(action, FailRun)
    assert "repeat[1].check" in action.reason
    assert "not true or false" in action.reason


def test_an_exit_condition_still_running_decides_nothing() -> None:
    assert plan(LOOPING, state(iteration(1, RUNNING))) == []


DECORATE = flow(
    """\
    words: {handler: m:words}
    decorate:
      fan_out: {over: tasks.words}
      steps:
        padding:
          loop: {max_cycles: 5, exit_condition: long_enough}
          steps:
            pad: {handler: m:pad, params: {word: neorc.item, count: neorc.loop_count}}
            long_enough: {handler: m:long_enough, params: {pads: tasks.pad}}
    report: {handler: m:report, params: {padded: tasks.pad}}
    """
)


def test_a_fan_out_over_a_list_has_one_branch_per_element() -> None:
    steps = {at("words"): ok(["red", "blue"])}

    assert published(plan(DECORATE, state(steps))) == [
        "decorate[1].padding[1].pad",
        "decorate[2].padding[1].pad",
    ]


def test_loops_in_different_branches_move_on_their_own() -> None:
    first = (("decorate", 1), ("padding", 1))
    second = (("decorate", 2), ("padding", 1))
    steps = {
        at("words"): ok(["red", "blue"]),
        Address("pad", first): ok("red*"),
        Address("long_enough", first): ok(False),
        Address("pad", second): ok("blue*"),
        Address("long_enough", second): ok(True),
    }

    assert published(plan(DECORATE, state(steps))) == ["decorate[1].padding[2].pad"]

    steps[at("pad", ("decorate", 1), ("padding", 2))] = ok("red**")
    steps[at("long_enough", ("decorate", 1), ("padding", 2))] = ok(True)

    assert published(plan(DECORATE, state(steps))) == ["report"]


def test_a_fan_out_over_an_empty_list_is_finished_at_once() -> None:
    assert published(plan(DECORATE, state({at("words"): ok([])}))) == ["report"]


@pytest.mark.parametrize("words", ["red", {"red": 1}, None])
def test_a_fan_out_over_something_not_a_list_fails_the_run(words: JsonValue) -> None:
    (action,) = plan(DECORATE, state({at("words"): ok(words)}))

    assert isinstance(action, FailRun)
    assert "not a list" in action.reason


def test_a_fan_out_waits_for_its_list() -> None:
    assert plan(DECORATE, state({at("words"): RUNNING})) == []


def test_a_range_fan_out_needs_nothing_to_start() -> None:
    fan = flow(
        """\
        each:
          fan_out: {range: 2}
          steps:
            one: {handler: m:one, params: {i: neorc.index}}
        """
    )

    assert published(plan(fan, state({}))) == ["each[1].one", "each[2].one"]


NESTED = load_flow_yaml(
    dedent(
        """\
        name: nested
        version: 1.0.0
        inputs: {a: "list[number]", b: "list[number]"}
        steps:
          outer:
            fan_out: {over: inputs.a}
            steps:
              inner:
                fan_out: {over: inputs.b}
                steps:
                  work: {handler: m:work, params: {x: neorc.item}}
        """
    )
)


def nested(a: int, b: int) -> RunState:
    return RunState({"a": list(range(a)), "b": list(range(b))}, {})


@pytest.mark.parametrize(("a", "b"), [(32, 32), (1, 1024), (1024, 1)])
def test_nested_fan_outs_over_list_inputs_plan_max_branches_in_all(
    a: int, b: int
) -> None:
    """32 outer branches and 32 inner ones in each: 32 * 32 = 1024."""
    actions = plan(NESTED, nested(a, b))

    assert len(published(actions)) == a * b


@pytest.mark.parametrize(("a", "b"), [(32, 33), (2, 513), (1024, 1024), (1025, 0)])
def test_nested_fan_outs_past_max_branches_fail_the_run(a: int, b: int) -> None:
    """Each list holds 1024 items at most, but nesting multiplies them."""
    (action,) = plan(NESTED, nested(a, b))

    assert isinstance(action, FailRun)
    assert f"past the {MAX_BRANCHES} it may plan over its list inputs" in (
        action.reason
    )
    assert branch_problem(NESTED, nested(a, b).inputs) == action.reason


def test_the_reason_names_the_nested_fan_outs_and_their_widths() -> None:
    assert branch_problem(NESTED, nested(32, 33).inputs) == (
        "outer > inner: 32 x 33 = 1056 nested fan-out branches, "
        f"past the {MAX_BRANCHES} it may plan over its list inputs"
    )


def test_max_branches_bounds_what_a_run_plans_over_its_list_inputs() -> None:
    (action,) = plan(NESTED, nested(2, 2), limit=BranchLimit(3))

    assert isinstance(action, FailRun)
    assert "past the 3 it may plan" in action.reason
    assert len(published(plan(NESTED, nested(2, 2), limit=BranchLimit(4)))) == 4


SIDE_BY_SIDE = load_flow_yaml(
    dedent(
        """\
        name: side_by_side
        version: 1.0.0
        inputs: {orders: "list[dict]", customers: "list[dict]"}
        steps:
          check:
            fan_out: {over: inputs.orders}
            steps:
              one: {handler: m:check, params: {order: neorc.item}}
          ship:
            fan_out: {over: inputs.orders}
            steps:
              two: {handler: m:ship, params: {order: neorc.item, after: tasks.one}}
          greet:
            fan_out: {over: inputs.customers}
            steps:
              three: {handler: m:greet, params: {customer: neorc.item}}
          again:
            loop: {max_cycles: 3, exit_condition: done}
            steps:
              each:
                fan_out: {over: inputs.orders}
                steps:
                  four: {handler: m:four, params: {order: neorc.item}}
              done: {handler: m:done, params: {after: tasks.four}}
        """
    )
)


def test_fan_outs_side_by_side_each_take_a_whole_list() -> None:
    """One after another, side by side or in loop iterations: none multiplies.

    Two fan-outs over the same 1024 orders, one waiting on the other, one over
    1024 customers beside them and one in each iteration of a loop.
    """
    full: list[JsonValue] = [{"id": i} for i in range(MAX_BRANCHES)]
    inputs: dict[str, JsonValue] = {"orders": full, "customers": full}

    assert branch_problem(SIDE_BY_SIDE, inputs) is None
    actions = plan(SIDE_BY_SIDE, RunState(inputs, {}))
    assert len(published(actions)) == 3 * MAX_BRANCHES


def test_a_fan_out_inside_a_full_list_fan_out_multiplies_it_by_its_width() -> None:
    """A range of 1 inside a fan-out over 1024 items plans 1024 branches."""
    fan = load_flow_yaml(
        dedent(
            """\
            name: within_one
            version: 1.0.0
            inputs: {a: "list[number]"}
            steps:
              outer:
                fan_out: {over: inputs.a}
                steps:
                  inner:
                    fan_out: {range: 1}
                    steps:
                      work: {handler: m:work}
            """
        )
    )
    inputs: dict[str, JsonValue] = {"a": list(range(MAX_BRANCHES))}

    assert branch_problem(fan, inputs) is None
    assert len(published(plan(fan, RunState(inputs, {})))) == MAX_BRANCHES


SWITCHED = load_flow_yaml(
    dedent(
        """\
        name: switched
        version: 1.0.0
        inputs: {mode: string, a: "list[number]"}
        steps:
          which:
            switch:
              on: inputs.mode
              cases:
                flat:
                  output: null
                  steps:
                    flat_each:
                      fan_out: {over: inputs.a}
                      steps:
                        one: {handler: m:one}
                deep:
                  output: null
                  steps:
                    deep_each:
                      fan_out: {over: inputs.a}
                      steps:
                        deeper:
                          fan_out: {range: 2}
                          steps:
                            two: {handler: m:two}
        """
    )
)


@pytest.mark.parametrize(("mode", "fails"), [("flat", False), ("deep", True)])
def test_a_switch_on_an_input_counts_the_case_it_names(mode: str, fails: bool) -> None:
    inputs: dict[str, JsonValue] = {"mode": mode, "a": list(range(600))}

    assert (branch_problem(SWITCHED, inputs) is not None) is fails


def test_a_run_with_no_limit_plans_every_branch() -> None:
    """A sub-flow run none of whose fan-outs counts."""
    actions = plan(NESTED, nested(40, 40), limit=None)

    assert len(published(actions)) == 40 * 40


def test_only_the_lists_a_caller_picked_count() -> None:
    """A sub-flow run handed ``b`` by its caller: inner counts, outer not.

    ``a`` comes from its parent's tasks, so it multiplies nothing, as a task's
    output would not.
    """
    limit = BranchLimit(MAX_BRANCHES, frozenset({"b"}))

    assert len(published(plan(NESTED, nested(40, 26), limit=limit))) == 40 * 26
    (action,) = plan(NESTED, nested(1, MAX_BRANCHES + 1), limit=limit)
    assert isinstance(action, FailRun)
    assert action.reason.startswith("inner:")


def test_every_fan_out_counts_in_a_branch_of_a_callers_list() -> None:
    fan = flow(
        """        each:
          fan_out: {range: 3}
          steps:
            one: {handler: m:one}
        """
    )

    (action,) = plan(fan, state({}), limit=BranchLimit(2, frozenset(), True))
    assert isinstance(action, FailRun)
    assert "past the 2 it may plan" in action.reason
    assert plan(fan, state({}), limit=BranchLimit(2, frozenset())) != [action]


def test_a_sub_flow_runs_task_made_list_is_not_counted() -> None:
    """In a branch of a caller's list, ``lines`` came from its parent's tasks.

    It counts as one branch, like a task's output in that branch would: 20
    lines plan with a share of 10, and the range of 3 inside each still counts.
    """
    child = load_flow_yaml(
        dedent(
            """\
            name: ship
            version: 1.0.0
            inputs: {lines: "list[dict]"}
            steps:
              each:
                fan_out: {over: inputs.lines}
                steps:
                  boxes:
                    fan_out: {range: 3}
                    steps:
                      one: {handler: m:one}
            """
        )
    )
    lines: list[JsonValue] = [{"id": i} for i in range(20)]
    limit = BranchLimit(10, frozenset(), every_fan_out=True)

    actions = plan(child, RunState({"lines": lines}, {}), limit=limit)

    assert branch_problem(child, {"lines": lines}, limit) is None
    assert len(published(actions)) == 20 * 3
    (action,) = plan(
        child, RunState({"lines": lines}, {}), limit=BranchLimit(2, frozenset(), True)
    )
    assert isinstance(action, FailRun)
    assert action.reason.startswith("boxes: 3 fan-out branches, past the 2")


def test_a_sub_flow_in_a_list_fan_out_plans_the_lists_its_parents_tasks_make() -> None:
    """The same steps as a task's output inside a list fan-out, in a sub-flow.

    Each of the 100 sub-flow runs may plan 1024 // 100 = 10, and plans its 20
    lines, as the parent would plan them were the steps its own.
    """
    parent = load_flow_yaml(
        dedent(
            """\
            name: orders
            version: 1.0.0
            inputs: {orders: "list[dict]"}
            steps:
              each:
                fan_out: {over: inputs.orders}
                steps:
                  lines: {handler: m:lines, params: {order: neorc.item}}
                  ship: {flow: ship, params: {lines: tasks.lines}}
            """
        )
    )
    child = load_flow_yaml(
        dedent(
            """\
            name: ship
            version: 1.0.0
            inputs: {lines: "list[dict]"}
            steps:
              line:
                fan_out: {over: inputs.lines}
                steps:
                  inner: {flow: pack, params: {line: inputs.lines}}
            """
        )
    )
    orders: list[JsonValue] = [{"id": i} for i in range(100)]
    lines: list[JsonValue] = [{"id": i} for i in range(20)]

    limit = sub_run_limit(
        parent, {"orders": orders}, at("ship", ("each", 7)), TOP_LEVEL_LIMIT
    )
    actions = plan(child, RunState({"lines": lines}, {}), limit=limit)

    assert limit == BranchLimit(10, frozenset(), every_fan_out=True)
    assert len(actions) == 20
    assert all(isinstance(action, StartSubRun) for action in actions)
    # Its own sub-flows share the 10 as one branch each, not as 20.
    inner = sub_run_limit(child, {"lines": lines}, at("inner", ("line", 3)), limit)
    assert inner == BranchLimit(10, frozenset(), every_fan_out=True)


def test_a_range_is_not_held_to_max_branches() -> None:
    """A fan-out over a range or a task's output plans every branch, as before."""
    fan = flow(
        f"""\
        each:
          fan_out: {{range: {MAX_BRANCHES + 1}}}
          steps:
            one: {{handler: m:one}}
        """
    )

    assert len(published(plan(fan, state({})))) == MAX_BRANCHES + 1


def test_a_task_output_inside_a_list_fan_out_is_not_counted() -> None:
    """The flow's own tasks decide its width: no run fails partway for it."""
    fan = load_flow_yaml(
        dedent(
            """\
            name: lines
            version: 1.0.0
            inputs: {orders: "list[dict]"}
            steps:
              each:
                fan_out: {over: inputs.orders}
                steps:
                  lines: {handler: m:lines, params: {order: neorc.item}}
                  line:
                    fan_out: {over: tasks.lines}
                    steps:
                      one: {handler: m:one, params: {line: neorc.item}}
            """
        )
    )
    orders: list[JsonValue] = [{"id": i} for i in range(100)]
    done = RunState(
        {"orders": orders},
        {at("lines", ("each", i)): ok(list(range(20))) for i in range(1, 101)},
    )

    assert branch_problem(fan, {"orders": orders}) is None
    assert len(published(plan(fan, done))) == 100 * 20


def test_a_task_output_is_not_held_to_max_branches() -> None:
    fan = flow(
        """\
        items: {handler: m:items}
        each:
          fan_out: {over: tasks.items}
          steps:
            one: {handler: m:one, params: {x: neorc.item}}
        """
    )
    done = state({at("items"): ok(list(range(MAX_BRANCHES + 1)))})

    assert len(published(plan(fan, done))) == MAX_BRANCHES + 1


WITHIN_A_RANGE = load_flow_yaml(
    dedent(
        """\
        name: within
        version: 1.0.0
        inputs: {a: "list[number]"}
        steps:
          outer:
            fan_out: {range: 2}
            steps:
              inner:
                fan_out: {over: inputs.a}
                steps:
                  deeper:
                    fan_out: {range: 2}
                    steps:
                      work: {handler: m:work}
        """
    )
)


@pytest.mark.parametrize(("items", "fails"), [(256, False), (257, True)])
def test_branches_over_a_list_input_and_inside_it_count(
    items: int, fails: bool
) -> None:
    """Every range nesting with a list input multiplies it, around it or inside.

    2 * 256 * 2 makes 1024; 257 items make 1028.
    """
    actions = plan(WITHIN_A_RANGE, RunState({"a": list(range(items))}, {}))

    if fails:
        (action,) = actions
        assert isinstance(action, FailRun)
        assert action.reason.startswith("outer > inner > deeper: 2 x 257 x 2 = ")
    else:
        assert len(published(actions)) == 2 * items * 2


SPREAD = load_flow_yaml(
    dedent(
        """\
        name: spread
        version: 1.0.0
        inputs: {items: "list[number]", words: "list[string]"}
        steps:
          made: {handler: m:made}
          each:
            fan_out: {range: 4}
            steps:
              call: {flow: child, params: {items: inputs.items, made: tasks.made}}
          over:
            fan_out: {over: inputs.items}
            steps:
              inside: {flow: child, params: {made: tasks.made}}
          once: {flow: child, params: {made: tasks.made, words: inputs.words}}
          plain: {flow: child, params: {made: tasks.made}}
        """
    )
)
SPREAD_INPUTS: dict[str, JsonValue] = {"items": list(range(8)), "words": ["a"]}


def test_a_sub_flow_run_handed_a_callers_list_gets_a_share() -> None:
    """Each of the 4 branches of the range calls it once: a quarter each."""
    call = at("call", ("each", 2))

    limit = sub_run_limit(SPREAD, SPREAD_INPUTS, call, TOP_LEVEL_LIMIT)

    assert limit == BranchLimit(MAX_BRANCHES // 4, frozenset({"items"}))


def test_a_sub_flow_run_in_a_branch_of_a_callers_list_counts_every_fan_out() -> None:
    inside = at("inside", ("over", 3))

    limit = sub_run_limit(SPREAD, SPREAD_INPUTS, inside, TOP_LEVEL_LIMIT)

    assert limit == BranchLimit(MAX_BRANCHES // 8, frozenset(), every_fan_out=True)


def test_a_sub_flow_run_outside_any_fan_out_may_plan_its_parents_whole_limit() -> None:
    limit = sub_run_limit(SPREAD, SPREAD_INPUTS, at("once"), BranchLimit(100))

    assert limit == BranchLimit(100, frozenset({"words"}))


@pytest.mark.parametrize(
    ("address", "parent"),
    [
        (at("plain"), TOP_LEVEL_LIMIT),
        (at("call", ("each", 1)), BranchLimit(lists=frozenset({"words"}))),
        (at("call", ("each", 1)), None),
    ],
)
def test_a_sub_flow_run_handed_no_callers_list_has_no_limit(
    address: Address, parent: BranchLimit | None
) -> None:
    """Its list inputs come from its parent's tasks, like a task's output."""
    assert sub_run_limit(SPREAD, SPREAD_INPUTS, address, parent) is None
    assert not sub_run_counts(SPREAD, address, parent)


@pytest.mark.parametrize(
    "address", [at("call", ("each", 2)), at("inside", ("over", 3)), at("once")]
)
def test_whether_a_sub_flow_run_counts_needs_no_inputs(address: Address) -> None:
    assert sub_run_counts(SPREAD, address, TOP_LEVEL_LIMIT)
    assert sub_run_limit(SPREAD, SPREAD_INPUTS, address, TOP_LEVEL_LIMIT) is not None


def test_a_callers_list_handed_down_cannot_multiply_its_branches() -> None:
    """The parent fans out over 40 items and hands them to each branch's child.

    40 + 40 * 40 = 1640 branches, were the child's its own; each child may
    plan 1024 // 40 = 25, and fails for its 40.
    """
    parent = load_flow_yaml(
        dedent(
            """\
            name: parent
            version: 1.0.0
            inputs: {items: "list[number]"}
            steps:
              each:
                fan_out: {over: inputs.items}
                steps:
                  call: {flow: child, params: {items: inputs.items}}
            """
        )
    )
    child = load_flow_yaml(
        dedent(
            """\
            name: child
            version: 1.0.0
            inputs: {items: "list[number]"}
            steps:
              each:
                fan_out: {over: inputs.items}
                steps:
                  work: {handler: m:work, params: {x: neorc.item}}
            """
        )
    )
    items: list[JsonValue] = list(range(40))
    parent_state = RunState({"items": items}, {})
    assert len(plan(parent, parent_state)) == 40

    call = at("call", ("each", 7))
    limit = sub_run_limit(parent, parent_state.inputs, call, TOP_LEVEL_LIMIT)
    (action,) = plan(child, RunState({"items": items}, {}), limit=limit)

    assert limit == BranchLimit(25, frozenset({"items"}), every_fan_out=True)
    assert isinstance(action, FailRun)
    assert "past the 25 it may plan" in action.reason


def test_a_sub_flow_runs_reason_names_its_parent_and_share() -> None:
    """Even for a sub-flow that declares no list input."""
    inside = at("inside", ("over", 3))
    limit = sub_run_limit(
        SPREAD, SPREAD_INPUTS, inside, TOP_LEVEL_LIMIT, parent_run="r-1"
    )
    child = flow(
        """\
        each:
          fan_out: {range: 200}
          steps:
            one: {handler: m:one}
        """
    )

    (action,) = plan(child, state({}), limit=limit)

    assert isinstance(action, FailRun)
    assert action.reason == (
        "each: 200 fan-out branches, past the 128 it may plan: its share of the "
        f"{MAX_BRANCHES} its parent run r-1 may plan, as over[3].inside inside 8 "
        "fan-out branches"
    )


def test_file_order_does_not_decide_what_waits() -> None:
    backwards = flow(
        """\
        last: {handler: m:f, params: {x: tasks.first}}
        first: {handler: m:f}
        """
    )

    assert published(plan(backwards, state({}))) == ["first"]
    assert published(plan(backwards, state({at("first"): ok(1)}))) == ["last"]


def test_a_step_waits_for_a_whole_container_it_refers_into() -> None:
    steps = {
        at("words"): ok(["red"]),
        at("pad", ("decorate", 1), ("padding", 1)): ok("red*"),
        at("long_enough", ("decorate", 1), ("padding", 1)): RUNNING,
    }

    assert plan(DECORATE, state(steps)) == []


def test_metadata_filled_in_later_does_not_hold_a_task_back() -> None:
    meta = flow(
        """\
        t:
          handler: m:f
          params: {id: neorc.task_id, run: neorc.flow_run_id, tries: neorc.attempts}
        """
    )

    assert published(plan(meta, state({}))) == ["t"]


def test_a_branch_missing_from_an_earlier_iteration_fails_the_run() -> None:
    growing = flow(
        """\
        rounds:
          loop: {max_cycles: 3, exit_condition: done}
          steps:
            make: {handler: m:f}
            picking:
              fan_out: {over: tasks.make}
              steps:
                pick: {handler: m:f}
                use: {handler: m:f, params: {picks: tasks.pick}}
            done: {handler: m:f, params: {x: tasks.use}}
        """
    )
    steps = {
        at("make", ("rounds", 1)): ok(1),
        at("pick", ("rounds", 1), ("picking", 1)): ok(1),
        at("use", ("rounds", 1), ("picking", 1)): ok(1),
        at("done", ("rounds", 1)): ok(False),
        at("make", ("rounds", 2)): ok(2),
        at("pick", ("rounds", 2), ("picking", 1)): ok(2),
        at("pick", ("rounds", 2), ("picking", 2)): ok(2),
    }

    actions = plan(growing, state(steps))

    assert len(actions) == 1 and isinstance(actions[0], FailRun)
    assert "rounds[1].picking[2].pick does not exist" in actions[0].reason


# Sub-flows, the run's output and failures.

ROUNDS_INPUTS: dict[str, JsonValue] = {
    "sentence": "potato tomate berry watermelon",
    "preferred_letter": "t",
    "requested_at": {"$datetime": "2026-09-13T10:00:00+00:00"},
}


def rounds(steps: Mapping[Address, StepResult]) -> RunState:
    return RunState(ROUNDS_INPUTS, dict(steps))


def test_word_picker_rounds_runs_to_the_end_with_its_sub_flow() -> None:
    handlers = load_handlers(EXAMPLES / "wordplay" / "tasks.py")

    final, ending = run_to_the_end(ROUNDS, handlers, ROUNDS_INPUTS)

    assert ending == SucceedRun(None)
    assert final.last((), "runs") == 2
    assert final.get(at("final_words")) == ok(["potato", "tomate"])
    report = final.get(at("report"))
    assert report is not None and isinstance(report.value, dict)
    assert report.value["words"] == ["potato**", "tomate**"]
    assert report.value["requested_at"] == ROUNDS_INPUTS["requested_at"]


def test_a_sub_flow_step_starts_a_child_run() -> None:
    (action,) = plan(ROUNDS, rounds({}))

    assert action == StartSubRun(
        at("picker", ("runs", 1)),
        flow="word_picker",
        params={
            "sentence": Reference.parse("inputs.sentence"),
            "preferred_letter": Reference.parse("inputs.preferred_letter"),
        },
        fixed_params={},
    )


def test_a_sub_flow_completes_when_its_run_succeeds() -> None:
    picker_run = at("picker", ("runs", 1))

    assert plan(ROUNDS, rounds({picker_run: RUNNING})) == []
    assert published(plan(ROUNDS, rounds({picker_run: ok(["potato"])}))) == [
        "runs[1].ran_enough"
    ]


def test_a_run_with_no_output_succeeds_once_every_step_finished() -> None:
    steps = {
        at("picker", ("runs", 1)): ok(["red"]),
        at("ran_enough", ("runs", 1)): ok(True),
        at("final_words"): ok(["red"]),
        at("pad", ("decorate", 1), ("padding", 1)): ok("red*"),
        at("long_enough", ("decorate", 1), ("padding", 1)): ok(True),
    }

    assert published(plan(ROUNDS, rounds(steps))) == ["report"]

    steps[at("report")] = ok({})

    assert plan(ROUNDS, rounds(steps)) == [SucceedRun(None)]


def test_a_run_does_not_succeed_while_a_step_is_left() -> None:
    running = flow(
        """        a: {handler: m:f}
        b: {handler: m:f}
        """
    )

    assert plan(running, state({at("a"): ok(1), at("b"): RUNNING})) == []
    assert plan(running, state({at("a"): ok(1), at("b"): ok(2)})) == [SucceedRun(None)]


def test_a_failed_task_fails_the_run() -> None:
    steps = {
        at("compose_payload"): ok("p"),
        at("pick_word", ("rounds", 1), ("picking", 1)): ok("x"),
        at("pick_word", ("rounds", 1), ("picking", 2)): FAILED,
    }

    assert plan(PICKER, picker(steps)) == [
        FailRun("rounds[1].picking[2].pick_word failed")
    ]


def test_a_failed_sub_flow_run_fails_the_run() -> None:
    steps = {at("picker", ("runs", 1)): FAILED}

    assert plan(ROUNDS, rounds(steps)) == [FailRun("runs[1].picker failed")]


def test_a_failure_is_reported_the_same_whichever_order_the_state_lists_it() -> None:
    first = {
        at("a"): FAILED,
        at("b"): FAILED,
    }
    second = {at("b"): FAILED, at("a"): FAILED}
    two = flow(
        """        a: {handler: m:f}
        b: {handler: m:f}
        """
    )

    assert plan(two, state(first)) == plan(two, state(second)) == [FailRun("a failed")]
