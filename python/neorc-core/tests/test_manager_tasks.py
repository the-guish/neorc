# Copyright 2026 The neorc Authors
# SPDX-License-Identifier: Apache-2.0

"""The manager for flows: publishing tasks, delivering them, and events."""

import asyncio
import uuid

import pytest

from neorc_core import (
    EventKind,
    FlowNotFoundError,
    InvalidValueError,
    Manager,
    PayloadTooLargeError,
    QueueKind,
    ResolutionError,
    RunStarter,
    RunStateError,
    RunStatus,
    StarterKind,
    TaskNotFoundError,
    TaskStatus,
)
from neorc_core._manager import MAX_LIST_ITEMS
from neorc_core._runs import sub_run_id_for
from neorc_core._values import MAX_PAYLOAD_BYTES, JsonValue
from neorc_core.flows import Address
from neorc_core.local import MemoryStore, MemoryTaskNotifier

FLOW: JsonValue = {
    "name": "f",
    "version": "1.0.0",
    "inputs": {"word": "string"},
    "steps": {
        "first": {
            "handler": "tasks:first",
            "params": {"word": "inputs.word", "id": "neorc.task_id"},
            "fixed_params": {"pad": "*"},
        },
        "each": {
            "fan_out": {"over": "tasks.first"},
            "steps": {
                "second": {
                    "queue": "other",
                    "handler": "tasks:second",
                    "params": {
                        "item": "neorc.item",
                        "index": "neorc.index",
                        "run": "neorc.flow_run_id",
                        "tries": "neorc.attempts",
                    },
                },
            },
        },
        "call": {"flow": "g", "params": {"text": "inputs.word"}},
    },
}

CALLED: JsonValue = {
    "name": "g",
    "version": "1.0.0",
    "inputs": {"text": "string"},
    "output": "tasks.echo",
    "steps": {"echo": {"handler": "tasks:echo", "params": {"text": "inputs.text"}}},
}

FIRST = Address("first")


@pytest.fixture
def flows() -> Manager:
    return Manager(
        MemoryStore(
            queues=dict.fromkeys(
                (
                    "default",
                    "other",
                ),
                QueueKind.WORKER,
            )
        ),
        tasks=MemoryTaskNotifier(),
        events=MemoryTaskNotifier(),
    )


async def started(flows: Manager, word: str = "red") -> uuid.UUID:
    await flows.upload_flows([FLOW, CALLED])
    run = await flows.start_run("f", {"word": word})
    return run.id


async def finish(flows: Manager, queue: str, result: JsonValue) -> uuid.UUID:
    delivery = await flows.receive_task(queue, timeout=0)
    assert delivery is not None
    await flows.claim_task(delivery.task.id)
    await flows.report_finished(delivery.task.id, result=result)
    return delivery.task.id


async def test_a_published_task_takes_its_definition_from_the_flow(
    flows: Manager,
) -> None:
    run_id = await started(flows)

    task = await flows.publish_task(run_id, FIRST)

    assert task.handler == "tasks:first"
    assert task.queue == "default"
    assert {name: str(ref) for name, ref in task.params.items()} == {
        "word": "inputs.word",
        "id": "neorc.task_id",
    }
    assert task.fixed_params == {"pad": "*"}
    assert task.status is TaskStatus.PENDING


async def test_a_delivery_fills_in_references_and_metadata(
    flows: Manager,
) -> None:
    run_id = await started(flows)
    task = await flows.publish_task(run_id, FIRST)

    delivery = await flows.receive_task("default", timeout=0)

    assert delivery is not None
    assert delivery.task.id == task.id
    assert delivery.inputs == {
        "word": "red",
        "id": str(task.id),
        "pad": "*",
    }


async def test_a_delivery_in_a_fan_out_carries_its_branch(
    flows: Manager,
) -> None:
    run_id = await started(flows)
    await flows.publish_task(run_id, FIRST)
    await finish(flows, "default", ["red", "blue"])
    second = Address("second", (("each", 2),))

    await flows.publish_task(run_id, second)
    delivery = await flows.receive_task("other", timeout=0)

    assert delivery is not None
    # neorc.attempts is the worker's to fill in.
    assert delivery.inputs == {"item": "blue", "index": 2, "run": str(run_id)}


async def test_publishing_the_same_address_again_changes_nothing(
    flows: Manager,
) -> None:
    run_id = await started(flows)
    first = await flows.publish_task(run_id, FIRST)
    await flows.receive_task("default", timeout=0)

    again = await flows.publish_task(run_id, FIRST)

    assert again.id == first.id
    assert again.status is TaskStatus.RECEIVED


async def test_a_task_whose_inputs_are_not_there_yet_is_rejected(
    flows: Manager,
) -> None:
    run_id = await started(flows)

    with pytest.raises(RunStateError, match="not available"):
        await flows.publish_task(run_id, Address("second", (("each", 1),)))


@pytest.mark.parametrize(
    "address",
    [
        Address("nothing"),
        Address("call"),
        Address("each"),
        Address("second"),
        # Indexes count from 1: 0 would pick an item from the wrong end.
        Address("second", (("each", 0),)),
        Address("second", (("each", -1),)),
    ],
    ids=str,
)
async def test_an_address_that_is_not_a_task_of_the_flow_is_rejected(
    flows: Manager, address: Address
) -> None:
    run_id = await started(flows)

    with pytest.raises(InvalidValueError):
        await flows.publish_task(run_id, address)


async def test_no_task_is_published_into_an_inactive_run(
    flows: Manager,
) -> None:
    run_id = await started(flows)
    await flows.cancel_run(run_id)

    with pytest.raises(RunStateError):
        await flows.publish_task(run_id, FIRST)


async def test_a_payload_over_the_limit_is_rejected_at_publish(
    flows: Manager,
) -> None:
    run_id = await started(flows, word="x" * MAX_PAYLOAD_BYTES)

    with pytest.raises(PayloadTooLargeError):
        await flows.publish_task(run_id, FIRST)

    assert await flows.receive_task("default", timeout=0) is None


async def test_a_fan_out_over_something_not_a_list_cannot_publish(
    flows: Manager,
) -> None:
    run_id = await started(flows)
    await flows.publish_task(run_id, FIRST)
    await finish(flows, "default", "not a list")

    with pytest.raises(ResolutionError):
        await flows.publish_task(run_id, Address("second", (("each", 1),)))


async def test_a_waiting_worker_is_woken_by_a_publish(flows: Manager) -> None:
    run_id = await started(flows)

    async def publish_shortly() -> None:
        await asyncio.sleep(0.05)
        await flows.publish_task(run_id, FIRST)

    loop = asyncio.get_running_loop()
    begun = loop.time()
    async with asyncio.TaskGroup() as group:
        group.create_task(publish_shortly())
        delivery = await flows.receive_task("default", timeout=5)

    assert delivery is not None
    assert loop.time() - begun < 2


async def test_a_worker_on_another_queue_keeps_waiting(flows: Manager) -> None:
    run_id = await started(flows)
    await flows.publish_task(run_id, FIRST)

    assert await flows.receive_task("other", timeout=0.1) is None


async def test_a_task_on_another_queue_is_not_found_by_a_worker_bound_to_one(
    flows: Manager,
) -> None:
    run_id = await started(flows)
    task = await flows.publish_task(run_id, FIRST)
    await flows.receive_task("default", timeout=0)

    with pytest.raises(TaskNotFoundError, match=str(task.id)):
        await flows.claim_task(task.id, queue="other")
    with pytest.raises(TaskNotFoundError, match=str(task.id)):
        await flows.extend_lease(task.id, queue="other")
    with pytest.raises(TaskNotFoundError, match=str(task.id)):
        await flows.report_finished(task.id, result=["x"], queue="other")
    assert (await flows.get_task(task.id)).status is TaskStatus.RECEIVED

    await flows.claim_task(task.id, queue="default")
    await flows.extend_lease(task.id, queue="default")
    await flows.report_finished(task.id, result=["x"], queue="default")
    assert (await flows.get_task(task.id)).status is TaskStatus.SUCCEEDED


async def test_an_unknown_task_named_with_a_queue_is_not_found(
    flows: Manager,
) -> None:
    missing = uuid.uuid4()

    with pytest.raises(TaskNotFoundError, match=str(missing)):
        await flows.claim_task(missing, queue="default")


async def test_a_task_of_an_inactive_run_is_refused_its_claim(
    flows: Manager,
) -> None:
    run_id = await started(flows)
    await flows.publish_task(run_id, FIRST)
    delivery = await flows.receive_task("default", timeout=0)
    assert delivery is not None
    await flows.cancel_run(run_id)

    with pytest.raises(RunStateError):
        await flows.claim_task(delivery.task.id)


async def test_a_result_is_recorded_and_referenced_downstream(
    flows: Manager,
) -> None:
    run_id = await started(flows)
    await flows.publish_task(run_id, FIRST)

    task_id = await finish(flows, "default", ["red"])

    task = await flows.get_task(task_id)
    assert task.status is TaskStatus.SUCCEEDED
    assert task.result == ["red"]
    state = await flows.run_state(run_id)
    assert state.steps[FIRST].value == ["red"]


@pytest.mark.parametrize(
    "result",
    [
        {"$secret": 1},
        {"when": {"$datetime": "yesterday"}},
        "x" * MAX_PAYLOAD_BYTES,
    ],
    ids=["reserved-key", "bad-datetime", "too-large"],
)
async def test_an_invalid_result_fails_the_task(
    flows: Manager, result: JsonValue
) -> None:
    run_id = await started(flows)
    await flows.publish_task(run_id, FIRST)

    task_id = await finish(flows, "default", result)

    task = await flows.get_task(task_id)
    assert task.status is TaskStatus.FAILED
    assert task.error is not None and task.error.startswith("invalid result")
    assert task.result is None


USAGE: JsonValue = {
    "usage": {"input_tokens": 1200, "output_tokens": 300},
    "at": {"$datetime": "2026-09-13T10:00:00+00:00"},
}


async def reported(
    flows: Manager,
    *,
    result: JsonValue = None,
    error: str | None = None,
    metadata: JsonValue = None,
) -> uuid.UUID:
    """The first task of a run, received, claimed and reported as given."""
    run_id = await started(flows)
    await flows.publish_task(run_id, FIRST)
    delivery = await flows.receive_task("default", timeout=0)
    assert delivery is not None
    await flows.claim_task(delivery.task.id)
    await flows.report_finished(
        delivery.task.id, result=result, error=error, metadata=metadata
    )
    return delivery.task.id


async def test_metadata_is_stored_with_a_result(flows: Manager) -> None:
    task_id = await reported(flows, result=["red"], metadata=USAGE)

    task = await flows.get_task(task_id)
    assert task.status is TaskStatus.SUCCEEDED
    assert (task.result, task.metadata) == (["red"], USAGE)
    (listed,) = await flows.run_tasks(task.run_id)
    assert listed.metadata == USAGE


async def test_metadata_is_stored_with_a_failure(flows: Manager) -> None:
    task_id = await reported(flows, error="out of budget", metadata=USAGE)

    task = await flows.get_task(task_id)
    assert task.status is TaskStatus.FAILED
    assert (task.error, task.metadata) == ("out of budget", USAGE)


async def test_a_report_without_metadata_stores_none(flows: Manager) -> None:
    task_id = await reported(flows, result=["red"])

    assert (await flows.get_task(task_id)).metadata is None


@pytest.mark.parametrize(
    "metadata",
    [
        {"$secret": 1},
        {"when": {"$datetime": "yesterday"}},
        "x" * MAX_PAYLOAD_BYTES,
    ],
    ids=["reserved-key", "bad-datetime", "too-large"],
)
async def test_invalid_metadata_fails_the_task(
    flows: Manager, metadata: JsonValue
) -> None:
    task_id = await reported(flows, result=["red"], metadata=metadata)

    task = await flows.get_task(task_id)
    assert task.status is TaskStatus.FAILED
    assert task.error is not None and task.error.startswith("invalid metadata: ")
    assert (task.result, task.metadata) == (None, None)


async def test_invalid_metadata_on_a_failure_keeps_its_error(flows: Manager) -> None:
    task_id = await reported(flows, error="out of budget", metadata={"$secret": 1})

    task = await flows.get_task(task_id)
    assert task.status is TaskStatus.FAILED
    assert task.error is not None
    first, reason = task.error.split("\n")
    assert first == "out of budget"
    assert reason.startswith("invalid metadata: ")
    assert task.metadata is None


async def test_a_sub_flow_run_starts_with_its_inputs_resolved(
    flows: Manager,
) -> None:
    run_id = await started(flows)
    call = Address("call")

    sub_run = await flows.start_sub_run(run_id, call)
    again = await flows.start_sub_run(run_id, call)

    assert sub_run.id == sub_run_id_for(run_id, call) == again.id
    assert sub_run.flow == "g"
    assert sub_run.inputs == {"text": "red"}
    assert sub_run.root_id == run_id


ASKS_WHO: JsonValue = {
    "name": "asks_who",
    "version": "1.0.0",
    "steps": {
        "who": {"handler": "tasks:who", "params": {"by": "neorc.started_by"}},
        "call": {"flow": "asks_again", "params": {}},
    },
}
ASKS_AGAIN: JsonValue = {
    "name": "asks_again",
    "version": "1.0.0",
    "steps": {"who": {"handler": "tasks:who", "params": {"by": "neorc.started_by"}}},
}
ADA = RunStarter(StarterKind.USER, str(uuid.uuid4()), "Ada Lovelace")


@pytest.mark.parametrize(
    ("starter", "handed"),
    [
        (ADA, {"kind": "user", "id": ADA.id, "name": "Ada Lovelace"}),
        (
            RunStarter(StarterKind.SERVICE, "7", None),
            {"kind": "service", "id": "7", "name": None},
        ),
        (None, None),
    ],
)
async def test_a_runs_starter_reaches_its_sub_flow_runs_and_their_handlers(
    flows: Manager, starter: RunStarter | None, handed: JsonValue
) -> None:
    await flows.upload_flows([ASKS_AGAIN, ASKS_WHO])
    run = await flows.start_run("asks_who", {}, started_by=starter)
    await flows.publish_task(run.id, Address("who"))
    sub_run = await flows.start_sub_run(run.id, Address("call"))
    await flows.publish_task(sub_run.id, Address("who"))

    first = await flows.receive_task("default", timeout=0)
    second = await flows.receive_task("default", timeout=0)

    assert run.started_by == starter
    assert sub_run.started_by == starter
    assert first is not None
    assert second is not None
    assert first.inputs == {"by": handed}
    assert second.inputs == {"by": handed}


@pytest.mark.parametrize(
    ("kind", "id_", "name", "problem"),
    [
        (StarterKind.USER, "", None, "has an id"),
        (StarterKind.USER, "a\x00b", None, "id holds what no store can"),
        (StarterKind.SERVICE, "7", "bad\ud800", "name holds what no store can"),
        (StarterKind.USER, "x" * 201, None, "id is at most 200"),
        (StarterKind.USER, "7", "y" * 201, "name is at most 200"),
    ],
)
def test_a_starter_no_store_can_hold_is_refused(
    kind: StarterKind, id_: str, name: str | None, problem: str
) -> None:
    with pytest.raises(InvalidValueError, match=problem):
        RunStarter(kind, id_, name)


async def test_a_sub_flow_run_needs_its_called_flow(flows: Manager) -> None:
    await flows.upload_flows([CALLED])
    caller: JsonValue = {
        "name": "caller",
        "version": "1.0.0",
        "steps": {"call": {"flow": "g", "fixed_params": {"text": "x"}}},
    }
    await flows.upload_flows([caller])
    run = await flows.start_run("caller", {})

    sub_run = await flows.start_sub_run(run.id, Address("call"))
    await flows.cancel_run(run.id)

    assert sub_run.status is RunStatus.ACTIVE
    with pytest.raises(RunStateError):
        await flows.start_sub_run(run.id, Address("call"))
    with pytest.raises(FlowNotFoundError):
        await flows.get_flow("nothing")


ORDERS_CALLER: JsonValue = {
    "name": "orders_caller",
    "version": "1.0.0",
    "steps": {
        "fetch": {"handler": "tasks:fetch"},
        "call": {"flow": "process", "params": {"orders": "tasks.fetch"}},
    },
}

PROCESS: JsonValue = {
    "name": "process",
    "version": "1.0.0",
    "inputs": {"orders": "list[dict]"},
    "steps": {"work": {"handler": "tasks:work", "params": {"orders": "inputs.orders"}}},
}


async def fetched(flows: Manager, orders: JsonValue) -> uuid.UUID:
    """A run of ``orders_caller`` whose ``fetch`` task returned ``orders``."""
    await flows.upload_flows([PROCESS, ORDERS_CALLER])
    run = await flows.start_run("orders_caller", {})
    await flows.publish_task(run.id, Address("fetch"))
    await finish(flows, "default", orders)
    return run.id


@pytest.mark.parametrize("count", [MAX_LIST_ITEMS, MAX_LIST_ITEMS + 1, 1500])
async def test_a_sub_flow_run_takes_a_list_of_any_length_from_its_parent(
    flows: Manager, count: int
) -> None:
    """The cap is for whoever starts a run; a parent's own data is not held to it."""
    orders: list[JsonValue] = [{"id": i} for i in range(count)]
    run_id = await fetched(flows, orders)

    sub_run = await flows.start_sub_run(run_id, Address("call"))

    assert sub_run.inputs == {"orders": orders}
    assert (await flows.get_run(run_id)).status is RunStatus.ACTIVE


async def test_a_sub_flow_runs_list_input_is_still_of_its_type(
    flows: Manager,
) -> None:
    orders: list[JsonValue] = [{"id": 1}] * MAX_LIST_ITEMS
    orders.append("x")
    run_id = await fetched(flows, orders)

    with pytest.raises(InvalidValueError, match="item 1024 is a string"):
        await flows.start_sub_run(run_id, Address("call"))


async def test_a_run_started_by_a_caller_is_still_held_to_the_cap(
    flows: Manager,
) -> None:
    await flows.upload_flows([PROCESS])

    with pytest.raises(InvalidValueError, match="a list input has at most"):
        await flows.start_run("process", {"orders": [{}] * (MAX_LIST_ITEMS + 1)})


TWICE: JsonValue = {
    "name": "twice",
    "version": "1.0.0",
    "inputs": {"orders": "list[dict]", "codes": "list[string]"},
    "steps": {
        "check": {
            "fan_out": {"over": "inputs.orders"},
            "steps": {"one": {"handler": "tasks:check", "params": {"o": "neorc.item"}}},
        },
        "ship": {
            "fan_out": {"over": "inputs.orders"},
            "steps": {
                "two": {
                    "handler": "tasks:ship",
                    "params": {"o": "neorc.item", "after": "tasks.one"},
                },
                "codes": {
                    "fan_out": {"over": "inputs.codes"},
                    "steps": {
                        "three": {
                            "handler": "tasks:code",
                            "params": {"c": "neorc.item"},
                        }
                    },
                },
            },
        },
    },
}


async def test_fan_outs_one_after_another_each_take_a_full_list(
    flows: Manager,
) -> None:
    """Two fan-outs over the same 1024 orders, ship waiting on check, add nothing."""
    await flows.upload_flows([TWICE])
    orders: list[JsonValue] = [{"id": i} for i in range(MAX_LIST_ITEMS)]

    run = await flows.start_run("twice", {"orders": orders, "codes": ["a"]})

    assert run.status is RunStatus.ACTIVE


async def test_a_run_whose_nested_fan_outs_pass_the_cap_is_refused_at_start(
    flows: Manager,
) -> None:
    """Known from the inputs, so the caller hears it, and no run is started."""
    await flows.upload_flows([TWICE])
    orders: list[JsonValue] = [{"id": i} for i in range(513)]

    with pytest.raises(
        InvalidValueError, match=r"ship > codes: 513 x 2 = 1026 nested fan-out"
    ):
        await flows.start_run("twice", {"orders": orders, "codes": ["a", "b"]})
    assert await flows.list_runs() == []


async def test_events_are_waited_for_and_read_in_order(flows: Manager) -> None:
    run_id = await started(flows)
    (started_event,) = await flows.wait_for_events(0, timeout=0)

    async def finish_shortly() -> None:
        await asyncio.sleep(0.05)
        await flows.publish_task(run_id, FIRST)
        await finish(flows, "default", ["red"])

    async with asyncio.TaskGroup() as group:
        group.create_task(finish_shortly())
        events = await flows.wait_for_events(started_event.sequence, timeout=5)

    assert started_event.kind is EventKind.RUN_STARTED
    assert [(e.run_id, e.kind) for e in events] == [(run_id, EventKind.TASK_FINISHED)]


async def test_waiting_for_events_gives_up_at_the_deadline(
    flows: Manager,
) -> None:
    assert await flows.wait_for_events(0, timeout=0.1) == []


async def test_a_run_succeeds_with_its_sub_flows_output(flows: Manager) -> None:
    run_id = await started(flows)
    sub_run = await flows.start_sub_run(run_id, Address("call"))
    await flows.publish_task(sub_run.id, Address("echo"))
    await finish(flows, "default", "red")

    output = (await flows.get_flow("g")).definition.output
    succeeded = await flows.succeed_run(sub_run.id, output)

    assert succeeded.output == "red"
    state = await flows.run_state(run_id)
    assert state.steps[Address("call")].value == "red"


async def test_size_is_counted_in_utf_8_bytes_as_the_value_travels(
    flows: Manager,
) -> None:
    """Two bytes a character: well under the limit, though not as escaped ASCII."""
    wide = "é" * (MAX_PAYLOAD_BYTES // 4)
    run_id = await started(flows, word=wide)

    await flows.publish_task(run_id, FIRST)
    task_id = await finish(flows, "default", wide)

    assert (await flows.get_task(task_id)).status is TaskStatus.SUCCEEDED


async def test_a_version_uploaded_while_a_sub_run_starts_is_used_instead(
    flows: Manager, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = await started(flows)
    store = flows._store  # the race needs a hand inside the manager
    original = store.start_run
    uploaded: list[bool] = []

    async def upload_first(*args: object, **kwargs: object) -> object:
        if not uploaded:
            assert isinstance(CALLED, dict)
            uploaded.extend(await flows.upload_flows([{**CALLED, "version": "1.1.0"}]))
        return await original(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(store, "start_run", upload_first)

    sub_run = await flows.start_sub_run(run_id, Address("call"))

    assert uploaded == [True]
    assert str(sub_run.version) == "1.1.0"
    assert (await flows.get_run(run_id)).status is RunStatus.ACTIVE


async def test_a_waiting_worker_that_went_away_is_leased_nothing(
    flows: Manager,
) -> None:
    """A server does not end a handler when its client leaves; the wait asks."""
    run_id = await started(flows)
    looks = 0

    async def gone_after_one_look() -> bool:
        # Present for the first receive, which finds nothing; gone by the time
        # the publish wakes the wait, so nothing is received for it.
        nonlocal looks
        looks += 1
        return looks > 1

    async def publish_shortly() -> None:
        await asyncio.sleep(0.1)
        await flows.publish_task(run_id, FIRST)

    async with asyncio.TaskGroup() as group:
        group.create_task(publish_shortly())
        delivery = await flows.receive_task(
            "default", timeout=5, abandoned=gone_after_one_look
        )

    assert delivery is None
    assert looks == 2
    # The task is still there for the next worker, and a present one gets it.
    present = await flows.receive_task("default", timeout=0, abandoned=_here)
    assert present is not None and present.task.attempts == 1


async def _here() -> bool:
    return False
