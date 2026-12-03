# Copyright 2026 The neorc Authors
# SPDX-License-Identifier: Apache-2.0

"""``before.``: docs/specs/flows.md, "The iterations before".

Reading and validating the reference, what it resolves to, what the planner
does with it, and runs of it on ``LocalCluster``.
"""

import uuid
from collections.abc import Mapping
from pathlib import Path
from textwrap import dedent

import pytest

from neorc_core import FlowDefinitionError, RunStatus
from neorc_core._planner import Action, PublishTask, StartSubRun, plan
from neorc_core._values import JsonValue
from neorc_core._wire import params_from, params_to
from neorc_core.flows import (
    Address,
    FlowDefinition,
    Level,
    Namespace,
    Outcome,
    Reference,
    RunState,
    StepResult,
    SubFlowStep,
    TaskStep,
    load_flow_yaml,
    resolve,
    shape,
)
from neorc_core.local import run_local

TIMEOUT = 10


def flow(steps: str, *, header: str = "") -> FlowDefinition:
    return load_flow_yaml(text(steps, header=header))


def text(steps: str, *, header: str = "") -> str:
    """A flow file with the given steps, indented under ``steps:``."""
    return (
        "name: f\nversion: 1.0.0\n"
        + dedent(header)
        + "steps:\n"
        + "".join(f"  {line}\n" for line in dedent(steps).splitlines())
    )


def problems(steps: str, *, header: str = "") -> str:
    """The problems reported for a flow, joined, or fail if it is valid."""
    with pytest.raises(FlowDefinitionError) as caught:
        flow(steps, header=header)
    return "\n".join(caught.value.problems)


def ok(value: JsonValue = None) -> StepResult:
    return StepResult(Outcome.SUCCEEDED, value)


def at(step: str, *scope: tuple[str, int]) -> Address:
    return Address(step, tuple(scope))


def state(steps: Mapping[Address, StepResult]) -> RunState:
    return RunState({}, dict(steps))


def param(definition: FlowDefinition, consumer: str, name: str) -> Reference:
    step = definition.step(consumer)
    assert isinstance(step, TaskStep | SubFlowStep)
    return step.params[name]


def read(
    definition: FlowDefinition, run: RunState, consumer: Address, name: str
) -> JsonValue:
    """What the param ``name`` of the step instance at ``consumer`` resolves to."""
    resolved = resolve(
        definition, run, consumer, param(definition, consumer.step, name)
    )
    assert resolved is not None, f"{name} is not available to {consumer}"
    return resolved.value


def started(actions: list[Action]) -> list[str]:
    """The addresses of the tasks and sub-flow runs the actions start, as text."""
    assert all(isinstance(a, PublishTask | StartSubRun) for a in actions), actions
    return [str(a.address) for a in actions if isinstance(a, PublishTask | StartSubRun)]


# The loop of the spec: the work comes first, and reads the reviews before.

REVIEWED = flow(
    """\
    rounds:
      loop: {max_cycles: 5, exit_condition: passed}
      steps:
        work: {handler: m:f, params: {reviews: before.tasks.review}}
        review: {handler: m:f, params: {done: tasks.work}}
        passed: {handler: m:f, params: {reviews: tasks.review}}
    """
)


def reviewed(*rounds: bool) -> dict[Address, StepResult]:
    """Finished rounds of ``REVIEWED``, each with what its review found."""
    steps: dict[Address, StepResult] = {}
    for number, passed in enumerate(rounds, start=1):
        scope = (("rounds", number),)
        steps[Address("work", scope)] = ok(f"work {number}")
        steps[Address("review", scope)] = ok(f"review {number}")
        steps[Address("passed", scope)] = ok(passed)
    return steps


# The reference.


def test_a_reference_may_start_with_before() -> None:
    reference = Reference.parse("before.tasks.review")

    assert reference == Reference(Namespace.TASKS, "review", before=True)
    assert reference != Reference(Namespace.TASKS, "review")
    assert str(reference) == "before.tasks.review"


@pytest.mark.parametrize("namespace", ["tasks", "flows", "switches"])
def test_before_reads_a_task_a_sub_flow_or_a_switch(namespace: str) -> None:
    reference = Reference.parse(f"before.{namespace}.step")

    assert reference == Reference(Namespace(namespace), "step", before=True)


def test_a_step_may_still_be_called_before() -> None:
    assert Reference.parse("tasks.before") == Reference(Namespace.TASKS, "before")
    assert Reference.parse("before.tasks.before") == Reference(
        Namespace.TASKS, "before", before=True
    )


@pytest.mark.parametrize(
    ("written", "expected"),
    [
        (
            "before.inputs.word",
            "'before.inputs.word' has 'inputs' after before., not one of tasks, "
            "flows, switches",
        ),
        (
            "before.neorc.loop_count",
            "'before.neorc.loop_count' has 'neorc' after before., not one of "
            "tasks, flows, switches",
        ),
        ("before.review", "'before.review' is not a reference like 'tasks.name'"),
        ("before.tasks", "'before.tasks' is not a reference like 'tasks.name'"),
        ("before.", "'before.' is not a reference like 'tasks.name'"),
        (
            "before.before.tasks.review",
            "'before.before.tasks.review' is not a reference like 'tasks.name'",
        ),
    ],
)
def test_what_is_not_a_reference_to_the_iterations_before(
    written: str, expected: str
) -> None:
    with pytest.raises(ValueError, match="^" + expected.replace(".", r"\.") + "$"):
        Reference.parse(written)


def test_a_reference_travels_and_is_stored_as_its_text() -> None:
    params = {"reviews": Reference.parse("before.tasks.review")}

    assert params_to(params) == {"reviews": "before.tasks.review"}
    assert params_from(params_to(params)) == params


# The flow file.


def test_a_step_reads_a_later_step_of_its_loop_and_waits_for_nothing() -> None:
    assert REVIEWED.waits_on("work") == frozenset()
    assert REVIEWED.waits_on("review") == {"work"}


def test_without_before_the_two_steps_wait_on_each_other() -> None:
    reported = problems(
        """\
        rounds:
          loop: {max_cycles: 5, exit_condition: passed}
          steps:
            work: {handler: m:f, params: {reviews: tasks.review}}
            review: {handler: m:f, params: {done: tasks.work}}
            passed: {handler: m:f, params: {reviews: tasks.review}}
        """
    )

    assert reported == "steps wait on each other in 'rounds': review -> work -> review"


def test_a_step_may_read_itself() -> None:
    definition = flow(
        """\
        rounds:
          loop: {max_cycles: 3, exit_condition: done}
          steps:
            step: {handler: m:f, params: {mine: before.tasks.step}}
            done: {handler: m:f, params: {steps: tasks.step}}
        """
    )

    assert definition.waits_on("step") == frozenset()
    assert shape(definition, "step", param(definition, "step", "mine")) == (
        Level.ITERATIONS_BEFORE,
    )


def test_a_sub_flow_may_read_the_iterations_before() -> None:
    definition = flow(
        """\
        rounds:
          loop: {max_cycles: 3, exit_condition: done}
          steps:
            round: {flow: one_round, params: {earlier: before.flows.round}}
            done: {handler: m:f, params: {rounds: flows.round}}
        """
    )

    assert param(definition, "round", "earlier") == Reference(
        Namespace.FLOWS, "round", before=True
    )


def test_a_step_of_a_case_may_read_what_its_switch_chose_before() -> None:
    definition = flow(SWITCHED_STEPS)

    assert definition.waits_on("brief") == frozenset()


LOOP = """\
rounds:
  loop: {max_cycles: 3, exit_condition: done}
  steps:
    a: {handler: m:f}
    done: {handler: m:f, params: {x: tasks.a}}
"""

ONLY_PARAMS = (
    "reads the iterations before, which only the params of a task or a sub-flow do"
)


@pytest.mark.parametrize(
    ("steps", "header", "expected"),
    [
        # The two steps share a loop.
        (
            """\
            a: {handler: m:f}
            b: {handler: m:f, params: {x: before.tasks.a}}
            """,
            "",
            "b.params.x: before.tasks.a reads the iterations before, and b and a "
            "are in no loop together",
        ),
        (
            LOOP + "b: {handler: m:f, params: {x: before.tasks.a}}\n",
            "",
            "b.params.x: before.tasks.a reads the iterations before, and b and a "
            "are in no loop together",
        ),
        (
            LOOP
            + dedent(
                """\
                again:
                  loop: {max_cycles: 3, exit_condition: over}
                  steps:
                    over: {handler: m:f, params: {x: before.tasks.a}}
                """
            ),
            "",
            "over.params.x: before.tasks.a reads the iterations before, and over "
            "and a are in no loop together",
        ),
        (
            """\
            fan:
              fan_out: {range: 2}
              steps:
                a: {handler: m:f}
                b: {handler: m:f, params: {x: before.tasks.a}}
            """,
            "",
            "b.params.x: before.tasks.a reads the iterations before, and b and a "
            "are in no loop together",
        ),
        # Only a param reads the iterations before.
        (
            LOOP,
            "output: before.tasks.a\n",
            f"output: before.tasks.a {ONLY_PARAMS}",
        ),
        (
            """\
            rounds:
              loop: {max_cycles: 3, exit_condition: done}
              steps:
                a: {handler: m:f}
                fan:
                  fan_out: {over: before.tasks.a}
                  steps: {b: {handler: m:f}}
                done: {handler: m:f, params: {x: tasks.a}}
            """,
            "",
            f"fan.fan_out.over: before.tasks.a {ONLY_PARAMS}",
        ),
        (
            """\
            rounds:
              loop: {max_cycles: 3, exit_condition: done}
              steps:
                a: {handler: m:f}
                route:
                  switch:
                    on: before.tasks.a
                    cases: {x: {steps: {}, output: null}}
                done: {handler: m:f, params: {x: tasks.a}}
            """,
            "",
            f"route.switch.on: before.tasks.a {ONLY_PARAMS}",
        ),
        (
            """\
            rounds:
              loop: {max_cycles: 3, exit_condition: done}
              steps:
                a: {handler: m:f}
                route:
                  switch:
                    on: tasks.a
                    cases:
                      x:
                        steps: {b: {handler: m:f}}
                        output: before.tasks.b
                done: {handler: m:f, params: {x: tasks.a}}
            """,
            "",
            f"route.switch.cases.x.output: before.tasks.b {ONLY_PARAMS}",
        ),
        # What any reference is held to.
        (
            LOOP.replace(
                "{handler: m:f}", "{handler: m:f, params: {x: before.tasks.no}}"
            ),
            "",
            "a.params.x: there is no step 'no'",
        ),
        (
            LOOP.replace(
                "{handler: m:f}", "{handler: m:f, params: {x: before.flows.done}}"
            ),
            "",
            "a.params.x: 'done' is not a sub-flow; flows. refers to them",
        ),
        (
            LOOP.replace(
                "{handler: m:f}", "{handler: m:f, params: {x: before.inputs.word}}"
            ),
            "inputs: {word: string}\n",
            "steps.rounds.steps.a.params.x: 'before.inputs.word' has 'inputs' after "
            "before., not one of tasks, flows, switches",
        ),
        (
            """\
            rounds:
              loop: {max_cycles: 3, exit_condition: done}
              steps:
                a: {handler: m:f, params: {x: before.tasks.b}}
                route:
                  switch:
                    on: tasks.a
                    cases:
                      x:
                        steps: {b: {handler: m:f}}
                        output: tasks.b
                done: {handler: m:f, params: {x: tasks.a}}
            """,
            "",
            "a.params.x: before.tasks.b is inside case 'x' of route; outside route, "
            "read switches.route",
        ),
    ],
)
def test_what_a_reference_to_the_iterations_before_may_not_be(
    steps: str, header: str, expected: str
) -> None:
    assert problems(steps, header=header) == expected


# What it resolves to.


def test_the_shape_is_the_iterations_before() -> None:
    reference = param(REVIEWED, "work", "reviews")

    assert shape(REVIEWED, "work", reference) == (Level.ITERATIONS_BEFORE,)


def test_the_first_iteration_reads_an_empty_list() -> None:
    assert read(REVIEWED, state({}), at("work", ("rounds", 1)), "reviews") == []


def test_a_later_iteration_reads_every_one_before_it_in_order() -> None:
    run = state(reviewed(False, False))

    assert read(REVIEWED, run, at("work", ("rounds", 3)), "reviews") == [
        "review 1",
        "review 2",
    ]


def test_the_step_read_has_not_started_in_the_readers_iteration() -> None:
    """``tasks.review`` would wait for it there; ``before.tasks.review`` does not."""
    run = state(reviewed(False))
    consumer = at("work", ("rounds", 2))

    assert resolve(REVIEWED, run, consumer, Reference.parse("tasks.review")) is None
    assert read(REVIEWED, run, consumer, "reviews") == ["review 1"]


def test_iterations_after_the_readers_own_are_left_out() -> None:
    run = state(reviewed(False, False, True))

    assert read(REVIEWED, run, at("work", ("rounds", 2)), "reviews") == ["review 1"]


NESTED = flow(
    """\
    outer:
      loop: {max_cycles: 3, exit_condition: outer_done}
      steps:
        plan: {handler: m:f, params: {checks: before.tasks.check}}
        inner:
          loop: {max_cycles: 3, exit_condition: inner_done}
          steps:
            work:
              handler: m:f
              params: {checks: before.tasks.check, plans: before.tasks.plan}
            check: {handler: m:f, params: {done: tasks.work}}
            inner_done: {handler: m:f, params: {checks: tasks.check}}
        outer_done: {handler: m:f, params: {checks: tasks.check}}
    """
)


def nested() -> RunState:
    """Outer iteration 1 with two inner ones, and iteration 2 in its second."""
    steps: dict[Address, StepResult] = {}
    for outer, inners in ((1, 2), (2, 1)):
        steps[at("plan", ("outer", outer))] = ok(f"plan {outer}")
        for inner in range(1, inners + 1):
            scope = (("outer", outer), ("inner", inner))
            steps[Address("work", scope)] = ok(None)
            steps[Address("check", scope)] = ok(f"check {outer}.{inner}")
            steps[Address("inner_done", scope)] = ok(outer == 1 and inner == inners)
    steps[at("outer_done", ("outer", 1))] = ok(False)
    return RunState({}, steps)


def test_the_innermost_loop_the_two_share_is_the_one_cut() -> None:
    """An outer loop around both is read as ever: its iterations so far."""
    reference = param(NESTED, "work", "checks")
    consumer = at("work", ("outer", 2), ("inner", 2))

    assert shape(NESTED, "work", reference) == (
        Level.ITERATIONS_SO_FAR,
        Level.ITERATIONS_BEFORE,
    )
    assert read(NESTED, nested(), consumer, "checks") == [
        ["check 1.1", "check 1.2"],
        ["check 2.1"],
    ]


def test_an_inner_loop_starts_each_outer_iteration_with_none_before() -> None:
    run = RunState({}, {a: r for a, r in nested().steps.items() if a.scope[0][1] == 1})
    consumer = at("work", ("outer", 2), ("inner", 1))

    assert read(NESTED, run, consumer, "checks") == [["check 1.1", "check 1.2"], []]


def test_a_step_of_an_inner_loop_reads_the_outer_iterations_before() -> None:
    consumer = at("work", ("outer", 2), ("inner", 2))

    assert shape(NESTED, "work", param(NESTED, "work", "plans")) == (
        Level.ITERATIONS_BEFORE,
    )
    assert read(NESTED, nested(), consumer, "plans") == ["plan 1"]


def test_a_loop_inside_the_one_cut_is_read_whole_in_each_iteration_before() -> None:
    assert shape(NESTED, "plan", param(NESTED, "plan", "checks")) == (
        Level.ITERATIONS_BEFORE,
        Level.ITERATIONS,
    )
    assert read(NESTED, nested(), at("plan", ("outer", 2)), "checks") == [
        ["check 1.1", "check 1.2"]
    ]
    assert read(NESTED, state({}), at("plan", ("outer", 1)), "checks") == []


FANNED = flow(
    """\
    rounds:
      loop: {max_cycles: 3, exit_condition: done}
      steps:
        fan:
          fan_out: {range: 2}
          steps:
            attempt: {handler: m:f, params: {mine: before.tasks.attempt}}
        collect: {handler: m:f, params: {attempts: before.tasks.attempt}}
        done: {handler: m:f, params: {attempts: tasks.attempt}}
    """
)


def fanned(rounds: int) -> RunState:
    steps: dict[Address, StepResult] = {}
    for number in range(1, rounds + 1):
        for index in (1, 2):
            scope = (("rounds", number), ("fan", index))
            steps[Address("attempt", scope)] = ok(f"attempt {number}.{index}")
        steps[at("collect", ("rounds", number))] = ok(None)
        steps[at("done", ("rounds", number))] = ok(False)
    return RunState({}, steps)


def test_in_a_branch_it_is_that_branch_over_the_iterations_before() -> None:
    consumer = at("attempt", ("rounds", 3), ("fan", 2))

    assert read(FANNED, fanned(2), consumer, "mine") == ["attempt 1.2", "attempt 2.2"]


def test_outside_the_fan_out_it_is_every_branch_of_each_iteration_before() -> None:
    assert shape(FANNED, "collect", param(FANNED, "collect", "attempts")) == (
        Level.ITERATIONS_BEFORE,
        Level.BRANCHES,
    )
    assert read(FANNED, fanned(2), at("collect", ("rounds", 3)), "attempts") == [
        ["attempt 1.1", "attempt 1.2"],
        ["attempt 2.1", "attempt 2.2"],
    ]


SWITCHED_STEPS = """\
rounds:
  loop: {max_cycles: 4, exit_condition: done}
  steps:
    choose: {handler: m:f, params: {count: neorc.loop_count}}
    route:
      switch:
        on: tasks.choose
        cases:
          fix:
            steps:
              brief: {handler: m:f, params: {routes: before.switches.route}}
              fixing:
                handler: m:f
                params: {brief: tasks.brief, fixes: before.tasks.fixing}
            output: tasks.fixing
          skip:
            steps: {}
            output: null
    done: {handler: m:f, params: {routes: switches.route}}
"""
SWITCHED = flow(SWITCHED_STEPS)


def switched() -> RunState:
    """Round 1 fixed, round 2 skipped, and round 3 chose to fix."""
    return state(
        {
            at("choose", ("rounds", 1)): ok("fix"),
            at("brief", ("rounds", 1)): ok("brief 1"),
            at("fixing", ("rounds", 1)): ok("fix 1"),
            at("done", ("rounds", 1)): ok(False),
            at("choose", ("rounds", 2)): ok("skip"),
            at("done", ("rounds", 2)): ok(False),
            at("choose", ("rounds", 3)): ok("fix"),
        }
    )


def test_a_switch_is_read_as_its_output_in_each_iteration_before() -> None:
    consumer = at("brief", ("rounds", 3))

    assert read(SWITCHED, switched(), consumer, "routes") == ["fix 1", None]


def test_a_case_that_did_not_run_in_an_iteration_before_gives_null() -> None:
    consumer = at("fixing", ("rounds", 3))

    assert read(SWITCHED, switched(), consumer, "fixes") == ["fix 1", None]


# What the planner does with it.


def test_the_reader_starts_with_its_iteration() -> None:
    assert started(plan(REVIEWED, state({}))) == ["rounds[1].work"]


def test_the_step_it_reads_still_waits_for_the_reader() -> None:
    run = state({at("work", ("rounds", 1)): ok("work 1")})

    assert started(plan(REVIEWED, run)) == ["rounds[1].review"]


def test_the_next_iteration_starts_with_the_reader_again() -> None:
    assert started(plan(REVIEWED, state(reviewed(False)))) == ["rounds[2].work"]
    assert started(plan(REVIEWED, state(reviewed(False, False)))) == ["rounds[3].work"]


def test_a_published_task_carries_the_reference_as_it_is() -> None:
    (action,) = plan(REVIEWED, state({}))

    assert isinstance(action, PublishTask)
    assert action.params == {"reviews": Reference(Namespace.TASKS, "review", True)}


def test_steps_that_read_only_the_iterations_before_start_together() -> None:
    """``collect`` waits for no branch of its own iteration."""
    assert started(plan(FANNED, state({}))) == [
        "rounds[1].fan[1].attempt",
        "rounds[1].fan[2].attempt",
        "rounds[1].collect",
    ]


def test_a_sub_flow_that_reads_itself_starts_with_its_iteration() -> None:
    definition = flow(
        """\
        rounds:
          loop: {max_cycles: 3, exit_condition: done}
          steps:
            round: {flow: one_round, params: {earlier: before.flows.round}}
            done: {handler: m:f, params: {rounds: flows.round}}
        """
    )
    first = {
        at("round", ("rounds", 1)): ok({"n": 1}),
        at("done", ("rounds", 1)): ok(False),
    }

    (action,) = plan(definition, state({}))
    assert isinstance(action, StartSubRun)
    assert str(action.address) == "rounds[1].round"
    assert read(definition, state({}), action.address, "earlier") == []
    assert started(plan(definition, state(first))) == ["rounds[2].round"]
    assert read(definition, state(first), at("round", ("rounds", 2)), "earlier") == [
        {"n": 1}
    ]


# The whole system in one process.

HANDLERS = """\
    def work(reviews):
        return "implement" if not reviews else f"fix {reviews[-1]}"

    def review(done):
        return f"finding {len(done)}"

    def passed(reviews):
        return len(reviews) == 3

    def report(done):
        return done

    def do(task, earlier):
        if not earlier:
            return f"implement {task}"
        return f"fix {earlier[-1]['finding']}"

    def find(done, earlier):
        number = len(earlier) + 1
        return {"done": done, "finding": f"finding {number}", "passed": number == 3}

    def round_passed(rounds):
        return rounds[-1]["passed"]

    def done_of(rounds):
        return [one["done"] for one in rounds]
    """


def project(tmp_path: Path, **flows: str) -> Path:
    """Flow files and their handlers module, under a name no other test uses."""
    module = f"handlers_{uuid.uuid4().hex}"
    (tmp_path / f"{module}.py").write_text(dedent(HANDLERS))
    flows_dir = tmp_path / "flows"
    flows_dir.mkdir()
    for name, flow_text in flows.items():
        (flows_dir / f"{name}.yaml").write_text(
            dedent(flow_text).replace("MODULE", module)
        )
    return flows_dir


async def test_a_run_whose_work_reads_the_reviews_before(tmp_path: Path) -> None:
    flows_dir = project(
        tmp_path,
        f="""\
        name: f
        version: 1.0.0
        output: tasks.report
        steps:
          rounds:
            loop: {max_cycles: 5, exit_condition: passed}
            steps:
              work:
                handler: MODULE:work
                params: {reviews: before.tasks.review}
              review:
                handler: MODULE:review
                params: {done: tasks.work}
              passed:
                handler: MODULE:passed
                params: {reviews: tasks.review}
          report:
            handler: MODULE:report
            params: {done: tasks.work}
        """,
    )

    run = await run_local(flows_dir, "f", {}, timeout=TIMEOUT)

    assert run.status is RunStatus.SUCCEEDED, run.reason
    assert run.output == ["implement", "fix finding 1", "fix finding 2"]


async def test_a_round_that_is_a_sub_flow_takes_the_rounds_before_as_a_list(
    tmp_path: Path,
) -> None:
    """The round's first step works, and reads what the round before found."""
    flows_dir = project(
        tmp_path,
        f="""\
        name: f
        version: 1.0.0
        inputs: {task: string}
        output: tasks.report
        steps:
          rounds:
            loop: {max_cycles: 5, exit_condition: passed}
            steps:
              round:
                flow: one_round
                params: {task: inputs.task, earlier: before.flows.round}
              passed:
                handler: MODULE:round_passed
                params: {rounds: flows.round}
          report:
            handler: MODULE:done_of
            params: {rounds: flows.round}
        """,
        one_round="""\
        name: one_round
        version: 1.0.0
        inputs: {task: string, earlier: "list[dict]"}
        output: tasks.review
        steps:
          work:
            handler: MODULE:do
            params: {task: inputs.task, earlier: inputs.earlier}
          review:
            handler: MODULE:find
            params: {done: tasks.work, earlier: inputs.earlier}
        """,
    )

    run = await run_local(flows_dir, "f", {"task": "the check"}, timeout=TIMEOUT)

    assert run.status is RunStatus.SUCCEEDED, run.reason
    assert run.output == ["implement the check", "fix finding 1", "fix finding 2"]
