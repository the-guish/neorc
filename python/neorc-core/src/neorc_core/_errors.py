# Copyright 2026 The neorc Authors
# SPDX-License-Identifier: Apache-2.0

"""The exceptions neorc raises. Adapters translate their own failures to these."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from neorc_core._values import JsonValue


class NeorcError(Exception):
    """Base class for every error raised by neorc."""


class TaskNotFoundError(NeorcError):
    """No task exists with the given id."""


class TaskStateError(NeorcError):
    """A task was asked to make a transition its current status does not allow."""


class TaskFailedError(NeorcError):
    """Raised by a handler to fail its task with ``message`` and ``metadata``.

    The task's error is ``message`` as it is, with no exception name before it.
    ``metadata`` is a value, as a result is, stored with the task: what the
    handler spent before it failed, for example.
    """

    def __init__(self, message: str, *, metadata: JsonValue = None) -> None:
        self.message = message
        self.metadata = metadata
        super().__init__(message)


class ManagerUnavailableError(NeorcError):
    """The manager service could not be reached, or answered with an error."""


class InvalidValueError(NeorcError, ValueError):
    """A value cannot travel between tasks: a type, key or datetime neorc rejects."""


class PayloadTooLargeError(InvalidValueError):
    """An encoded payload is over the size limit."""


class FlowDefinitionError(NeorcError):
    """A flow definition is invalid. ``problems`` lists every problem found."""

    def __init__(self, problems: list[str]) -> None:
        self.problems = problems
        super().__init__("invalid flow definition:\n" + "\n".join(problems))


class ResolutionError(NeorcError):
    """A reference cannot be resolved: a fan-out's ``over`` value is not a list."""


class FlowNotFoundError(NeorcError):
    """No flow, or no version of a flow, exists with the given name."""


class FlowVersionError(NeorcError, ValueError):
    """An upload breaks the version rules, or a run names a version not the latest."""


class RunNotFoundError(NeorcError):
    """No run exists with the given id."""


class QueueKindError(NeorcError):
    """A queue is declared already, with another kind than the one asked."""


class RunStateError(NeorcError):
    """A run cannot take the request: it is no longer active, or already finished."""


class AccessError(NeorcError):
    """The manager will not take a request from whoever sent it.

    A client that gets one stops rather than retry: asking again changes
    nothing until the credential does.
    """


class AuthenticationError(AccessError):
    """A request carries no credential, or one that is not accepted."""


class PermissionDeniedError(AccessError):
    """Whoever sent a request is known, and their roles may not do what it asks."""


class CrossSiteRequestError(NeorcError):
    """A write a browser sent on behalf of a page on another site."""
