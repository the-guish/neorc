# Copyright 2026 The neorc Authors
# SPDX-License-Identifier: Apache-2.0

"""Declaring queues.

A queue is declared with its kind (see ``neorc_core._queues``). Who may work
on a queue is the policy's, in the ``neorc`` application. The manager serves
no worker from an external queue, whatever the policy says.
"""

from __future__ import annotations

from neorc_core._errors import InvalidValueError
from neorc_core._queues import Queue, QueueKind
from neorc_core.flows._definition import is_queue_name
from neorc_core.ports._store import Store


class QueueDeclarations:
    """The declared queues, on a store."""

    def __init__(self, store: Store) -> None:
        self._store = store

    async def declare(self, name: str, kind: QueueKind) -> None:
        """Declare ``name`` a queue of ``kind``, whatever it was declared before.

        Raises ``InvalidValueError`` for a name that is not a queue's.
        """
        if not is_queue_name(name):
            raise InvalidValueError(
                f"{name!r} is not a queue name: letters, digits, _ and -"
            )
        await self._store.declare_queue(name, kind)

    async def queues(self) -> list[Queue]:
        """Every declared queue, by name."""
        return await self._store.queues()
