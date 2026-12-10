# Copyright 2026 The neorc Authors
# SPDX-License-Identifier: Apache-2.0

"""What the manager does for flows, against the store port.

The manager records and queues; it does not decide what happens next, which is
the scheduler's job. It validates what it is asked to record and rejects what is
invalid.
"""

from __future__ import annotations

import asyncio
import logging
import reprlib
import time
import uuid
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import TypeVar

from neorc_core import _values
from neorc_core._errors import (
    FlowDefinitionError,
    FlowNotFoundError,
    FlowVersionError,
    InvalidValueError,
    PermissionDeniedError,
    QueueKindError,
    RunStateError,
    TaskNotFoundError,
)
from neorc_core._planner import branch_problem
from neorc_core._queues import Queue, QueueKind
from neorc_core._runs import (
    Event,
    QueueTask,
    Run,
    RunId,
    RunStarter,
    RunStatus,
    StoredFlow,
    Task,
    TaskDelivery,
    canonical_content,
    check_tags,
    ensure_active,
)
from neorc_core._task import TaskId, TaskStatus
from neorc_core._values import JsonValue
from neorc_core._wire import starter_to
from neorc_core.flows import (
    Address,
    FlowDefinition,
    InputType,
    Namespace,
    Reference,
    RunState,
    SubFlowStep,
    TaskStep,
    Version,
    is_name,
    is_queue_name,
    parse_flow,
    resolve,
)
from neorc_core.flows._validation import check_flow, check_output
from neorc_core.forms import check_form_inputs, check_form_result, step_forms
from neorc_core.ports._clients import DEFAULT_LEASE_SECONDS, check_lease_seconds
from neorc_core.ports._store import DEFAULT_PAGE, Store
from neorc_core.ports._task_notifier import TaskNotifier

CANCELLED_BY_HAND = "cancelled by hand"

QUEUE_WINDOW = timedelta(hours=24)
"""How far back a queue's tasks are listed, when the caller does not say."""

_START_ATTEMPTS = 3
"""Starts to try while uploads keep replacing a flow's latest version."""

ABANDON_POLL_SECONDS = 0.25
"""How often a waiting ``receive_task`` asks whether its caller has gone."""

_UNSTORED_TASK_ID = uuid.UUID(int=0)
"""Stands in for the id of a task not stored yet: every id encodes as long."""

RETRY_WAKE_SLACK_SECONDS = 0.05
"""How long after a retry is due the manager wakes the workers waiting for it."""

_log = logging.getLogger(__name__)


OnQueue = str | Collection[str] | None
"""The queue a task must be on: one queue's name, any of several, or any."""


class Manager:
    """Serves flow uploads and runs, the scheduler's requests, and workers.

    ``tasks`` wakes workers waiting for a task; ``events`` wakes a scheduler
    waiting for events. Both wakeups are hints: a waiter that finds nothing
    waits again.
    """

    def __init__(
        self, store: Store, *, tasks: TaskNotifier, events: TaskNotifier
    ) -> None:
        self._store = store
        self._tasks = tasks
        self._events = events
        self._waking: set[asyncio.Future[None]] = set()

    # Flows and runs.

    async def upload_flows(self, contents: Sequence[JsonValue]) -> list[bool]:
        """Validate flows deployed together, then store their versions as one.

        ``contents`` are flow files as their JSON structure. The flows that will
        be latest are checked as a set, so a sub-flow may be uploaded with its
        caller or before it. Returns, per flow, whether a new version was
        stored; ``False`` for an identical upload.

        The rules for uploads only, which ``check_flow`` leaves out for a stored
        flow, hold for a new version. A version stored before them, uploaded
        again unchanged, is an identical upload, as any other is.

        Raises ``FlowDefinitionError`` for an invalid flow or set, a task on a
        queue nobody declared, or a task with a form on a worker queue, and
        ``FlowVersionError`` for a version rule broken; either way nothing is
        stored.
        """
        definitions: list[FlowDefinition] = []
        problems: list[str] = []
        for index, content in enumerate(contents):
            try:
                definition = parse_flow(content, stored=True)
            except FlowDefinitionError as exc:
                problems.extend(f"flow {index + 1}: {p}" for p in exc.problems)
                continue
            definitions.append(definition)
            upload_only = check_flow(definition)
            if upload_only and not await self._is_stored(definition, content):
                problems.extend(f"flow {index + 1}: {p}" for p in upload_only)
        if problems:
            raise FlowDefinitionError(problems)
        # A declared queue stays declared, so this holds when the flows are
        # stored, though it is not one step with storing them.
        declared = {queue.name: queue.kind for queue in await self._store.queues()}
        problems = [
            f"{definition.name}: {task.name} is on queue {task.queue!r}, which is "
            "not declared"
            for definition in definitions
            for task in definition.tasks()
            if task.queue not in declared
        ]
        # A form is how a person answers a task of an external queue.
        for definition, content in zip(definitions, contents, strict=True):
            with_form = step_forms(content)
            problems.extend(
                f"{definition.name}: {task.name} has a form and is on queue "
                f"{task.queue!r}, which is not an external queue"
                for task in definition.tasks()
                if task.name in with_form
                and declared.get(task.queue) is QueueKind.WORKER
            )
        if problems:
            raise FlowDefinitionError(problems)

        stored = await self._store.store_flows(
            [
                StoredFlow(definition, content)
                for definition, content in zip(definitions, contents, strict=True)
            ]
        )
        await self._events.notify()  # a new version cancels runs
        return stored

    async def _is_stored(self, definition: FlowDefinition, content: JsonValue) -> bool:
        """Whether ``content`` is already stored, as the version it names.

        A stored version's content never changes, so this still holds when the
        store decides the upload is identical.
        """
        try:
            same = await self._store.get_flow(definition.name, definition.version)
        except FlowNotFoundError:
            return False
        return canonical_content(same.content) == canonical_content(content)

    async def get_flow(self, name: str, version: Version | None = None) -> StoredFlow:
        """A flow version, the latest when ``version`` is ``None``."""
        _lookup(name, "flow name")
        return await self._store.get_flow(name, version)

    async def latest_flows(self) -> list[StoredFlow]:
        """The latest version of every flow."""
        return await self._store.latest_flows()

    async def flow_versions(self, name: str) -> list[StoredFlow]:
        """Every stored version of a flow, newest first."""
        _lookup(name, "flow name")
        return await self._store.flow_versions(name)

    async def list_runs(
        self,
        *,
        flow: str | None = None,
        status: RunStatus | None = None,
        tags: Sequence[str] = (),
        root_only: bool = True,
        before: RunId | None = None,
        limit: int = DEFAULT_PAGE,
    ) -> list[Run]:
        """A page of runs, newest first, as ``Store.list_runs`` gives it.

        ``tags`` keeps the runs that have every one of them.
        ``InvalidValueError`` for what is not a tag.
        """
        if flow is not None:
            _lookup(flow, "flow name")
        if limit < 1:
            raise InvalidValueError(f"limit is at least 1, not {limit}")
        return await self._store.list_runs(
            flow=flow,
            status=status,
            tags=check_tags(tags),
            root_only=root_only,
            before=before,
            limit=limit,
        )

    async def run_tasks(self, run_id: RunId) -> list[Task]:
        """A run's tasks, in publishing order, for a status query."""
        return await self._store.run_tasks(run_id)

    async def sub_runs(self, run_id: RunId) -> list[Run]:
        """A run's direct sub-flow runs, in the order they started."""
        return await self._store.sub_runs(run_id)

    async def start_run(
        self,
        flow: str,
        inputs: Mapping[str, JsonValue],
        *,
        started_by: RunStarter | None = None,
        tags: Sequence[str] = (),
    ) -> Run:
        """Start a run of ``flow``'s latest version, for ``started_by``.

        ``inputs`` are in their JSON form, and must be exactly the flow's
        declared inputs, each of its declared type: ``InvalidValueError``
        otherwise. ``FlowNotFoundError`` if there is no such flow.
        ``started_by`` is who asked, as the host names them; the run and
        every sub-flow run of its tree keep it. ``tags`` label the run, such
        as ``project:web``; the tree keeps them too, each once and sorted.
        ``InvalidValueError`` for what is not a tag, and for too many.
        """
        _lookup(flow, "flow name")
        run = await self._start_latest(
            flow, inputs, started_by=started_by, tags=check_tags(tags)
        )
        await self._events.notify()
        return run

    async def get_run(self, run_id: RunId) -> Run:
        """A run, for a status query."""
        return await self._store.get_run(run_id)

    async def run_state(self, run_id: RunId) -> RunState:
        """What a run's tasks and sub-flow runs have produced so far."""
        return await self._store.run_state(run_id)

    async def cancel_run(self, run_id: RunId, reason: str = CANCELLED_BY_HAND) -> None:
        """Cancel a run by hand, and with it every active run in its tree.

        Raises ``RunStateError`` if the run has already finished.
        """
        run = await self._store.get_run(run_id)
        if run.status is not RunStatus.ACTIVE:
            raise RunStateError(f"run {run_id} is already {run.status.value}")
        await self._store.cancel_run_tree(run_id, reason)
        await self._events.notify()

    async def retry_run(self, run_id: RunId) -> list[Task]:
        """Retry by hand the failed tasks of a failed run's tree, and go on with it.

        For a task whose retries were used up: it is pending again with all
        of its retries, as a new task is, and its backoff starts over. Every
        failed task of the tree is, and every failed run of the tree is active
        again, so the scheduler takes it up where it stopped. ``run_id`` is any
        run of the tree. Returns the tasks retried.

        Raises ``RunStateError`` unless the tree failed, and
        ``FlowVersionError`` if a version of one of its flows was uploaded
        since: an active run is on its flow's latest version.
        """
        retried = await self._store.retry_run_tree(run_id)
        await self._tasks.notify()
        await self._events.notify()
        return retried

    # The scheduler's requests.

    async def fail_run(self, run_id: RunId, reason: str) -> None:
        """Fail every active run in a run's tree; nothing changes if none is."""
        await self._store.fail_run_tree(run_id, reason)
        await self._events.notify()

    async def succeed_run(self, run_id: RunId, output: Reference | None) -> Run:
        """Mark an active run succeeded, with the value of ``output`` if any.

        Raises ``RunStateError`` if the run is not active, or its output is not
        available yet.
        """
        value: JsonValue = None
        if output is not None:
            _, definition, state = await self._context(run_id)
            problems = check_output(definition, output)
            if problems:
                raise InvalidValueError(f"{definition.name}: " + "; ".join(problems))
            resolved = resolve(definition, state, None, output)
            if resolved is None:
                raise RunStateError(f"run {run_id}: {output} is not available yet")
            value = resolved.value
        succeeded = await self._store.succeed_run(run_id, value)
        await self._events.notify()
        return succeeded

    async def publish_task(self, run_id: RunId, address: Address) -> Task:
        """Publish the task at ``address`` in an active run.

        The task's queue, handler and inputs come from the run's version of the
        flow; the inputs are stored as references. Rejected with
        ``PayloadTooLargeError`` if the complete encoded payload a worker would
        receive is over the limit, ``RunStateError`` if the run is not active or
        an input is not available yet, and ``InvalidValueError`` if the flow has
        no task at ``address``. Publishing an address again changes nothing.
        """
        run, definition, state = await self._context(run_id)
        ensure_active(run)
        step = _step_at(definition, address, TaskStep)
        inputs = _inputs(run, definition, state, step, address)
        _values.ensure_fits(_encoded_delivery(inputs))
        task = await self._store.publish_task(
            run_id,
            address,
            queue=step.queue,
            handler=step.handler,
            params=step.params,
            fixed_params=step.fixed_params,
            retry_policy=step.retries,
        )
        await self._tasks.notify()
        return task

    async def start_sub_run(self, parent_id: RunId, address: Address) -> Run:
        """Start the sub-flow run at ``address`` in an active parent run.

        It runs the called flow's latest version, with its inputs resolved now
        and checked against that version's declared types. It has the parent's
        starter and tags. Starting the same address again returns the run
        already started.
        """
        run, definition, state = await self._context(parent_id)
        ensure_active(run)
        step = _step_at(definition, address, SubFlowStep)
        inputs = _inputs(run, definition, state, step, address)
        # Whoever asks, the scheduler included: the tree is its starter's.
        # A run's starter never changes, so the parent's holds for the write.
        sub_run = await self._start_latest(
            step.flow,
            inputs,
            parent_id=parent_id,
            parent_address=address,
            started_by=run.started_by,
            tags=run.tags,
        )
        await self._events.notify()
        return sub_run

    async def wait_for_events(
        self, after: int, *, timeout: float, limit: int = 100
    ) -> list[Event]:
        """Events with a sequence above ``after``, waiting up to ``timeout`` for one.

        Returns an empty list when the wait ends with nothing new.
        """
        deadline = time.monotonic() + timeout
        async with self._events.subscribe() as subscription:
            while True:
                events = await self._store.events_after(after, limit=limit)
                if events:
                    return events
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return []
                await subscription.wait(timeout=remaining)

    async def last_sequence(self) -> int:
        """The latest event's sequence, or 0: where a reader wanting news starts."""
        return await self._store.last_sequence()

    # Workers.

    async def task_definitions(self, queue: str) -> list[TaskStep]:
        """Every task on ``queue`` in the latest flows, for a worker to check.

        One task step per flow that defines it, flows in name order. Raises
        ``PermissionDeniedError`` for a queue that is not a declared worker
        queue, which no worker serves.
        """
        _queue(queue)
        await self._ensure_worker_queue(queue)
        return [
            task
            for flow in await self._store.latest_flows()
            for task in flow.definition.tasks()
            if task.queue == queue
        ]

    async def receive_task(
        self,
        queue: str,
        *,
        timeout: float,
        lease_seconds: float = DEFAULT_LEASE_SECONDS,
        abandoned: Callable[[], Awaitable[bool]] | None = None,
    ) -> TaskDelivery | None:
        """Lease the next task on ``queue``, waiting up to ``timeout`` for one.

        The delivery carries the task's inputs with every reference filled in,
        and the metadata known at publish time.

        ``abandoned`` says whether the caller has gone away meanwhile: a server
        does not end a handler when its client leaves. It is asked every
        ``ABANDON_POLL_SECONDS`` of the wait and before every receive, and the
        wait ends with ``None`` once it says so, so a task is received only for
        a worker known to be there a moment before. A worker lost between that
        moment and its reply keeps the lease until it lapses.

        Raises ``PermissionDeniedError`` for an external queue, whose tasks
        end only by a completion, and for a queue nobody declared.
        """
        _queue(queue)
        check_lease_seconds(lease_seconds)
        await self._ensure_worker_queue(queue)
        deadline = time.monotonic() + timeout
        async with self._tasks.subscribe() as subscription:
            while True:
                if abandoned is not None and await abandoned():
                    return None
                task = await self._store.receive_task(
                    queue, lease_seconds=lease_seconds
                )
                if task is not None:
                    return await self._delivery(task)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return None
                    if abandoned is None:
                        await subscription.wait(timeout=remaining)
                        break
                    slice_ = min(remaining, ABANDON_POLL_SECONDS)
                    if await subscription.wait(timeout=slice_):
                        break  # woken: receive again
                    if await abandoned():
                        return None

    # A worker's claim, heartbeat and report name the queues its permissions
    # are bound to, when it has them: a task on another queue is not found, as
    # an id that does not exist, so a worker learns nothing about other queues'
    # tasks.

    async def claim_task(self, task_id: TaskId, *, queue: OnQueue = None) -> None:
        """Record that a worker claimed a task and is starting it.

        Raises ``RunStateError`` if the task's run is no longer active: the
        worker drops the task, and it is never handed out again.
        """
        await self._ensure_on_queue(task_id, queue)
        await self._store.claim_task(task_id)

    async def extend_lease(
        self,
        task_id: TaskId,
        *,
        lease_seconds: float = DEFAULT_LEASE_SECONDS,
        queue: OnQueue = None,
    ) -> datetime:
        """Take a worker's heartbeat; return the lease's new expiry."""
        check_lease_seconds(lease_seconds)
        await self._ensure_on_queue(task_id, queue)
        return await self._store.extend_task_lease(task_id, lease_seconds=lease_seconds)

    async def report_finished(
        self,
        task_id: TaskId,
        *,
        result: JsonValue = None,
        error: str | None = None,
        queue: OnQueue = None,
    ) -> Task:
        """Record a task's result, or its failure when ``error`` is set.

        A result that is not a valid value, or is over the size limit, fails the
        task instead, with the reason as its error.

        A failure with retries left makes the task pending again, until its
        ``retry_at``; the workers waiting on its queue are woken then. See
        ``Store.finish_task``.
        """
        await self._ensure_on_queue(task_id, queue)
        if error is None:
            try:
                result = _values.encode(_values.decode(result))
                _values.ensure_fits(_values.dumps_json(result))
            except InvalidValueError as exc:
                result, error = None, f"invalid result: {exc}"
        finished = await self._store.finish_task(task_id, result=result, error=error)
        if finished.retry_at is not None:
            self._wake_workers_at(finished.retry_at)
        await self._events.notify()
        return finished

    def _wake_workers_at(self, moment: datetime) -> None:
        """Wake the workers waiting for a task at ``moment``, when a retry is due.

        A hint, as every wakeup is: no announcement says a retry came due, and
        a worker that is not woken finds it at its next poll. This one is lost
        if the manager stops first.
        """
        delay = (moment - datetime.now(UTC)).total_seconds()
        asyncio.get_running_loop().call_later(
            max(0.0, delay) + RETRY_WAKE_SLACK_SECONDS, self._wake_workers
        )

    def _wake_workers(self) -> None:
        waking = asyncio.ensure_future(self._tasks.notify())
        self._waking.add(waking)
        waking.add_done_callback(self._woken)

    def _woken(self, waking: asyncio.Future[None]) -> None:
        self._waking.discard(waking)
        if not waking.cancelled() and waking.exception() is not None:
            _log.warning("could not wake workers for a retry: %s", waking.exception())

    # Responders: a person or another system, completing tasks by their id
    # with no lease. See docs/specs/task-completion.md.

    async def pending_tasks(
        self, queue: str, *, limit: int = DEFAULT_PAGE
    ) -> list[TaskDelivery]:
        """Up to ``limit`` pending tasks of ``queue``, oldest first, inputs filled in.

        Each comes as a worker would receive it, and none is leased or changed.
        """
        _queue(queue)
        if limit < 1:
            raise InvalidValueError(f"limit is at least 1, not {limit}")
        # Tasks of one run share its definition and state: read once per run.
        contexts: dict[RunId, tuple[Run, FlowDefinition, RunState]] = {}
        deliveries = []
        for task in await self._store.pending_tasks(queue, limit=limit):
            if task.run_id not in contexts:
                contexts[task.run_id] = await self._context(task.run_id)
            deliveries.append(_delivered(task, *contexts[task.run_id]))
        return deliveries

    async def complete_task(
        self,
        task_id: TaskId,
        *,
        result: JsonValue = None,
        error: str | None = None,
        queue: OnQueue = None,
    ) -> Task:
        """End a pending task with a result, or with its failure when ``error`` is set.

        Raises ``TaskStateError`` unless the task is pending, and
        ``RunStateError`` if its run is no longer active. A result that is not
        a valid value, is over the size limit, or is not what the form of the
        task's step submits, is refused with ``InvalidValueError``, and the
        task stays pending for a result that is.
        """
        await self._ensure_on_queue(task_id, queue)
        if error is None:
            result = _values.encode(_values.decode(result))
            _values.ensure_fits(_values.dumps_json(result))
            # A task's step and its run's version never change, so what the
            # form asks holds for the write after.
            task = await self._store.get_task(task_id)
            run = await self._store.get_run(task.run_id)
            content = (await self._store.get_flow(run.flow, run.version)).content
            form = step_forms(content).get(task.address.step)
            if form is not None:
                # The form may read the task's inputs: a list of items, each
                # with a value of its own in the result.
                inputs = (await self._delivery(task)).inputs
                check_form_result(task.address.step, form, result, inputs)
        completed = await self._store.complete_task(task_id, result=result, error=error)
        await self._events.notify()
        return completed

    async def get_task(self, task_id: TaskId) -> Task:
        """A task, for a status query."""
        return await self._store.get_task(task_id)

    # A page for people: a queue's tasks, and one task with its inputs.

    async def queue_tasks(
        self,
        queue: str,
        *,
        since: datetime | None = None,
        status: TaskStatus | None = None,
        flow: str | None = None,
        limit: int = DEFAULT_PAGE,
    ) -> list[QueueTask]:
        """Up to ``limit`` tasks of ``queue`` that changed since ``since``.

        In any status, the task published last first, each with the flow and
        version of its run. ``since`` is ``QUEUE_WINDOW`` ago when not given.
        ``status`` and ``flow`` keep only the tasks in that status and of that
        flow.
        """
        _queue(queue)
        if flow is not None:
            _lookup(flow, "flow")
        if limit < 1:
            raise InvalidValueError(f"limit is at least 1, not {limit}")
        if since is None:
            since = datetime.now(UTC) - QUEUE_WINDOW
        elif since.tzinfo is None:
            raise InvalidValueError("since needs a time zone")
        return await self._store.queue_tasks(
            queue, since=since, status=status, flow=flow, limit=limit
        )

    async def task_inputs(self, task_id: TaskId) -> TaskDelivery:
        """A task with its inputs filled in, as a worker would receive it.

        Nothing is leased or changed. Raises ``TaskNotFoundError`` for an
        unknown task.
        """
        return await self._delivery(await self._store.get_task(task_id))

    # Queues.

    async def declare_queue(self, name: str, kind: QueueKind) -> None:
        """Declare ``name`` a queue of ``kind``, whatever it was declared before."""
        _queue(name)
        await self._store.declare_queue(name, kind)

    async def add_queue(self, name: str, kind: QueueKind) -> bool:
        """Declare a new queue of ``kind``; whether it is new.

        A queue declared already with ``kind`` is left as it is. Raises
        ``QueueKindError`` for one declared with another kind: changing a kind
        is the operator's, with ``declare_queue``.
        """
        _queue(name)
        declared = await self._store.queue_kind(name)
        if declared is None:
            await self._store.declare_queue(name, kind)
            return True
        if declared is not kind:
            raise QueueKindError(
                f"queue {name!r} is {_a(declared)} queue, and stays one: its operator"
                " changes a kind, with neorc queues declare"
            )
        return False

    async def queues(self) -> list[Queue]:
        """Every declared queue, by name."""
        return await self._store.queues()

    async def queue_kind(self, name: str) -> QueueKind | None:
        """The kind of a queue, or ``None`` if nobody declared it."""
        _queue(name)
        return await self._store.queue_kind(name)

    async def _start_latest(
        self,
        flow: str,
        inputs: Mapping[str, JsonValue],
        *,
        parent_id: RunId | None = None,
        parent_address: Address | None = None,
        started_by: RunStarter | None = None,
        tags: Sequence[str] = (),
    ) -> Run:
        """Start a run on the latest version, checking inputs against that version.

        A version uploaded between reading the latest and starting the run is
        not a reason to refuse: check against the new latest and start again.
        Only a run with no parent has its list inputs held to
        ``MAX_LIST_ITEMS``, and the fan-outs over them nested in one another to
        ``MAX_BRANCHES``, refused here rather than failed at its first plan: a
        sub-flow run's come from its parent's flow, and one its parent hands on
        from a caller is that caller's list, held to it already. What a sub-flow
        run fans out over such a list, the planner holds to its share of its
        parent's branches.
        """
        max_list_items = MAX_LIST_ITEMS if parent_id is None else None
        for attempt in range(_START_ATTEMPTS):
            stored = await self._store.get_flow(flow)
            check_inputs(stored.definition, inputs, max_list_items=max_list_items)
            if parent_id is None:
                problem = branch_problem(stored.definition, inputs)
                if problem is not None:
                    raise InvalidValueError(problem)
            check_form_inputs(flow, stored.content, inputs)
            try:
                return await self._store.start_run(
                    flow,
                    stored.version,
                    inputs,
                    parent_id=parent_id,
                    parent_address=parent_address,
                    started_by=started_by,
                    tags=tags,
                )
            except FlowVersionError:
                if attempt == _START_ATTEMPTS - 1:
                    raise
        raise AssertionError("unreachable")

    async def _context(self, run_id: RunId) -> tuple[Run, FlowDefinition, RunState]:
        run = await self._store.get_run(run_id)
        definition = (await self._store.get_flow(run.flow, run.version)).definition
        return run, definition, await self._store.run_state(run_id)

    async def _ensure_on_queue(self, task_id: TaskId, queue: OnQueue) -> None:
        """Raise ``TaskNotFoundError`` for a task that is not on ``queue``, if named.

        ``queue`` is one queue's name, or the names of several. A task's queue
        never changes, so the answer holds for the write after.
        """
        if queue is None:
            return
        allowed = {queue} if isinstance(queue, str) else set(queue)
        if (await self._store.get_task(task_id)).queue not in allowed:
            raise TaskNotFoundError(str(task_id))

    async def _ensure_worker_queue(self, queue: str) -> None:
        """Raise ``PermissionDeniedError`` unless ``queue`` is a declared worker queue.

        Whoever asks, and with authentication off too: a worker told so stops,
        as it does for a refused token, rather than poll a queue it will never
        be given a task from.
        """
        kind = await self._store.queue_kind(queue)
        if kind is None:
            raise PermissionDeniedError(
                f"queue {queue!r} is not declared: no worker is served from it"
            )
        if kind is QueueKind.EXTERNAL:
            raise PermissionDeniedError(
                f"queue {queue!r} is external: its tasks are completed, "
                "and no worker receives them"
            )

    async def _delivery(self, task: Task) -> TaskDelivery:
        return _delivered(task, *await self._context(task.run_id))


def _a(kind: QueueKind) -> str:
    """``kind`` with its article: "a worker", "an external"."""
    return f"an {kind.value}" if kind.value[0] in "aeiou" else f"a {kind.value}"


def _queue(name: str) -> None:
    """Refuse what cannot name a queue, before a store or a URL sees it."""
    if not is_queue_name(name):
        raise InvalidValueError(
            f"{name!r} is not a queue name: letters, digits, _ and -"
        )


def _lookup(name: str, what: str) -> None:
    """Refuse what cannot name a flow, before a store or a URL sees it.

    A deployed store would refuse NUL with an error of its own, and a URL would
    read a slash or a dot segment as part of the route, where the in-memory
    store would quietly find nothing. Every client is refused alike instead.
    """
    if not is_name(name):
        raise InvalidValueError(f"{name!r} is not a {what}: letters, digits and _")


# The most items a list input of a run with no parent holds, refused when the
# run starts rather than when it reaches a fan-out over it. Such a run is also
# refused when it starts if fan-outs over its list inputs nested in one another
# multiply past MAX_BRANCHES, so lists of 1024 items each cannot make a million
# branches; fan-outs side by side each take a list of 1024. A sub-flow run's
# inputs come from its parent's flow, so they are not held to this: a parent
# run would fail partway through for a list one of its tasks makes. One a
# parent hands on from its caller is held to it already, and the planner holds
# what a sub-flow run fans out over it, or plans in a branch of its parent's
# fan-out over it, to that sub-flow instance's share of its parent's branches.
MAX_LIST_ITEMS = 1024


def check_inputs(
    definition: FlowDefinition,
    inputs: Mapping[str, JsonValue],
    *,
    max_list_items: int | None = MAX_LIST_ITEMS,
) -> None:
    """Raise ``InvalidValueError`` unless ``inputs`` match the flow's declared inputs.

    Inputs are in their JSON form, so a datetime is a ``$datetime`` tag. A list
    input holds ``max_list_items`` items at most, any number if ``None``.
    """
    problems = [
        f"missing input {name!r}" for name in definition.inputs if name not in inputs
    ]
    for name, value in inputs.items():
        declared = definition.inputs.get(name)
        if declared is None:
            problems.append(f"{definition.name} has no input {name!r}")
        elif (
            max_list_items is not None
            and declared in _LIST_ITEMS
            and isinstance(value, list)
            and len(value) > max_list_items
        ):
            problems.append(
                f"input {name!r} has {len(value)} items; "
                f"a list input has at most {max_list_items}"
            )
        elif not _is_of_type(value, declared):
            problems.append(
                f"input {name!r} is not a {declared.value}: "
                + _mismatch(value, declared)
            )
        else:
            try:  # a value of the right type may still be one no store holds
                _values.decode(value, path=f"input {name!r}")
            except InvalidValueError as exc:
                problems.append(str(exc))
    if problems:
        raise InvalidValueError(f"{definition.name}: " + "; ".join(problems))


def _is_of_type(value: JsonValue, declared: InputType) -> bool:
    if declared in _LIST_ITEMS:
        return isinstance(value, list) and _first_bad_item(value, declared) is None
    if declared is InputType.STRING:
        return isinstance(value, str)
    if declared is InputType.BOOLEAN:
        return isinstance(value, bool)
    if declared is InputType.NUMBER:
        return _is_number(value)
    try:
        return isinstance(_values.decode(value), datetime)
    except InvalidValueError:
        return False


def _first_bad_item(items: list[JsonValue], declared: InputType) -> int | None:
    """The index of the first item a list type refuses, or ``None``."""
    fits = _LIST_ITEMS[declared]
    return next((i for i, item in enumerate(items) if not fits(item)), None)


# A value echoed in a refusal, cut short: a list input can be large.
_SHORT = reprlib.Repr()
_SHORT.maxstring = _SHORT.maxother = 40
_SHORT.maxlist = _SHORT.maxdict = 3
_SHORT.maxlevel = 2


def _mismatch(value: JsonValue, declared: InputType) -> str:
    """Why ``value`` is not of the ``declared`` type, in a line of bounded length.

    A list input can hold ``MAX_LIST_ITEMS`` items, a sub-flow run's any number,
    and a value of another type may be a list of any length, so a value is
    never echoed whole: a list of the wrong items names the first of them
    instead.
    """
    if declared in _LIST_ITEMS and isinstance(value, list):
        index = _first_bad_item(value, declared)
        if index is not None:
            return f"item {index} is {_kind(value[index])}"
    return _SHORT.repr(value)


def _kind(value: JsonValue) -> str:
    """What ``value`` is, in the words of the input types."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "a boolean"
    if _is_number(value):
        return "a number"
    if isinstance(value, str):
        return "a string"
    if isinstance(value, list):
        return "a list"
    return "a dict" if _is_dict(value) else "a datetime"


def _is_number(value: JsonValue) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _is_dict(value: JsonValue) -> bool:
    """Whether ``value`` is a JSON object, and not a datetime's tag."""
    return isinstance(value, dict) and set(value) != {_values.DATETIME_TAG}


_LIST_ITEMS: dict[InputType, Callable[[JsonValue], bool]] = {
    InputType.LIST_OF_STRINGS: lambda item: isinstance(item, str),
    InputType.LIST_OF_NUMBERS: _is_number,
    InputType.LIST_OF_DICTS: _is_dict,
}


_S = TypeVar("_S", TaskStep, SubFlowStep)


def _step_at(definition: FlowDefinition, address: Address, kind: type[_S]) -> _S:
    """The step of ``kind`` at ``address``, or ``InvalidValueError``."""
    try:
        step = definition.step(address.step)
    except KeyError:
        step = None
    if not isinstance(step, kind):
        raise InvalidValueError(
            f"{definition.name} has no {kind.__name__} called {address.step!r}"
        )
    around = [container.name for container in definition.enclosing(address.step)]
    if [name for name, _ in address.scope] != around:
        raise InvalidValueError(f"{address} is not where {address.step} is")
    if any(number < 1 for _, number in address.scope):
        # Iterations and indexes count from 1; a lower number would pick a
        # fan-out item from the wrong end, and name an instance that is not.
        raise InvalidValueError(f"{address}: iterations and indexes start at 1")
    return step


def _inputs(
    run: Run,
    definition: FlowDefinition,
    state: RunState,
    step: TaskStep | SubFlowStep,
    address: Address,
) -> dict[str, JsonValue]:
    """A step's fixed params and its params filled in; ``RunStateError`` if not yet.

    Before a task is stored it has no id: ``neorc.task_id`` is filled in with a
    stand-in of the same length, which is all the size check needs.
    """
    filled = _filled_in(
        run, definition, state, address, step.params, task_id=_UNSTORED_TASK_ID
    )
    return {**step.fixed_params, **filled}


def _filled_in(
    run: Run,
    definition: FlowDefinition,
    state: RunState,
    address: Address,
    params: Mapping[str, Reference],
    *,
    task_id: TaskId,
) -> dict[str, JsonValue]:
    """Params with every reference resolved, except ``neorc.attempts``."""
    known: dict[str, JsonValue] = {
        "task_id": str(task_id),
        "flow_run_id": str(run.id),
        "started_by": starter_to(run.started_by),
    }
    values: dict[str, JsonValue] = {}
    for name, reference in params.items():
        if reference.namespace is Namespace.NEORC:
            if reference.name == "attempts":
                continue  # the worker's to fill in
            if reference.name in known:
                values[name] = known[reference.name]
                continue
        resolved = resolve(definition, state, address, reference)
        if resolved is None:
            raise RunStateError(f"{address}: {reference} is not available yet")
        values[name] = resolved.value
    return values


def _delivered(
    task: Task, run: Run, definition: FlowDefinition, state: RunState
) -> TaskDelivery:
    """A task with its inputs filled in, from its run's definition and state."""
    inputs = _filled_in(
        run, definition, state, task.address, task.params, task_id=task.id
    )
    return TaskDelivery(task, {**task.fixed_params, **inputs})


def _encoded_delivery(inputs: Mapping[str, JsonValue]) -> str:
    """Roughly what a worker receives, for the size check: id, attempts, inputs."""
    return _values.dumps_json(
        {"task_id": str(_UNSTORED_TASK_ID), "attempts": 1, "inputs": dict(inputs)}
    )
