# Copyright 2026 The neorc Authors
# SPDX-License-Identifier: Apache-2.0

"""Retries: a failed attempt tried again after a backoff, and a failed run by hand.

See docs/specs/retries.md. What every store does is in the store contract;
here are the policy, the flow file, the manager's wakeups, and whole runs.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from textwrap import dedent
from typing import Any

import pytest

from neorc_core import (
    FlowDefinitionError,
    Manager,
    QueueKind,
    RunStateError,
    RunStatus,
    TaskStatus,
)
from neorc_core._runs import Run, Task, retry_delay, sub_run_id_for
from neorc_core._values import JsonValue
from neorc_core.flows import (
    DEFAULT_MAX_RETRY_DELAY,
    DEFAULT_RETRIES,
    DEFAULT_RETRY_DELAY,
    Address,
    RetryPolicy,
    TaskStep,
    Version,
    parse_flow,
)
from neorc_core.local import LocalCluster, MemoryStore, MemoryTaskNotifier

TIMEOUT = 10

# The policy.


def test_a_task_is_retried_three_times_by_default() -> None:
    assert RetryPolicy() == RetryPolicy(
        DEFAULT_RETRIES, DEFAULT_RETRY_DELAY, DEFAULT_MAX_RETRY_DELAY
    )
    assert DEFAULT_RETRIES == 3


def test_the_ceiling_doubles_from_the_delay_up_to_the_cap() -> None:
    policy = RetryPolicy(limit=10, delay=2, max_delay=20)

    ceilings = [policy.ceiling(retry) for retry in range(1, 7)]

    assert ceilings == [2, 4, 8, 16, 20, 20]
    assert RetryPolicy(limit=100, delay=1, max_delay=60).ceiling(100) == 60
    with pytest.raises(ValueError, match="from 1"):
        policy.ceiling(0)


def test_the_jitter_picks_between_half_and_all_of_the_ceiling() -> None:
    policy = RetryPolicy(limit=5, delay=10, max_delay=300)

    assert policy.backoff(1, 0.0) == 5
    assert policy.backoff(1, 0.5) == 7.5
    assert policy.backoff(1, 1.0) == 10
    assert policy.backoff(3, 0.0) == 20
    assert policy.backoff(3, 1.0) == 40
    for jitter in (-0.1, 1.1):
        with pytest.raises(ValueError, match="jitter"):
            policy.backoff(1, jitter)


def _run(status: RunStatus = RunStatus.ACTIVE) -> Run:
    run_id = uuid.uuid4()
    return Run(run_id, "f", Version(1, 0, 0), {}, status, run_id)


def _task(retries: int, policy: RetryPolicy) -> Task:
    return Task(
        uuid.uuid4(),
        uuid.uuid4(),
        Address("work"),
        "default",
        "m:f",
        status=TaskStatus.RUNNING,
        retry_policy=policy,
        retries=retries,
    )


def test_a_failed_attempt_waits_its_backoff_while_retries_are_left() -> None:
    policy = RetryPolicy(limit=2, delay=10, max_delay=15)

    assert retry_delay(_task(0, policy), _run(), jitter=1.0) == 10
    assert retry_delay(_task(1, policy), _run(), jitter=1.0) == 15
    assert retry_delay(_task(1, policy), _run(), jitter=0.0) == 7.5
    assert retry_delay(_task(2, policy), _run()) is None
    assert retry_delay(_task(0, RetryPolicy(limit=0)), _run()) is None
    picked = retry_delay(_task(0, policy), _run())
    assert picked is not None and 5 <= picked <= 10


@pytest.mark.parametrize(
    "status", [RunStatus.CANCELLED, RunStatus.FAILED, RunStatus.SUCCEEDED]
)
def test_nothing_of_a_run_that_ended_is_retried(status: RunStatus) -> None:
    assert retry_delay(_task(0, RetryPolicy()), _run(status)) is None


# The flow file.


def _policy(task: JsonValue) -> RetryPolicy:
    """The retry policy of the one task of a flow file."""
    content = {"name": "f", "version": "1.0.0", "steps": {"work": task}}
    step = parse_flow(content).step("work")
    assert isinstance(step, TaskStep)
    return step.retries


def _retries(value: Any) -> RetryPolicy:
    return _policy({"handler": "m:f", "retries": value})


def test_a_task_with_no_retries_in_its_file_has_the_defaults() -> None:
    assert _policy({"handler": "m:f"}) == RetryPolicy()


@pytest.mark.parametrize(
    ("value", "policy"),
    [
        (5, RetryPolicy(limit=5)),
        (0, RetryPolicy(limit=0)),
        ({"limit": 2}, RetryPolicy(limit=2)),
        ({"delay": 1, "max_delay": 30}, RetryPolicy(delay=1, max_delay=30)),
        ({"delay": 0.5}, RetryPolicy(delay=0.5)),
        # A first delay past the default cap raises the cap to it.
        ({"delay": 600}, RetryPolicy(delay=600, max_delay=600)),
        ({"limit": 1, "delay": 0, "max_delay": 0}, RetryPolicy(1, 0, 0)),
    ],
)
def test_a_tasks_retries_are_read_from_its_file(
    value: Any, policy: RetryPolicy
) -> None:
    assert _retries(value) == policy


@pytest.mark.parametrize(
    ("value", "problem"),
    [
        (-1, r"steps\.work\.retries: -1 must be a whole number from 0 to 100"),
        (101, r"steps\.work\.retries: 101 must be a whole number"),
        (True, r"steps\.work\.retries: True must be a whole number"),
        (1.5, r"steps\.work\.retries: 1\.5 must be a whole number"),
        ({"limit": "3"}, r"steps\.work\.retries\.limit: '3' must be a whole number"),
        ({"delay": -1}, r"steps\.work\.retries\.delay: -1 must be a number of seconds"),
        ({"delay": True}, r"retries\.delay: True must be a number of seconds"),
        ({"max_delay": 86401}, r"retries\.max_delay: 86401 must be a number"),
        ({"delay": 10, "max_delay": 5}, r"max_delay: 5 must be at least the delay, 10"),
        ({"backoff": 2}, r"steps\.work\.retries: unknown field 'backoff'"),
    ],
)
def test_retries_that_cannot_be_are_refused(value: Any, problem: str) -> None:
    with pytest.raises(FlowDefinitionError, match=problem):
        _retries(value)


# The manager: a worker waiting on the queue is woken when a retry is due.


async def test_a_waiting_worker_is_woken_when_a_retry_comes_due() -> None:
    manager = Manager(
        MemoryStore(queues={"default": QueueKind.WORKER}),
        tasks=MemoryTaskNotifier(),
        events=MemoryTaskNotifier(),
    )
    await manager.upload_flows(
        [
            {
                "name": "f",
                "version": "1.0.0",
                "steps": {
                    "work": {
                        "handler": "m:f",
                        "retries": {"limit": 1, "delay": 0.4, "max_delay": 0.4},
                    }
                },
            }
        ]
    )
    run = await manager.start_run("f", {})
    await manager.publish_task(run.id, Address("work"))
    first = await manager.receive_task("default", timeout=1)
    assert first is not None
    waiting = await manager.report_finished(first.task.id, error="flaky")
    assert waiting.retry_at is not None
    start = time.monotonic()

    # Nothing announces a retry coming due but the manager's own wakeup: a
    # worker would otherwise wait out its whole poll.
    again = await manager.receive_task("default", timeout=30)

    assert again is not None and again.task.id == first.task.id
    assert time.monotonic() - start < 5
    assert datetime.now(UTC) >= waiting.retry_at


# Whole runs.


def project(tmp_path: Path, handlers: str, **flows: str) -> Path:
    """Flow files and a handlers module under a name no other test uses."""
    module = f"handlers_{uuid.uuid4().hex}"
    (tmp_path / f"{module}.py").write_text(dedent(handlers))
    flows_dir = tmp_path / "flows"
    flows_dir.mkdir()
    for name, text in flows.items():
        (flows_dir / f"{name}.yaml").write_text(dedent(text).replace("MODULE", module))
    return flows_dir


FLAKY = """\
    def flaky(attempts):
        if attempts < 3:
            raise RuntimeError(f"attempt {attempts}")
        return attempts
    """

FLAKY_FLOW = """\
    name: flaky
    version: 1.0.0
    output: tasks.flaky
    steps:
      flaky:
        handler: MODULE:flaky
        params: {attempts: neorc.attempts}
        retries: RETRIES
    """


async def test_a_task_that_fails_then_succeeds_on_a_retry_ends_its_run_well(
    tmp_path: Path,
) -> None:
    flows_dir = project(
        tmp_path,
        FLAKY,
        flaky=FLAKY_FLOW.replace("RETRIES", "{limit: 3, delay: 0.05}"),
    )

    async with LocalCluster(code_location=tmp_path) as cluster:
        await cluster.upload(flows_dir)
        await cluster.start()
        run = await cluster.run("flaky", {}, timeout=TIMEOUT)
        (task,) = await cluster.manager.run_tasks(run.id)

    assert run.status is RunStatus.SUCCEEDED
    assert run.output == 3
    assert (task.status, task.attempts, task.retries) == (TaskStatus.SUCCEEDED, 3, 2)
    assert task.error is None


async def test_a_task_out_of_retries_fails_its_run(tmp_path: Path) -> None:
    flows_dir = project(
        tmp_path,
        FLAKY,
        flaky=FLAKY_FLOW.replace("RETRIES", "{limit: 1, delay: 0.05}"),
    )

    async with LocalCluster(code_location=tmp_path) as cluster:
        await cluster.upload(flows_dir)
        await cluster.start()
        run = await cluster.run("flaky", {}, timeout=TIMEOUT)
        (task,) = await cluster.manager.run_tasks(run.id)

    assert run.status is RunStatus.FAILED
    assert run.reason == "flaky failed"
    assert (task.status, task.attempts, task.retries) == (TaskStatus.FAILED, 2, 1)
    assert task.error == "RuntimeError: attempt 2"


async def test_a_run_out_of_retries_goes_on_when_retried_by_hand(
    tmp_path: Path,
) -> None:
    flows_dir = project(
        tmp_path,
        FLAKY,
        flaky=FLAKY_FLOW.replace("RETRIES", "{limit: 1, delay: 0.05}"),
    )

    async with LocalCluster(code_location=tmp_path) as cluster:
        await cluster.upload(flows_dir)
        await cluster.start()
        failed = await cluster.run("flaky", {}, timeout=TIMEOUT)
        assert failed.status is RunStatus.FAILED

        await cluster.client.retry_run(failed.id)
        run = await cluster.wait(failed.id, timeout=TIMEOUT)
        (task,) = await cluster.manager.run_tasks(run.id)

    assert run.status is RunStatus.SUCCEEDED
    assert run.output == 3
    assert run.reason is None
    # Its retries started over: this is the first attempt since, and it held.
    assert (task.status, task.attempts, task.retries) == (TaskStatus.SUCCEEDED, 3, 0)


async def test_a_failed_sub_flow_run_goes_on_with_its_tree(tmp_path: Path) -> None:
    flows_dir = project(
        tmp_path,
        """\
        from pathlib import Path

        def fixed(word, marker):
            if not Path(marker).exists():
                raise RuntimeError("not yet")
            return word.upper()
        """,
        parent="""\
        name: parent
        version: 1.0.0
        output: flows.call
        steps:
          call:
            flow: child
            fixed_params: {word: red}
        """,
        child=f"""\
        name: child
        version: 1.0.0
        inputs:
          word: string
        output: tasks.fixed
        steps:
          fixed:
            handler: MODULE:fixed
            params: {{word: inputs.word}}
            fixed_params: {{marker: "{tmp_path / "marker"}"}}
            retries: 0
        """,
    )

    async with LocalCluster(code_location=tmp_path) as cluster:
        await cluster.upload(flows_dir)
        await cluster.start()
        failed = await cluster.run("parent", {}, timeout=TIMEOUT)
        child_id = sub_run_id_for(failed.id, Address("call"))
        assert (await cluster.client.get_run(child_id)).status is RunStatus.FAILED

        (tmp_path / "marker").touch()
        await cluster.client.retry_run(child_id)  # any run of the tree
        run = await cluster.wait(failed.id, timeout=TIMEOUT)
        child = await cluster.client.get_run(child_id)

    assert run.status is RunStatus.SUCCEEDED
    assert run.output == "RED"
    assert child.status is RunStatus.SUCCEEDED


async def test_a_run_that_did_not_fail_is_not_retried(tmp_path: Path) -> None:
    flows_dir = project(
        tmp_path, FLAKY, flaky=FLAKY_FLOW.replace("RETRIES", "{delay: 0}")
    )

    async with LocalCluster(code_location=tmp_path) as cluster:
        await cluster.upload(flows_dir)
        await cluster.start()
        run = await cluster.run("flaky", {}, timeout=TIMEOUT)

        with pytest.raises(RunStateError, match="succeeded: only a failed run"):
            await cluster.client.retry_run(run.id)

    assert run.status is RunStatus.SUCCEEDED


async def test_a_task_waiting_for_its_retry_leaves_its_run_running(
    tmp_path: Path,
) -> None:
    flows_dir = project(
        tmp_path,
        FLAKY,
        flaky=FLAKY_FLOW.replace("RETRIES", "{limit: 3, delay: 60}"),
    )

    async with LocalCluster(code_location=tmp_path) as cluster:
        await cluster.upload(flows_dir)
        await cluster.start()
        started = await cluster.client.start_run("flaky", {})

        async def waiting() -> Task | None:
            tasks = await cluster.manager.run_tasks(started.id)
            return tasks[0] if tasks and tasks[0].retries == 1 else None

        async with asyncio.timeout(TIMEOUT):
            while (task := await waiting()) is None:
                await asyncio.sleep(0.01)
        await asyncio.sleep(0.2)  # the scheduler has seen the event by now
        run = await cluster.client.get_run(started.id)

    assert run.status is RunStatus.ACTIVE
    assert task.status is TaskStatus.PENDING
    assert task.error == "RuntimeError: attempt 1"
    assert task.retry_at is not None
