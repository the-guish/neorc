# Copyright 2026 The neorc Authors
# SPDX-License-Identifier: Apache-2.0

"""Flow versions, runs, their tasks and events, and the rules every store applies.

The dataclasses are what a store keeps. The functions are the decisions a store
makes inside one atomic operation — whether an upload is stored, what a run's
state is — kept here so every store makes them the same way.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum

from neorc_core._errors import (
    FlowDefinitionError,
    FlowVersionError,
    InvalidValueError,
    RunStateError,
)
from neorc_core._task import LEASED_STATUSES, TaskId, TaskStatus
from neorc_core._values import NUL, JsonValue
from neorc_core.flows import (
    Address,
    FlowDefinition,
    Outcome,
    Reference,
    RunState,
    StepResult,
    Version,
    retry_delay_after,
    validate_flow_set,
)

RunId = uuid.UUID


class RunStatus(StrEnum):
    """Where a run is. A run starts ``ACTIVE`` and ends in one of the others."""

    ACTIVE = "active"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass(frozen=True, slots=True)
class StoredFlow:
    """One version of a flow: its definition, and the structure it was uploaded as."""

    definition: FlowDefinition
    content: JsonValue

    @property
    def name(self) -> str:
        return self.definition.name

    @property
    def version(self) -> Version:
        return self.definition.version


class StarterKind(StrEnum):
    """What started a run: a person, or a program with a token of its own."""

    USER = "user"
    SERVICE = "service"


MAX_STARTER_TEXT = 200
"""The longest id or name of a starter, in characters."""


@dataclass(frozen=True, slots=True)
class RunStarter:
    """Who started a run, as the host that took the start names them.

    The host finds who is asking and hands the manager this plain value.
    ``id`` is the host's id of the person or the service. ``name`` is what a
    page shows: a person's name, or a service token's name. It holds no
    secret and no email.
    """

    kind: StarterKind
    id: str
    name: str | None = None

    def __post_init__(self) -> None:
        texts = {"id": self.id, "name": self.name or ""}
        if not self.id:
            raise InvalidValueError("a starter has an id")
        for what, text in texts.items():
            if len(text) > MAX_STARTER_TEXT:
                raise InvalidValueError(
                    f"a starter's {what} is at most {MAX_STARTER_TEXT} characters"
                )
            if text != storable_text(text):
                raise InvalidValueError(f"a starter's {what} holds what no store can")


@dataclass(frozen=True, slots=True)
class Run:
    """One execution of a flow version, top-level or a sub-flow of another run."""

    id: RunId
    flow: str
    version: Version
    inputs: Mapping[str, JsonValue]
    status: RunStatus
    root_id: RunId
    """The top-level run of this run's tree; its own id for a top-level run."""
    parent_id: RunId | None = None
    parent_address: Address | None = None
    """The sub-flow step instance, in the parent run, that this run is."""
    output: JsonValue = None
    """The flow's output, once the run succeeded with one."""
    reason: str | None = None
    """Why the run failed or was cancelled."""
    created_at: datetime | None = None
    """When the store started the run. Stores set it; a run built by hand may not."""
    finished_at: datetime | None = None
    """When the run left ``ACTIVE``, whatever the status it ended in."""
    started_by: RunStarter | None = None
    """Who started the run's tree; ``None`` for a run started in process, by
    no one a host named. A sub-flow run has its parent's."""


@dataclass(frozen=True, slots=True)
class Task:
    """A task published into a run, its inputs still references."""

    id: TaskId
    run_id: RunId
    address: Address
    queue: str
    handler: str
    params: Mapping[str, Reference] = field(default_factory=dict)
    fixed_params: Mapping[str, JsonValue] = field(default_factory=dict)
    status: TaskStatus = TaskStatus.PENDING
    attempts: int = 0
    max_attempts: int = 1
    """How many times the task may run when its attempts fail: its flow's ``retry``."""
    retry_delay: float = 0.0
    """The wait before the second attempt, in seconds; it doubles after each."""
    retry_at: datetime | None = None
    """When a pending task whose last attempt failed may be received again."""
    lease_expires_at: datetime | None = None
    result: JsonValue = None
    """The handler's return value, in its JSON form, once the task succeeded."""
    error: str | None = None
    """Why the task failed; while it waits to be retried, why its last attempt did."""
    created_at: datetime | None = None
    """When the store published the task. Every store sets it."""
    started_at: datetime | None = None
    """When a worker first began executing it."""
    finished_at: datetime | None = None
    """When it succeeded or failed."""


@dataclass(frozen=True, slots=True)
class TaskDelivery:
    """A received task, with the inputs its handler is called with.

    ``inputs`` holds every param and fixed param in its JSON form, references
    filled in, except ``neorc.attempts``: the worker fills that in from the
    queue backend.
    """

    task: Task
    inputs: Mapping[str, JsonValue]


@dataclass(frozen=True, slots=True)
class QueueTask:
    """A task as a queue lists it: with the flow and version of its run."""

    task: Task
    flow: str
    version: Version


def last_change(task: Task) -> datetime | None:
    """When a task last changed: it was published, started or finished."""
    times = [t for t in (task.created_at, task.started_at, task.finished_at) if t]
    return max(times) if times else None


class EventKind(StrEnum):
    """What happened to a run, for the scheduler to act on."""

    RUN_STARTED = "run_started"
    TASK_FINISHED = "task_finished"
    RUN_FINISHED = "run_finished"


@dataclass(frozen=True, slots=True)
class Event:
    """Something the scheduler needs to look at a run for.

    ``sequence`` orders events and increases with every event a store appends.
    """

    sequence: int
    run_id: RunId
    kind: EventKind


def sub_run_id_for(parent_id: RunId, address: Address) -> RunId:
    """The id of the sub-flow run at ``address`` in a parent run."""
    return uuid.uuid5(parent_id, f"run:{address}")


def check_upload(
    stored: Iterable[StoredFlow], definition: FlowDefinition, content: JsonValue
) -> bool:
    """Whether an upload is a new version to store, given the flow's stored versions.

    ``False`` for a version already stored with identical content: nothing to do.
    Raises ``FlowVersionError`` for changed content on a stored version, and for
    a version lower than the highest stored one.
    """
    versions = {flow.version: flow for flow in stored}
    same = versions.get(definition.version)
    if same is not None:
        if canonical_content(same.content) == canonical_content(content):
            return False
        raise FlowVersionError(
            f"{definition.name} {definition.version} is already stored with "
            "different content: changed content needs a new version"
        )
    if versions and definition.version < max(versions):
        raise FlowVersionError(
            f"{definition.name} {definition.version} is lower than the stored "
            f"{max(versions)}: versions only move forward"
        )
    return True


def canonical_content(content: JsonValue) -> str:
    """A flow's content as JSON text that is the same exactly when the structures are.

    Keys sorted, no insignificant whitespace: how an upload is compared with a
    stored version, and how a deployed store keeps it. Python's ``==`` holds
    ``1``, ``1.0`` and ``True`` equal; JSON does not.
    """
    return json.dumps(content, sort_keys=True, separators=(",", ":"))


def storable_text(text: str) -> str:
    """``text`` with what no store can hold replaced, so its ``text`` column can.

    For task errors and run reasons, which are messages, not values: a handler's
    exception text may hold anything, and dropping the message would be worse
    than changing a character of it. NUL and lone surrogates become U+FFFD.
    """
    return _SURROGATE.sub("�", text.replace(NUL, "�"))


_SURROGATE = re.compile("[\ud800-\udfff]")
"""A lone surrogate: what a str may hold that UTF-8 cannot encode."""


def check_uploads(
    stored: Mapping[str, Iterable[StoredFlow]], uploads: Sequence[StoredFlow]
) -> list[bool]:
    """Which uploads, deployed together, are new versions to store.

    ``stored`` holds every stored version, by flow name. Each upload must pass
    ``check_upload``; then the flows that will be latest once the new versions
    are stored must be valid as a set, so no sub-flow call is left pointing at a
    flow or an input that is not there. Raises ``FlowVersionError`` or
    ``FlowDefinitionError``, and then nothing may be stored.
    """
    results = [
        check_upload(stored.get(upload.name, ()), upload.definition, upload.content)
        for upload in uploads
    ]
    latest: dict[str, FlowDefinition] = {}
    for name, versions in stored.items():
        highest = max(versions, key=lambda flow: flow.version, default=None)
        if highest is not None:
            latest[name] = highest.definition
    for upload, is_new in zip(uploads, results, strict=True):
        if is_new:
            latest[upload.name] = upload.definition
    names = [upload.name for upload in uploads]
    repeated = sorted({name for name in names if names.count(name) > 1})
    if repeated:
        raise FlowDefinitionError(
            [f"flow {name!r} is uploaded more than once" for name in repeated]
        )
    validate_flow_set(latest.values())
    return results


def retry_at(task: Task, run: Run, now: datetime) -> datetime | None:
    """When a task whose attempt just failed runs again; ``None`` if it fails for good.

    A task runs again while it has attempts left and its run is active. Every
    receive counts an attempt, a lapsed lease's too, so a task that keeps
    losing its worker uses its attempts up as one that keeps failing does.
    """
    if run.status is not RunStatus.ACTIVE or task.attempts >= task.max_attempts:
        return None
    return now + timedelta(seconds=retry_delay_after(task.retry_delay, task.attempts))


def is_receivable(task: Task, now: datetime) -> bool:
    """Whether a worker may receive ``task`` at ``now``.

    A pending task may, once its retry is due; a leased one may once its
    lease lapsed.
    """
    if task.status is TaskStatus.PENDING:
        return task.retry_at is None or task.retry_at <= now
    return (
        task.status in LEASED_STATUSES
        and task.lease_expires_at is not None
        and task.lease_expires_at <= now
    )


def ensure_active(run: Run) -> None:
    """Raise ``RunStateError`` unless ``run`` is active."""
    if run.status is not RunStatus.ACTIVE:
        raise RunStateError(f"run {run.id} is {run.status.value}, no longer active")


def run_state_of(run: Run, tasks: Iterable[Task], sub_runs: Iterable[Run]) -> RunState:
    """A run's state, from its tasks and the sub-flow runs it started."""
    steps: dict[Address, StepResult] = {}
    for task in tasks:
        if task.status is TaskStatus.SUCCEEDED:
            steps[task.address] = StepResult(Outcome.SUCCEEDED, task.result)
        elif task.status is TaskStatus.FAILED:
            steps[task.address] = StepResult(Outcome.FAILED)
        else:
            steps[task.address] = StepResult(Outcome.RUNNING)
    for sub_run in sub_runs:
        assert sub_run.parent_address is not None
        if sub_run.status is RunStatus.SUCCEEDED:
            steps[sub_run.parent_address] = StepResult(
                Outcome.SUCCEEDED, sub_run.output
            )
        elif sub_run.status is RunStatus.ACTIVE:
            steps[sub_run.parent_address] = StepResult(Outcome.RUNNING)
        else:
            steps[sub_run.parent_address] = StepResult(Outcome.FAILED)
    return RunState(run.inputs, steps)
