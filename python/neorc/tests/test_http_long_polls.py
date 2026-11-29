# Copyright 2026 The neorc Authors
# SPDX-License-Identifier: Apache-2.0

"""The manager's long polls on a real server, as ``neorc.manager.Server`` runs it.

A long poll ends when its client leaves, and when the backend stops: a server
waits for a handler in progress before it stops, up to its grace. Each poll
here could wait a minute. The events and a worker's receive are the manager's
two long polls.
"""

from __future__ import annotations

import asyncio
import socket
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from typing import Any

import pytest
import uvicorn
from conftest import SCHEDULER, secret_of, worker
from conftest import served as served_app

from neorc.http import HttpManagerClient, HttpQueueClient
from neorc.manager import Server
from neorc_core import Manager, QueueKind
from neorc_core.local import MemoryStore, MemoryTaskNotifier
from neorc_core.ports import Subscription, TaskNotifier

WAIT = 60.0
"""How long each long poll may wait: far past what a test takes."""


class Watched(TaskNotifier):
    """The memory notifier, which says when a waiter subscribes and when it leaves.

    A test awaits these instead of sleeping. Every call goes to the memory
    notifier the manager runs on.
    """

    def __init__(self) -> None:
        self._notifier = MemoryTaskNotifier()
        self.waiting = asyncio.Event()
        self.left = asyncio.Event()

    async def notify(self) -> None:
        await self._notifier.notify()

    def subscribe(self) -> AbstractAsyncContextManager[Subscription]:
        return self._subscribed()

    @asynccontextmanager
    async def _subscribed(self) -> AsyncIterator[Subscription]:
        async with self._notifier.subscribe() as subscription:
            self.waiting.set()
            try:
                yield subscription
            finally:
                self.left.set()


@dataclass
class Backend:
    """A manager served on a loopback socket, and the stop of its server."""

    address: str
    events: Watched
    tasks: Watched
    server: Server


@pytest.fixture
async def backend() -> AsyncIterator[tuple[Backend, asyncio.Task[None]]]:
    events, tasks = Watched(), Watched()
    manager = Manager(
        MemoryStore(queues={"default": QueueKind.WORKER}), tasks=tasks, events=events
    )
    listening = socket.socket()
    listening.bind(("127.0.0.1", 0))
    address = f"http://127.0.0.1:{listening.getsockname()[1]}"
    app = served_app(manager, public_url=address, long_poll_timeout=WAIT)
    config = uvicorn.Config(app, log_level="warning", timeout_graceful_shutdown=10)
    server = Server(config, app)
    backend = Backend(address, events, tasks, server)
    serving = asyncio.create_task(server.serve(sockets=[listening]))
    async with asyncio.timeout(20):
        while not server.started:
            await asyncio.sleep(0.05)
    try:
        yield backend, serving
    finally:
        server.should_exit = True
        await serving
        listening.close()


Poll = Callable[[Backend], Coroutine[Any, Any, object]]


async def _events(backend: Backend) -> object:
    async with HttpManagerClient(
        backend.address, token=secret_of(SCHEDULER), poll_timeout=WAIT
    ) as client:
        return await client.wait_for_events(0, timeout=WAIT)


async def _receive(backend: Backend) -> object:
    async with HttpQueueClient(
        backend.address, token=secret_of(worker("default")), poll_timeout=WAIT
    ) as client:
        return await client.receive_task("default", timeout=WAIT)


POLLS = [
    pytest.param(_events, "events", [], id="events"),
    pytest.param(_receive, "tasks", None, id="a worker's receive"),
]


@pytest.mark.parametrize(("poll", "notifier", "nothing"), POLLS)
async def test_a_long_poll_ends_when_its_client_leaves(
    backend: tuple[Backend, asyncio.Task[None]],
    poll: Poll,
    notifier: str,
    nothing: object,
) -> None:
    served, _ = backend
    watched: Watched = getattr(served, notifier)
    client = asyncio.create_task(poll(served))
    async with asyncio.timeout(10):
        await watched.waiting.wait()

    client.cancel()  # closes the connection mid-poll
    loop = asyncio.get_running_loop()
    begun = loop.time()
    async with asyncio.timeout(5):
        await watched.left.wait()

    assert loop.time() - begun < 1


@pytest.mark.parametrize(("poll", "notifier", "nothing"), POLLS)
async def test_a_backend_with_a_waiting_client_stops_at_once(
    backend: tuple[Backend, asyncio.Task[None]],
    poll: Poll,
    notifier: str,
    nothing: object,
) -> None:
    served, server = backend
    watched: Watched = getattr(served, notifier)
    client = asyncio.create_task(poll(served))
    async with asyncio.timeout(10):
        await watched.waiting.wait()

    loop = asyncio.get_running_loop()
    begun = loop.time()
    served.server.should_exit = True
    async with asyncio.timeout(8):  # under the server's grace of 10 s
        await server

    # The client stayed until the stop, and heard "nothing yet".
    assert loop.time() - begun < 2
    assert await client == nothing
