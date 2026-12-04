# Copyright 2026 The neorc Authors
# SPDX-License-Identifier: Apache-2.0

"""The worker for flows: check its queue's handlers, then take and run tasks.

Handlers are plain functions named by import path, called with a task's inputs
as keyword arguments; they need not import neorc. A handler's return value is
its task's result, and an exception it raises fails its task. A handler that
attaches metadata to its task returns a ``TaskResult`` or raises a
``TaskFailedError``. Only a function defined under the worker's code location
is a handler, whether it is checked by ``prepare`` or first met in a task:
flows may be uploaded after the worker started, and whoever uploads them names
the handlers. A handler may also be an
executable file in the code location's ``executables`` directory, which the worker
runs as a process of its own (``_executables``).

A refused secret ends the worker: ``run`` raises the ``AccessError``, whether
the secret is not accepted or its roles may not do what was asked, rather than
poll again. Refused while a handler runs, by a heartbeat, it ends
the handler too, since without heartbeats the lease lapses and another worker
may take the task: an async handler is cancelled and given a moment to end,
which is when an executable is ended, and a handler in a thread, which cannot be,
is left behind; ``run`` raises without waiting for it.

A worker runs up to ``concurrency`` tasks at once, one by default. It polls for
another task only while it has a free slot, so it never holds a lease on a task
it cannot start. Handlers that are plain functions run in a thread pool of the
worker's own, with a thread for each slot. The event loop's default executor
stays free for asyncio's own work, such as the DNS lookups of the worker's
connections, so a slow handler cannot hold up a heartbeat. A refused secret on
any task ends all of them.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import inspect
import logging
from asyncio import FIRST_COMPLETED
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from neorc_core import _values
from neorc_core._errors import (
    AccessError,
    NeorcError,
    RunStateError,
    TaskFailedError,
)
from neorc_core._handlers import resolve_handler, signature_problems
from neorc_core._runs import TaskDelivery, storable_text
from neorc_core._task import TaskId
from neorc_core._values import JsonValue
from neorc_core.flows import DEFAULT_QUEUE, Namespace, TaskStep
from neorc_core.ports._clients import DEFAULT_LEASE_SECONDS, QueueClient

DEFAULT_POLL_TIMEOUT = 30.0

HEARTBEAT_FRACTION = 1 / 3
"""Heartbeat this far into the lease, so one missed beat does not lose the task."""

MAX_ERROR_LENGTH = 64 * 1024
"""The most of a task's error message that is reported, in characters."""

DEFAULT_CONCURRENCY = 1
"""How many tasks a worker runs at once unless told otherwise."""

HANDLER_THREADS = "neorc-handler"
"""The default name of a worker's handler threads, before their number."""

RETRY_SECONDS = 1.0
"""How long a worker waits after a failed poll before it polls again."""

CANCEL_SECONDS = 5.0
"""How long a cancelled handler has to end before the worker goes on without it."""

_log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class TaskResult:
    """What a handler returns to succeed with ``value`` and attach ``metadata``.

    ``value`` is the task's result, as a bare return value is. ``metadata`` is a
    value too, stored with the task and read back with it, never passed on to
    other tasks.
    """

    value: Any
    metadata: JsonValue = None


class HandlerError(NeorcError):
    """A worker's handlers do not fit its queue's tasks. ``problems`` lists why."""

    def __init__(self, problems: list[str]) -> None:
        self.problems = problems
        super().__init__("handlers do not fit their tasks:\n" + "\n".join(problems))


class Worker:
    """Takes tasks from one queue and runs their handlers.

    Call ``prepare`` before ``run`` or ``run_once``: it checks every handler on
    the queue imports and takes exactly its task's inputs.

    ``run`` keeps up to ``concurrency`` tasks running at once; ``run_once``
    takes and runs one. Plain handlers run in the worker's own threads, one for
    each slot, named after ``thread_name_prefix``. Call ``close`` once the
    worker is done with, to let those threads go.

    An executable running a worker whose handlers run in threads must end its
    process when ``run`` raises ``AccessError``, as ``neorc worker
    start`` does: a handler thread left behind still runs, and the task it
    holds may be taken and run again by another worker once its lease lapses.
    """

    def __init__(
        self,
        client: QueueClient,
        *,
        queue: str = DEFAULT_QUEUE,
        code_location: Path,
        poll_timeout: float = DEFAULT_POLL_TIMEOUT,
        lease_seconds: float = DEFAULT_LEASE_SECONDS,
        concurrency: int = DEFAULT_CONCURRENCY,
        thread_name_prefix: str = HANDLER_THREADS,
    ) -> None:
        if concurrency < 1:
            raise ValueError(f"concurrency must be at least 1, not {concurrency}")
        self._client = client
        self._queue = queue
        self._code_location = code_location
        self._poll_timeout = poll_timeout
        self._lease_seconds = lease_seconds
        self._concurrency = concurrency
        # Threads start as handlers need them, up to one for each slot.
        self._threads = ThreadPoolExecutor(
            max_workers=concurrency, thread_name_prefix=thread_name_prefix
        )
        self._handlers: dict[str, Callable[..., Any]] = {}
        self._stopping = False
        self._polling: asyncio.Task[TaskDelivery | None] | None = None

    @property
    def queue(self) -> str:
        return self._queue

    @property
    def concurrency(self) -> int:
        return self._concurrency

    async def prepare(self) -> None:
        """Pull the queue's task definitions and check every handler against them.

        Raises ``HandlerError`` listing every handler that does not import, or
        whose parameters do not match its task's ``params`` and ``fixed_params``.
        """
        problems: list[str] = []
        for task in await self._client.task_definitions(self._queue):
            try:
                function = self._resolve(task.handler)
            except ValueError as exc:
                problems.append(f"{task.name}: {exc}")
                continue
            problems.extend(
                f"{task.name}: {task.handler} {problem}"
                for problem in signature_problems(function, _input_names(task))
            )
        if problems:
            raise HandlerError(problems)

    def close(self) -> None:
        """Let the handler threads go: idle ones at once, busy ones when done.

        Call it once ``run`` has returned, or raised; the worker runs no plain
        handler after it. It does not wait for a busy thread.
        """
        self._threads.shutdown(wait=False, cancel_futures=True)

    def stop(self) -> None:
        """Finish the tasks in hand, if any, and return; cut an idle poll short."""
        self._stopping = True
        polling = self._polling
        if polling is not None and not polling.done():
            polling.cancel()

    async def run(self) -> None:
        """Take and run tasks until ``stop`` is called, or its secret is refused.

        Up to ``concurrency`` tasks run at once. A stop lets the tasks in hand
        finish. A refused secret on a task in hand cancels the others, gives
        them ``CANCEL_SECONDS`` to end, and is raised: their leases no longer
        beat. Anything else that ends the worker, such as a refused poll, stops
        it polling, lets the tasks in hand finish and report, and is raised
        then. A task whose claim or report fails is logged, and the next poll
        waits ``RETRY_SECONDS``, as a failed poll does.
        """
        _log.info(
            "worker started on queue %r, running up to %d tasks at once",
            self._queue,
            self._concurrency,
        )
        loop = asyncio.get_running_loop()
        running: set[asyncio.Task[None]] = set()
        polling: asyncio.Task[TaskDelivery | None] | None = None
        fatal: BaseException | None = None
        retry_at = 0.0
        try:
            while True:
                if (
                    polling is None
                    and fatal is None
                    and not self._stopping
                    and len(running) < self._concurrency
                ):
                    wait = max(0.0, retry_at - loop.time())
                    polling = asyncio.ensure_future(self._receive(wait))
                    self._polling = polling
                waiting: set[asyncio.Future[Any]] = set(running)
                if polling is not None:
                    waiting.add(polling)
                if not waiting:
                    break
                done, _ = await asyncio.wait(waiting, return_when=FIRST_COMPLETED)
                refused: AccessError | None = None
                if polling is not None and polling in done:
                    received, polling = polling, None
                    self._polling = None
                    error = _failure(received)
                    if error is not None:
                        fatal = fatal or error
                        if running:
                            _log.error(
                                "the worker stops polling, and finishes the "
                                "%d tasks in hand first: %r",
                                len(running),
                                error,
                            )
                    elif not received.cancelled():
                        delivery = received.result()
                        if delivery is not None:
                            running.add(asyncio.create_task(self.execute(delivery)))
                # Every task that ended is looked at, even when one of them
                # ends the worker, so that no failure goes unreported.
                for finished in done & running:
                    running.discard(finished)
                    error = _failure(finished)
                    if isinstance(error, AccessError):
                        refused = refused or error
                    elif isinstance(error, NeorcError):
                        _log.error("a task's claim or report failed", exc_info=error)
                        retry_at = loop.time() + RETRY_SECONDS
                    elif error is not None:
                        fatal = fatal or error
                        _log.error("a task in hand failed", exc_info=error)
                if refused is not None:
                    raise refused
            if fatal is not None:
                raise fatal
        except AccessError as exc:
            _log.error("the manager refused the worker's secret: %s", exc)
            raise
        finally:
            self._polling = None
            if polling is not None:
                polling.cancel()
            for left in running:
                left.cancel()
            if running:
                await asyncio.wait(running, timeout=CANCEL_SECONDS)
                for left in running:
                    error = _failure(left) if left.done() else None
                    if error is not None:
                        _log.error("a cancelled task failed", exc_info=error)
        _log.info("worker stopped")

    async def _receive(self, wait: float = 0.0) -> TaskDelivery | None:
        """The next task, after ``wait`` seconds; ``None`` after a failed poll."""
        if wait > 0:
            await asyncio.sleep(wait)
        try:
            return await self._client.receive_task(
                self._queue,
                timeout=self._poll_timeout,
                lease_seconds=self._lease_seconds,
            )
        except AccessError:
            raise
        except NeorcError:
            _log.exception("the worker's poll failed")
            await asyncio.sleep(RETRY_SECONDS)
            return None

    async def run_once(self) -> TaskDelivery | None:
        """Take and run at most one task; return it, or ``None`` if idle."""
        polling = asyncio.ensure_future(
            self._client.receive_task(
                self._queue,
                timeout=self._poll_timeout,
                lease_seconds=self._lease_seconds,
            )
        )
        self._polling = polling
        try:
            delivery = await polling
        except asyncio.CancelledError:
            if self._stopping:
                return None
            raise
        finally:
            self._polling = None
        if delivery is None:
            return None
        await self.execute(delivery)
        return delivery

    async def execute(self, delivery: TaskDelivery) -> None:
        """Claim the task, call the handler, report its result or failure.

        A task whose run is no longer active is dropped without running it.
        """
        task = delivery.task
        try:
            await self._client.claim_task(task.id)
        except RunStateError:
            _log.info("dropping task %s: its run is no longer active", task.id)
            return

        heartbeat = asyncio.create_task(self._heartbeat(task.id))
        work = asyncio.create_task(self._call(delivery))
        cut_short = False
        try:
            await asyncio.wait({work, heartbeat}, return_when=FIRST_COMPLETED)
        finally:
            heartbeat.cancel()
            if not work.done():
                # A refused heartbeat, or this task cancelled from outside, as
                # when another task's secret was refused: the lease will lapse,
                # so the handler must not go on holding the task. It is
                # cancelled once, and given one moment to end: the process may
                # exit right after, and an executable still running would
                # outlive it. A handler in a thread ends here at once, left
                # behind.
                cut_short = True
                work.cancel()
                await asyncio.wait({work}, timeout=CANCEL_SECONDS)
        if cut_short:
            # A heartbeat ends only when the secret was refused.
            heartbeat.result()
            raise AssertionError("unreachable: a heartbeat ended unrefused")
        # Let the lease lapse on a cancellation: the task belongs to
        # whoever takes it next.
        result, error, metadata = work.result()
        if error is not None:
            # A message, not a value: what no store or transport could carry
            # is replaced, as the stores do, and a huge one is cut short,
            # rather than have the report refused on every lease.
            error = storable_text(error)[:MAX_ERROR_LENGTH]
        await self._client.report_finished(
            task.id, result=result, error=error, metadata=metadata
        )

    async def _call(
        self, delivery: TaskDelivery
    ) -> tuple[JsonValue, str | None, JsonValue]:
        """The handler's result and metadata in their JSON form, or why it failed.

        Whatever the handler raises is caught here, ``SystemExit`` included,
        which a task would otherwise hand to the event loop; a cancellation
        alone goes through. A ``TaskFailedError`` fails the task with its
        message and its metadata; anything else with its name and message.
        """
        task = delivery.task
        try:
            function = self._resolve(task.handler)
            # Values already accepted, and collected into lists by the loops
            # and fan-outs between: the depth rule for new values is not theirs.
            arguments = _values.decode(
                dict(delivery.inputs), limit=_values.MAX_JSON_DEPTH
            )
            for name, reference in task.params.items():
                if (
                    reference.namespace is Namespace.NEORC
                    and reference.name == "attempts"
                ):
                    arguments[name] = task.attempts
            if inspect.iscoroutinefunction(function):
                value = await function(**arguments)
            else:
                value = await self._in_thread(function, arguments)
        except asyncio.CancelledError:
            raise
        except TaskFailedError as exc:
            _log.warning("task %s failed: %s", task.id, exc.message)
            return _with_metadata(None, str(exc.message), exc.metadata)
        except BaseException as exc:  # SystemExit from a handler fails its task too
            _log.exception("task %s failed", task.id)
            return None, f"{type(exc).__name__}: {exc}", None
        metadata: JsonValue = None
        if isinstance(value, TaskResult):
            value, metadata = value.value, value.metadata
        try:
            # A result too deep or too big is one the manager would fail the
            # task for; but a transport would refuse the report before the
            # manager could, and the task would run again on every lease. So
            # it is failed here, once.
            result = _encoded(value)
        except (ValueError, TypeError, RecursionError) as exc:
            # InvalidValueError is a ValueError; the rest is whatever writing
            # the result as JSON refused.
            return None, f"invalid result: {type(exc).__name__}: {exc}", None
        return _with_metadata(result, None, metadata)

    async def _in_thread(
        self, function: Callable[..., Any], arguments: dict[str, Any]
    ) -> Any:
        """Call a plain handler in the worker's own threads, as ``to_thread`` would.

        Not ``to_thread``: the loop's default executor is shared with asyncio,
        which resolves host names there, and handlers filling it would hold up
        the heartbeats that keep their leases.
        """
        call = functools.partial(contextvars.copy_context().run, function, **arguments)
        return await asyncio.get_running_loop().run_in_executor(self._threads, call)

    def _resolve(self, handler: str) -> Callable[..., Any]:
        """The handler's function, kept once found under the code location."""
        function = self._handlers.get(handler)
        if function is None:
            function = resolve_handler(handler, self._code_location)
            self._handlers[handler] = function
        return function

    async def _heartbeat(self, task_id: TaskId) -> None:
        """Keep the lease until cancelled; end only by raising a refused secret."""
        while True:
            await asyncio.sleep(self._lease_seconds * HEARTBEAT_FRACTION)
            try:
                await self._client.extend_lease(
                    task_id, lease_seconds=self._lease_seconds
                )
            except AccessError:
                raise
            except Exception:
                # Keep beating: one failed call should not cost the task.
                _log.warning("heartbeat for task %s failed", task_id, exc_info=True)


def _encoded(value: Any) -> JsonValue:
    """``value`` in its JSON form, checked as a report would carry it."""
    encoded = _values.encode(value)
    _values.ensure_fits(_values.dumps_json(encoded))
    return encoded


def _with_metadata(
    result: JsonValue, error: str | None, metadata: Any
) -> tuple[JsonValue, str | None, JsonValue]:
    """A report with ``metadata`` in its JSON form.

    Metadata that cannot be carried fails the task, as a result that cannot
    does; a failure keeps its own error, and the reason follows it.
    """
    if metadata is None:
        return result, error, None
    try:
        return result, error, _encoded(metadata)
    except (ValueError, TypeError, RecursionError) as exc:
        reason = f"invalid metadata: {type(exc).__name__}: {exc}"
        return None, reason if error is None else f"{error}\n{reason}", None


def _input_names(task: TaskStep) -> set[str]:
    return set(task.params) | set(task.fixed_params)


def _failure(finished: asyncio.Future[Any]) -> BaseException | None:
    """What a finished task raised, if anything; a cancellation is nothing."""
    return None if finished.cancelled() else finished.exception()
