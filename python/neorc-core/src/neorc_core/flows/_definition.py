# Copyright 2026 The neorc Authors
# SPDX-License-Identifier: Apache-2.0

"""A flow definition, as neorc holds it once a flow file has been read and checked.

Build one with ``neorc_core.flows.parse_flow`` or the loaders next to it, which
validate as they go; the classes here trust what they are given.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from functools import cached_property

from neorc_core._values import JsonValue

_VERSION = re.compile(r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)")

MAX_VERSION_PART = 2**31 - 1
"""The largest number in a version: what a store's ``integer`` column holds."""

DEFAULT_QUEUE = "default"

_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_QUEUE_NAME = re.compile(r"[A-Za-z0-9_-]+")


def is_name(text: str) -> bool:
    """Whether ``text`` may name a flow, step, input or param: an identifier."""
    return _NAME.fullmatch(text) is not None


def is_queue_name(text: str) -> bool:
    """Whether ``text`` may name a queue: letters, digits, ``_`` and ``-``.

    A queue name travels in a URL path, where a ``/`` or a ``.`` segment would
    be read as part of the route, and names a queue in every store.
    """
    return _QUEUE_NAME.fullmatch(text) is not None


class InputType(StrEnum):
    """The type a flow declares for one of its inputs.

    A list type holds any number of items, none at all too, each of one type:
    ``list[string]``, ``list[number]``, or ``list[dict]``, whose items are JSON
    objects holding any values neorc carries, nested lists and dicts too.
    """

    STRING = "string"
    NUMBER = "number"
    BOOLEAN = "boolean"
    DATETIME = "datetime"
    LIST_OF_STRINGS = "list[string]"
    LIST_OF_NUMBERS = "list[number]"
    LIST_OF_DICTS = "list[dict]"

    @property
    def is_list(self) -> bool:
        """Whether a value of this type is a list."""
        return self in _LIST_TYPES


_LIST_TYPES = frozenset(
    {InputType.LIST_OF_STRINGS, InputType.LIST_OF_NUMBERS, InputType.LIST_OF_DICTS}
)


class Namespace(StrEnum):
    """What a reference points at: the part before the dot."""

    INPUTS = "inputs"
    TASKS = "tasks"
    FLOWS = "flows"
    SWITCHES = "switches"
    NEORC = "neorc"


STEP_NAMESPACES = (Namespace.TASKS, Namespace.FLOWS, Namespace.SWITCHES)
"""The namespaces that name a step of the flow: its result, output or chosen case's."""


NEORC_METADATA = frozenset(
    {
        "task_id",
        "attempts",
        "flow_run_id",
        "started_by",
        "loop_count",
        "index",
        "item",
    }
)
"""What a task can request under ``neorc.``."""


BEFORE = "before"
"""What a reference to the iterations before starts with: ``before.tasks.review``."""


@dataclass(frozen=True, slots=True)
class Reference:
    """A value a step takes from elsewhere: ``tasks.pick_word``, ``inputs.sentence``.

    With ``before``, written ``before.tasks.review``, a step of a loop reads
    the iterations before its own, and waits for nothing of its own iteration.
    See docs/specs/flows.md, "The iterations before".
    """

    namespace: Namespace
    name: str
    before: bool = False

    @classmethod
    def parse(cls, text: str) -> Reference:
        """Read ``namespace.name``, with ``before.`` first or not.

        Raises ``ValueError`` if ``text`` is not one.
        """
        first, dot, rest = text.partition(".")
        before = first == BEFORE and bool(dot)
        namespace, dot, name = (rest if before else text).partition(".")
        if not dot or not name or "." in name:
            raise ValueError(f"{text!r} is not a reference like 'tasks.name'")
        # The iterations before are a step's: an input or metadata has none.
        known = STEP_NAMESPACES if before else tuple(Namespace)
        if namespace not in known:
            start = (
                f"has {namespace!r} after {BEFORE}."
                if before
                else f"starts with {namespace!r}"
            )
            names = ", ".join(n.value for n in known)
            raise ValueError(f"{text!r} {start}, not one of {names}")
        return cls(Namespace(namespace), name, before)

    def __str__(self) -> str:
        start = f"{BEFORE}." if self.before else ""
        return f"{start}{self.namespace.value}.{self.name}"


@dataclass(frozen=True, order=True, slots=True)
class Version:
    """A flow version: ``MAJOR.MINOR.PATCH``, compared numerically.

    Each part is at most ``MAX_VERSION_PART``, so every store holds the same
    versions: ``ValueError`` otherwise.
    """

    major: int
    minor: int
    patch: int

    def __post_init__(self) -> None:
        for part in (self.major, self.minor, self.patch):
            if not 0 <= part <= MAX_VERSION_PART:
                raise ValueError(
                    f"version part {part} is not between 0 and {MAX_VERSION_PART}"
                )

    @classmethod
    def parse(cls, text: str) -> Version:
        """Read ``MAJOR.MINOR.PATCH``; raise ``ValueError`` if it is not one."""
        match = _VERSION.fullmatch(text)
        if match is None:
            raise ValueError(f"{text!r} is not a version like '1.0.0'")
        major, minor, patch = (int(part) for part in match.groups())
        return cls(major, minor, patch)

    def __str__(self) -> str:
        return f"{self.major}.{self.minor}.{self.patch}"


@dataclass(frozen=True, slots=True)
class TaskStep:
    """A task: a handler run by a worker on ``queue``."""

    name: str
    handler: str
    queue: str = DEFAULT_QUEUE
    params: Mapping[str, Reference] = field(default_factory=dict)
    fixed_params: Mapping[str, JsonValue] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class LoopStep:
    """Steps repeated until ``exit_condition``, a task in the body, returns true."""

    name: str
    max_cycles: int
    exit_condition: str
    steps: tuple[Step, ...]


@dataclass(frozen=True, slots=True)
class FanOutStep:
    """Steps run once per index: ``range`` copies, or one per element of ``over``."""

    name: str
    steps: tuple[Step, ...]
    range: int | None = None
    over: Reference | None = None


@dataclass(frozen=True, slots=True)
class SubFlowStep:
    """A run of another flow, always its latest version."""

    name: str
    flow: str
    params: Mapping[str, Reference] = field(default_factory=dict)
    fixed_params: Mapping[str, JsonValue] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Case:
    """One case of a switch: its steps, and the step whose result is its output.

    ``output`` is ``None`` for a case that states it has none, and then the
    switch's output is ``null`` when the case is chosen.
    """

    name: str
    steps: tuple[Step, ...]
    output: Reference | None = None


@dataclass(frozen=True, slots=True)
class SwitchStep:
    """Steps of one case out of several: the one ``on`` names, as a string.

    See docs/specs/switch.md. A switch is no loop or fan-out: the steps of its
    cases are instances in the switch's own iteration and branch.
    """

    name: str
    on: Reference
    cases: tuple[Case, ...]

    def case(self, name: str) -> Case | None:
        """The case called ``name``, or ``None`` if the switch has none."""
        for case in self.cases:
            if case.name == name:
                return case
        return None


@dataclass(frozen=True, slots=True)
class InCase:
    """A case of a switch, as what a step is inside of."""

    switch: SwitchStep
    case: Case

    def __str__(self) -> str:
        return f"case {self.case.name!r} of {self.switch.name}"


Step = TaskStep | LoopStep | FanOutStep | SubFlowStep | SwitchStep
Container = LoopStep | FanOutStep
Around = LoopStep | FanOutStep | InCase
"""What a step can be inside of. Only a ``Container`` adds a level to an address."""


@dataclass(frozen=True)
class FlowDefinition:
    """A flow file, validated."""

    name: str
    version: Version
    inputs: Mapping[str, InputType]
    steps: tuple[Step, ...]
    output: Reference | None = None

    def walk(self) -> Iterator[tuple[Step, tuple[Container, ...]]]:
        """Every step at any depth, with its enclosing loops and fan-outs.

        Enclosing containers come outermost first. Steps come in file order,
        a container before the steps inside it, and a switch before the steps
        of its cases. A switch is not a container: a step of a case has the
        loops and fan-outs its switch has.
        """
        for step, around in _walk(self.steps, ()):
            yield step, _containers(around)

    def step(self, name: str) -> Step:
        """The step called ``name``, at any depth. ``KeyError`` if there is none."""
        return self._index[name][0]

    def enclosing(self, name: str) -> tuple[Container, ...]:
        """The loops and fan-outs around step ``name``, outermost first."""
        return _containers(self._index[name][1])

    def around(self, name: str) -> tuple[Around, ...]:
        """Everything step ``name`` is inside of, outermost first.

        The loops and fan-outs of ``enclosing``, and between them the cases
        the step is in, each with its switch.
        """
        return self._index[name][1]

    def cases_around(self, name: str) -> tuple[InCase, ...]:
        """The cases step ``name`` is inside of, with their switch, outermost first."""
        return tuple(a for a in self._index[name][1] if isinstance(a, InCase))

    def waits_on(self, name: str) -> frozenset[str]:
        """The steps that must finish before step ``name`` can start.

        All of them are siblings of ``name``, in the scope the two share. A step
        referring to one inside a loop or fan-out it is not part of waits for
        that whole container, and one referring to a switch for the switch; a
        loop, fan-out or switch waits for whatever the steps inside it refer to
        outside it, and a switch for what its ``on`` reads. References that
        name no step are left out: validation reports them. So is a
        ``before.`` reference: the iterations before have finished.
        """
        return self._dependencies.get(name, frozenset())

    def tasks(self) -> Iterator[TaskStep]:
        """Every task step, at any depth."""
        for step, _ in self.walk():
            if isinstance(step, TaskStep):
                yield step

    @cached_property
    def _dependencies(self) -> dict[str, frozenset[str]]:
        edges: dict[str, set[str]] = {}
        for consumer, around in self._index.values():
            consumer_chain = [*_holders(around), consumer.name]
            for _, reference in step_references(consumer):
                if reference.namespace not in STEP_NAMESPACES or reference.before:
                    continue
                if reference.name not in self._index:
                    continue
                target_around = self._index[reference.name][1]
                target_chain = [*_holders(target_around), reference.name]
                shared = 0
                while (
                    shared < min(len(consumer_chain), len(target_chain))
                    and consumer_chain[shared] == target_chain[shared]
                ):
                    shared += 1
                if shared in (len(consumer_chain), len(target_chain)):
                    continue  # itself, or containment: validation reports both
                waiting = edges.setdefault(consumer_chain[shared], set())
                waiting.add(target_chain[shared])
        return {name: frozenset(targets) for name, targets in edges.items()}

    @cached_property
    def _index(self) -> dict[str, tuple[Step, tuple[Around, ...]]]:
        return {step.name: (step, around) for step, around in _walk(self.steps, ())}


def step_references(step: Step) -> Iterator[tuple[str, Reference]]:
    """Every reference a step makes to what it waits for, with where in the file.

    A case's ``output`` is not one: it reads a step inside the switch itself.
    """
    if isinstance(step, TaskStep | SubFlowStep):
        for name, reference in step.params.items():
            yield f"{step.name}.params.{name}", reference
    if isinstance(step, FanOutStep) and step.over is not None:
        yield f"{step.name}.fan_out.over", step.over
    if isinstance(step, SwitchStep):
        yield f"{step.name}.switch.on", step.on


def _walk(
    steps: tuple[Step, ...], around: tuple[Around, ...]
) -> Iterator[tuple[Step, tuple[Around, ...]]]:
    for step in steps:
        yield step, around
        if isinstance(step, LoopStep | FanOutStep):
            yield from _walk(step.steps, (*around, step))
        elif isinstance(step, SwitchStep):
            for case in step.cases:
                yield from _walk(case.steps, (*around, InCase(step, case)))


def _containers(around: tuple[Around, ...]) -> tuple[Container, ...]:
    return tuple(a for a in around if not isinstance(a, InCase))


def _holders(around: tuple[Around, ...]) -> list[str]:
    """The step each level of ``around`` belongs to: a loop, a fan-out or a switch."""
    return [a.switch.name if isinstance(a, InCase) else a.name for a in around]
