# Copyright 2026 The neorc Authors
# SPDX-License-Identifier: Apache-2.0

"""Flow versions, runs, their tasks and events, and the rules every store applies.

The dataclasses are what a store keeps. The functions are the decisions a store
makes inside one atomic operation — whether an upload is stored, what a run's
state is — kept here so every store makes them the same way.
"""

from __future__ import annotations

import json
import random
import re
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import StrEnum

from neorc_core._errors import (
    FlowDefinitionError,
    FlowVersionError,
    InvalidValueError,
    RunStateError,
    TaskStateError,
)
from neorc_core._task import TaskId, TaskStatus
from neorc_core._values import NUL, JsonValue
from neorc_core.flows import (
    DEFAULT_RETRY_POLICY,
    Address,
    FlowDefinition,
    Outcome,
    Reference,
    RetryPolicy,
    RunState,
    StepResult,
    Version,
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
    """What started a run: a person, or a program that calls as itself."""

    USER = "user"
    SERVICE = "service"


MAX_STARTER_TEXT = 200
"""The longest id or name of a starter, in characters."""


@dataclass(frozen=True, slots=True)
class RunStarter:
    """Who started a run, as the host that took the start names them.

    The host finds who is asking and hands the manager this plain value.
    ``id`` is the host's id of the person or the service. ``name`` is what a
    page shows: a person's name, or the calling program's name. It holds no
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


MAX_TAGS = 16
"""The most tags a run has."""

MAX_TAG_TEXT = 100
"""The longest tag, in characters."""

_TAG = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]*")
"""A tag: letters, digits, ``_``, ``.``, ``:``, ``/`` and ``-``, from a letter
or a digit. ``project:web`` and ``team/payments`` are tags."""


def is_tag(text: object) -> bool:
    """Whether ``text`` can be a run's tag."""
    return (
        isinstance(text, str)
        and len(text) <= MAX_TAG_TEXT
        and _TAG.fullmatch(text) is not None
    )


def check_tags(tags: Iterable[str]) -> tuple[str, ...]:
    """A run's tags as every store keeps them: each once, in sorted order.

    Raises ``InvalidValueError`` for what is not a tag, and for more than
    ``MAX_TAGS`` of them.
    """
    if isinstance(tags, str):
        raise InvalidValueError(f"tags are a list of tags, not the text {tags!r}")
    listed = list(tags)
    for tag in listed:
        if not is_tag(tag):
            raise InvalidValueError(
                f"{tag!r} is not a tag: at most {MAX_TAG_TEXT} letters, digits, "
                "_ . : / and -, from a letter or a digit"
            )
    unique = tuple(sorted(set(listed)))
    if len(unique) > MAX_TAGS:
        raise InvalidValueError(f"a run has at most {MAX_TAGS} tags, not {len(unique)}")
    return unique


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
    tags: tuple[str, ...] = ()
    """The labels the run's tree was started with, such as ``project:web``:
    each once, in sorted order. A listing keeps the runs with given tags. A
    sub-flow run has its parent's."""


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
    """How many times a worker received the task, retries and lapsed leases
    included. A retry by hand does not start it over."""
    lease_expires_at: datetime | None = None
    result: JsonValue = None
    """The handler's return value, in its JSON form, once the task succeeded."""
    error: str | None = None
    """Why the task failed; while it waits for a retry, why the attempt before
    did."""
    created_at: datetime | None = None
    """When the store published the task. Every store sets it."""
    started_at: datetime | None = None
    """When a worker first began executing it."""
    finished_at: datetime | None = None
    """When it succeeded or failed."""
    retry_policy: RetryPolicy = DEFAULT_RETRY_POLICY
    """How its step says a failed attempt is retried, kept from when it was
    published."""
    retries: int = 0
    """How many retries its failed attempts have used, of ``retry_policy``'s
    limit. A retry by hand starts it over from 0."""
    retry_at: datetime | None = None
    """While the task is pending for a retry, when it may be received again."""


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
    """What happened to a run, for the scheduler to act on.

    ``TASK_RETRYING``: an attempt of a task of the run failed, and the task
    waits for a retry; there is nothing to plan. ``RUN_RETRIED``: a failed run
    is active again, its failed tasks retried by hand.
    """

    RUN_STARTED = "run_started"
    TASK_FINISHED = "task_finished"
    RUN_FINISHED = "run_finished"
    TASK_RETRYING = "task_retrying"
    RUN_RETRIED = "run_retried"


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


def retry_delay(task: Task, run: Run, *, jitter: float | None = None) -> float | None:
    """The seconds a failed attempt of ``task`` waits for its retry; ``None`` for none.

    ``None`` when the task's retries are used up, and when ``run`` is no longer
    active, since nothing of it runs again then. Otherwise the backoff of the
    task's policy before its next retry, with ``jitter`` picked at random
    unless given. Every store decides with this, inside the operation that
    records the failure.
    """
    if run.status is not RunStatus.ACTIVE:
        return None
    if task.retries >= task.retry_policy.limit:
        return None
    if jitter is None:
        jitter = random.random()
    return task.retry_policy.backoff(task.retries + 1, jitter)


def check_retry(root: Run, tree: Iterable[Run], latest: Mapping[str, Version]) -> None:
    """Raise unless the run tree of ``root`` may be retried by hand.

    Only a failed tree is retried: ``RunStateError`` for one active, succeeded
    or cancelled. Every failed run of ``tree`` becomes active again, so each
    must still be on its flow's latest version, as an active run is:
    ``FlowVersionError`` names the one that is not. ``latest`` holds the
    latest version of each flow of the tree.
    """
    if root.status is not RunStatus.FAILED:
        raise RunStateError(
            f"run {root.id} is {root.status.value}: only a failed run is retried"
        )
    for run in tree:
        if run.status is RunStatus.FAILED and latest.get(run.flow) != run.version:
            raise FlowVersionError(
                f"run {run.id} is on {run.flow} {run.version}, and "
                f"{run.flow} {latest.get(run.flow)} was uploaded since: "
                "start a new run instead"
            )


def retried_by_hand(task: Task) -> Task:
    """A failed task retried by hand: pending as a new task is, its retries anew.

    Its attempts keep counting, and it keeps when it first started.
    """
    if task.status is not TaskStatus.FAILED:
        raise TaskStateError(f"a {task.status.value} task is not retried by hand")
    return replace(
        task,
        status=TaskStatus.PENDING,
        lease_expires_at=None,
        result=None,
        error=None,
        finished_at=None,
        retries=0,
        retry_at=None,
    )
