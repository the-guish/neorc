# Copyright 2026 The neorc Authors
# SPDX-License-Identifier: Apache-2.0

"""The whole system in one process: runs from start to end, and how they stop."""

import asyncio
import uuid
from pathlib import Path
from textwrap import dedent

import pytest

from neorc_core import (
    FlowDefinitionError,
    HandlerError,
    InvalidValueError,
    Queue,
    QueueKind,
    RunStatus,
    TaskStatus,
)
from neorc_core._runs import RunId, sub_run_id_for
from neorc_core._values import MAX_PAYLOAD_BYTES, JsonValue
from neorc_core.flows import Address
from neorc_core.local import DirectQueueClient, LocalCluster, run_local

TIMEOUT = 10


def project(tmp_path: Path, handlers: str, **flows: str) -> tuple[Path, str]:
    """Flow files and a handlers module under a name no other test uses."""
    module = f"handlers_{uuid.uuid4().hex}"
    (tmp_path / f"{module}.py").write_text(dedent(handlers))
    flows_dir = tmp_path / "flows"
    flows_dir.mkdir()
    for name, text in flows.items():
        (flows_dir / f"{name}.yaml").write_text(dedent(text).replace("MODULE", module))
    return flows_dir, module


async def until(condition: object, timeout: float = TIMEOUT) -> None:
    async with asyncio.timeout(timeout):
        while not await condition():  # type: ignore[operator]
            await asyncio.sleep(0.01)


CHAIN = """\
    name: chain
    version: VERSION
    inputs:
      word: string
    output: tasks.shout
    steps:
      slow:
        handler: MODULE:slow
        params: {word: inputs.word}
      shout:
        handler: MODULE:shout
        params: {word: tasks.slow}
    """

HANDLERS = """\
    import time

    def slow(word):
        time.sleep(0.3)
        return word

    def shout(word):
        return word.upper() + "!"
    """


async def test_a_run_goes_from_start_to_its_output(tmp_path: Path) -> None:
    flows_dir, _ = project(tmp_path, HANDLERS, chain=CHAIN.replace("VERSION", "1.0.0"))

    run = await run_local(flows_dir, "chain", {"word": "red"}, timeout=TIMEOUT)

    assert run.status is RunStatus.SUCCEEDED
    assert run.output == "RED!"


ORDERS = """\
    name: orders
    version: 1.0.0
    inputs:
      orders: "list[dict]"
      rates: list[number]
      notes: list[string]
    output: tasks.total
    steps:
      pricing:
        fan_out: {over: inputs.orders}
        steps:
          price:
            handler: MODULE:price
            params: {order: neorc.item, rates: inputs.rates}
      total:
        handler: MODULE:total
        params: {prices: tasks.price, notes: inputs.notes}
    """

ORDER_HANDLERS = """\
    def price(order, rates):
        return sum(line["qty"] for line in order["lines"]) * rates[0]

    def total(prices, notes):
        return {"prices": prices, "total": sum(prices), "notes": notes}
    """


async def test_a_run_fans_out_over_a_list_input(tmp_path: Path) -> None:
    flows_dir, _ = project(tmp_path, ORDER_HANDLERS, orders=ORDERS)
    orders: JsonValue = [
        {"id": 1, "lines": [{"sku": "a", "qty": 2}, {"sku": "b", "qty": 1}]},
        {"id": 2, "lines": [{"sku": "c", "qty": 4}]},
    ]

    run = await run_local(
        flows_dir,
        "orders",
        {"orders": orders, "rates": [2.5], "notes": ["rush", "gift"]},
        timeout=TIMEOUT,
    )

    assert run.status is RunStatus.SUCCEEDED
    assert run.output == {
        "prices": [7.5, 10.0],
        "total": 17.5,
        "notes": ["rush", "gift"],
    }


GRID = {
    "grid": """\
        name: grid
        version: 1.0.0
        inputs:
          a: list[number]
          b: list[number]
          c: list[string]
        output: tasks.shout
        steps:
          rows:
            fan_out: {over: inputs.a}
            steps:
              cols:
                fan_out: {over: inputs.b}
                steps:
                  cells:
                    fan_out: {over: inputs.c}
                    steps:
                      shout: {handler: MODULE:shout, params: {word: neorc.item}}
        """,
    "caller": """\
        name: caller
        version: 1.0.0
        inputs:
          a: list[number]
          b: list[number]
          c: list[string]
        output: flows.call
        steps:
          call: {flow: grid, params: {a: inputs.a, b: inputs.b, c: inputs.c}}
        """,
    "maker": """\
        name: maker
        version: 1.0.0
        output: flows.call
        steps:
          a: {handler: MODULE:rows}
          b: {handler: MODULE:cols}
          c: {handler: MODULE:cells}
          call: {flow: grid, params: {a: tasks.a, b: tasks.b, c: tasks.c}}
        """,
    "spreader": """\
        name: spreader
        version: 1.0.0
        inputs: {orders: "list[number]"}
        output: flows.call
        steps:
          a: {handler: MODULE:rows}
          b: {handler: MODULE:cols}
          c: {handler: MODULE:cells}
          each:
            fan_out: {over: inputs.orders}
            steps:
              call: {flow: grid, params: {a: tasks.a, b: tasks.b, c: tasks.c}}
        """,
}

SHOUT = """\
    def shout(word):
        return word.upper()

    def rows():
        return list(range(33))

    def cols():
        return list(range(32))

    def cells():
        return []
    """

# 33 rows and 32 columns in each: 33 * 32 = 1056 branches, past 1024, though
# each list is well within the cap on a list input. No cell has an item, so the
# grid publishes no task when it is allowed to run.
PAST_THE_CAP: dict[str, JsonValue] = {
    "a": list(range(33)),
    "b": list(range(32)),
    "c": [],
}


async def test_nested_fan_outs_over_list_inputs_within_the_cap(
    tmp_path: Path,
) -> None:
    flows_dir, _ = project(tmp_path, SHOUT, **GRID)

    run = await run_local(
        flows_dir, "grid", {"a": [1, 2], "b": [1], "c": ["x"]}, timeout=TIMEOUT
    )

    assert run.status is RunStatus.SUCCEEDED
    assert run.output == [[["X"]], [["X"]]]


async def test_nested_fan_outs_past_the_cap_refuse_a_run_a_caller_starts(
    tmp_path: Path,
) -> None:
    """The widths come from the inputs: the run is refused, not started to fail."""
    flows_dir, _ = project(tmp_path, SHOUT, **GRID)

    async with LocalCluster(code_location=tmp_path) as cluster:
        await cluster.upload(flows_dir)
        await cluster.start()
        with pytest.raises(
            InvalidValueError,
            match="rows > cols: 33 x 32 = 1056 nested fan-out branches, "
            "past the 1024 it may plan over its list inputs",
        ):
            await cluster.run("grid", PAST_THE_CAP, timeout=TIMEOUT)
        assert await cluster.manager.list_runs() == []


async def test_a_callers_lists_handed_to_a_sub_flow_are_held_to_the_cap(
    tmp_path: Path,
) -> None:
    """The parent hands its caller's lists on unchanged: they cannot multiply."""
    flows_dir, _ = project(tmp_path, SHOUT, **GRID)

    async with LocalCluster(code_location=tmp_path) as cluster:
        await cluster.upload(flows_dir)
        await cluster.start()
        run = await cluster.run("caller", PAST_THE_CAP, timeout=TIMEOUT)
        (sub_run,) = await cluster.manager.sub_runs(run.id)

    assert run.status is RunStatus.FAILED
    assert sub_run.status is RunStatus.FAILED
    assert sub_run.reason is not None
    assert (
        "past the 1024 it may plan: its share of the 1024 its parent run "
        f"{run.id} may plan, as call"
    ) in sub_run.reason


async def test_a_sub_flow_run_is_not_held_to_the_cap_over_its_parents_tasks(
    tmp_path: Path,
) -> None:
    """Lists its parent's tasks make are not a caller's, like a task's output."""
    flows_dir, _ = project(tmp_path, SHOUT, **GRID)

    run = await run_local(flows_dir, "maker", {}, timeout=TIMEOUT)

    assert run.status is RunStatus.SUCCEEDED
    assert run.output == [[[]] * 32] * 33


async def test_a_sub_flow_in_a_callers_list_fan_out_is_not_held_over_task_lists(
    tmp_path: Path,
) -> None:
    """In a branch of 40 orders each grid may plan 1024 // 40 = 25 branches.

    Its 33 x 32 come from its parent's tasks, so they count as one branch, as
    they would inline: every grid run succeeds.
    """
    flows_dir, _ = project(tmp_path, SHOUT, **GRID)

    run = await run_local(
        flows_dir, "spreader", {"orders": list(range(40))}, timeout=TIMEOUT
    )

    assert run.status is RunStatus.SUCCEEDED, run.reason
    assert run.output == [[[[]] * 32] * 33] * 40


async def started_chain(cluster: LocalCluster, flows_dir: Path) -> RunId:
    await cluster.upload(flows_dir)
    await cluster.start()
    run = await cluster.client.start_run("chain", {"word": "red"})

    async def slow_is_running() -> bool:
        tasks = await cluster.manager.run_tasks(run.id)
        return any(
            task.address == Address("slow") and task.status is TaskStatus.RUNNING
            for task in tasks
        )

    await until(slow_is_running)
    return run.id


async def test_uploading_a_new_version_cancels_the_run_and_lets_the_task_finish(
    tmp_path: Path,
) -> None:
    flows_dir, _ = project(tmp_path, HANDLERS, chain=CHAIN.replace("VERSION", "1.0.0"))
    async with LocalCluster(code_location=tmp_path) as cluster:
        run_id = await started_chain(cluster, flows_dir)

        newer = (flows_dir / "chain.yaml").read_text().replace("1.0.0", "1.1.0")
        (flows_dir / "chain.yaml").write_text(newer)
        assert await cluster.upload(flows_dir) == [True]
        run = await cluster.wait(run_id, timeout=TIMEOUT)

        (slow,) = [
            task
            for task in await cluster.manager.run_tasks(run_id)
            if task.address == Address("slow")
        ]

        async def slow_finished() -> bool:
            task = await cluster.manager.get_task(slow.id)
            return task.status is TaskStatus.SUCCEEDED

        await until(slow_finished)
        await asyncio.sleep(0.1)  # a scheduler that would publish has had its turn
        state = await cluster.manager.run_state(run_id)

    assert run.status is RunStatus.CANCELLED
    assert "chain 1.1.0 was uploaded" in (run.reason or "")
    assert Address("shout") not in state.steps


async def test_cancelling_by_hand_stops_a_run(tmp_path: Path) -> None:
    flows_dir, _ = project(tmp_path, HANDLERS, chain=CHAIN.replace("VERSION", "1.0.0"))
    async with LocalCluster(code_location=tmp_path) as cluster:
        run_id = await started_chain(cluster, flows_dir)

        await cluster.client.cancel_run(run_id)
        run = await cluster.wait(run_id, timeout=TIMEOUT)
        await asyncio.sleep(0.5)
        state = await cluster.manager.run_state(run_id)

    assert run.status is RunStatus.CANCELLED
    assert Address("shout") not in state.steps


async def test_a_failure_in_a_sub_flow_fails_the_whole_tree(tmp_path: Path) -> None:
    flows_dir, _ = project(
        tmp_path,
        """\
        def boom(word):
            raise RuntimeError("the widget jammed: " + word)
        """,
        parent="""\
        name: parent
        version: 1.0.0
        steps:
          call:
            flow: child
            fixed_params: {word: red}
        """,
        child="""\
        name: child
        version: 1.0.0
        inputs:
          word: string
        steps:
          boom:
            handler: MODULE:boom
            params: {word: inputs.word}
            retries: 0
        """,
    )

    async with LocalCluster(code_location=tmp_path) as cluster:
        await cluster.upload(flows_dir)
        await cluster.start()
        run = await cluster.run("parent", {}, timeout=TIMEOUT)
        child = await cluster.client.get_run(sub_run_id_for(run.id, Address("call")))

    assert child.status is RunStatus.FAILED
    assert child.reason == "boom failed"
    assert run.status is RunStatus.FAILED
    assert run.reason == "boom failed"


async def test_a_loop_past_max_cycles_fails_the_run(tmp_path: Path) -> None:
    flows_dir, _ = project(
        tmp_path,
        """\
        def never():
            return False
        """,
        looping="""\
        name: looping
        version: 1.0.0
        steps:
          repeat:
            loop: {max_cycles: 3, exit_condition: check}
            steps:
              check: {handler: MODULE:never}
        """,
    )

    run = await run_local(flows_dir, "looping", {}, timeout=TIMEOUT)

    assert run.status is RunStatus.FAILED
    assert run.reason == "repeat: still not done after max_cycles, 3 iterations"


async def test_a_request_the_manager_rejects_fails_the_run(tmp_path: Path) -> None:
    flows_dir, _ = project(tmp_path, HANDLERS, chain=CHAIN.replace("VERSION", "1.0.0"))

    run = await run_local(
        flows_dir, "chain", {"word": "x" * MAX_PAYLOAD_BYTES}, timeout=TIMEOUT
    )

    assert run.status is RunStatus.FAILED
    assert run.reason is not None and "PayloadTooLargeError" in run.reason


async def test_a_lost_workers_task_is_handed_on_when_its_lease_lapses(
    tmp_path: Path,
) -> None:
    flows_dir, _ = project(tmp_path, HANDLERS, chain=CHAIN.replace("VERSION", "1.0.0"))
    async with LocalCluster(code_location=tmp_path, poll_timeout=0.2) as cluster:
        await cluster.upload(flows_dir)
        await cluster.start(workers=False)
        run = await cluster.client.start_run("chain", {"word": "red"})

        lost = DirectQueueClient(cluster.manager)
        taken = None
        async with asyncio.timeout(TIMEOUT):
            while taken is None:
                taken = await lost.receive_task("default", timeout=1, lease_seconds=0.2)
        await lost.claim_task(taken.task.id)
        # ...and the worker holding it is never heard from again.

        await cluster.start_workers()
        finished = await cluster.wait(run.id, timeout=TIMEOUT)
        slow = await cluster.manager.get_task(taken.task.id)

    assert finished.status is RunStatus.SUCCEEDED
    assert finished.output == "RED!"
    assert slow.attempts == 2


async def test_handlers_that_do_not_fit_stop_the_cluster_from_starting(
    tmp_path: Path,
) -> None:
    flows_dir, _ = project(
        tmp_path,
        "def slow():\n    return 1\n\ndef shout(word):\n    return word\n",
        chain=CHAIN.replace("VERSION", "1.0.0"),
    )

    async with LocalCluster(code_location=tmp_path) as cluster:
        await cluster.upload(flows_dir)
        with pytest.raises(HandlerError, match="takes no parameter 'word'"):
            await cluster.start()


async def test_a_crashed_scheduler_is_raised_rather_than_waited_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    flows_dir, _ = project(tmp_path, HANDLERS, chain=CHAIN.replace("VERSION", "1.0.0"))

    async def broken(run_id: RunId) -> object:
        raise RuntimeError("the planner's input went missing")

    async with LocalCluster(code_location=tmp_path, poll_timeout=30) as cluster:
        monkeypatch.setattr(cluster.client, "run_state", broken)
        await cluster.upload(flows_dir)
        await cluster.start()
        first = await cluster.client.start_run("chain", {"word": "red"})
        second = await cluster.client.start_run("chain", {"word": "blue"})

        waits = await asyncio.gather(
            cluster.wait(first.id, timeout=TIMEOUT),
            cluster.wait(second.id, timeout=TIMEOUT),
            return_exceptions=True,
        )
        with pytest.raises(RuntimeError, match="went missing"):
            await cluster.wait(first.id, timeout=TIMEOUT)

    assert all(isinstance(result, RuntimeError) for result in waits)


async def test_a_run_that_times_out_is_cancelled_and_its_handler_not_waited_for(
    tmp_path: Path,
) -> None:
    flows_dir, _ = project(
        tmp_path,
        """\
        import asyncio

        async def slow(word):
            await asyncio.sleep(30)

        def shout(word):
            return word
        """,
        chain=CHAIN.replace("VERSION", "1.0.0"),
    )
    cluster = LocalCluster(code_location=tmp_path)
    started: list[RunId] = []
    start_run = cluster.client.start_run

    async def recording(flow: str, inputs: dict[str, str]) -> object:
        run = await start_run(flow, inputs)
        started.append(run.id)
        return run

    cluster.client.start_run = recording  # type: ignore[method-assign,assignment]
    loop = asyncio.get_running_loop()
    begun = loop.time()

    with pytest.raises(TimeoutError):
        async with cluster:
            await cluster.upload(flows_dir)
            await cluster.start()
            await cluster.run("chain", {"word": "red"}, timeout=0.3)

    assert loop.time() - begun < 5
    (run_id,) = started
    assert (await cluster.client.get_run(run_id)).status is RunStatus.CANCELLED


# Queues.

TWO_QUEUES = """\
    name: two
    version: 1.0.0
    steps:
      here:
        handler: MODULE:nothing
      there:
        queue: elsewhere
        handler: MODULE:nothing
    """


async def test_uploading_declares_the_queues_the_files_name(tmp_path: Path) -> None:
    """Nobody operates a local cluster, so its upload stands in for one."""
    flows_dir, _ = project(tmp_path, "def nothing(): pass", two=TWO_QUEUES)

    async with LocalCluster(code_location=tmp_path) as cluster:
        await cluster.manager.declare_queue("elsewhere", QueueKind.EXTERNAL)
        before = await cluster.manager.queues()
        await cluster.upload(flows_dir)
        after = await cluster.manager.queues()

    assert before == [Queue("elsewhere", QueueKind.EXTERNAL)]
    assert after == [
        Queue("default", QueueKind.WORKER),
        Queue("elsewhere", QueueKind.EXTERNAL),  # declared already: left as it is
    ]


async def test_uploading_declares_the_queues_of_queues_toml_with_their_kinds(
    tmp_path: Path,
) -> None:
    flows_dir, _ = project(tmp_path, "def nothing(): pass", two=TWO_QUEUES)
    (flows_dir / "queues.toml").write_text('[queues.elsewhere]\nkind = "external"\n')

    async with LocalCluster(code_location=tmp_path) as cluster:
        await cluster.upload(flows_dir)
        declared = await cluster.manager.queues()

    assert declared == [
        Queue("default", QueueKind.WORKER),  # in no queues.toml: a worker queue
        Queue("elsewhere", QueueKind.EXTERNAL),
    ]


async def test_flows_sent_to_the_manager_need_their_queues_declared(
    tmp_path: Path,
) -> None:
    """Only ``upload`` declares: the manager itself is as strict as a deployed one."""
    async with LocalCluster(code_location=tmp_path) as cluster:
        with pytest.raises(FlowDefinitionError, match="'default', which is not"):
            await cluster.client.upload_flows(
                [
                    {
                        "name": "f",
                        "version": "1.0.0",
                        "steps": {"work": {"handler": "m:work"}},
                    }
                ]
            )
