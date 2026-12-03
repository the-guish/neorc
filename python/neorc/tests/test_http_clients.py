# Copyright 2026 The neorc Authors
# SPDX-License-Identifier: Apache-2.0

"""The HTTP clients against the real application, over an ASGI transport.

Both clients are held to the client contracts, on the memory store, with the
manager's routes in between, on oneberth-access: no server, no port,
but the same routing, sign-in checks, serialisation and status codes a
deployment meets. The tests here cover what
only HTTP adds: an unreachable manager, an answer that is not the manager's,
and the manager's long-poll deadline.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator

import httpx
import pytest
from conftest import (
    CI,
    role_tokens_transport,
    running,
    secret_of,
    served,
    worker,
)
from fastapi import FastAPI

from neorc.http import HttpManagerClient, HttpQueueClient
from neorc_core import (
    AuthenticationError,
    FlowDefinitionError,
    InvalidValueError,
    Manager,
    ManagerClient,
    ManagerUnavailableError,
    PermissionDeniedError,
    QueueClient,
    QueueKind,
    StoredFlow,
)
from neorc_core._values import JsonValue
from neorc_core.flows import parse_flow
from neorc_core.local import MemoryStore, MemoryTaskNotifier
from neorc_core.testing.contracts import (
    ManagerClientContract,
    QueueClientContract,
)

ADDRESS = "127.0.0.1:8000"
"""The backend's address a client is given; the API is under /neorc/ there."""


@pytest.fixture
async def app(manager: Manager) -> AsyncIterator[FastAPI]:
    """The manager's application, started."""
    async with running(served(manager)) as started:
        yield started


@pytest.fixture
def transport(app: FastAPI, manager: Manager) -> httpx.AsyncBaseTransport:
    """The application, each request sent as a caller that may make it."""
    return role_tokens_transport(app, manager)


@pytest.fixture
async def manager_client(
    transport: httpx.AsyncBaseTransport,
) -> AsyncIterator[HttpManagerClient]:
    async with HttpManagerClient(ADDRESS, transport=transport) as client:
        yield client


@pytest.fixture
async def queue_client(
    transport: httpx.AsyncBaseTransport,
) -> AsyncIterator[HttpQueueClient]:
    async with HttpQueueClient(ADDRESS, transport=transport) as client:
        yield client


class TestHttpManagerClient(ManagerClientContract):
    @pytest.fixture
    def manager_client(self, manager_client: HttpManagerClient) -> ManagerClient:
        return manager_client

    @pytest.fixture
    def queue_client(self, queue_client: HttpQueueClient) -> QueueClient:
        return queue_client


class TestHttpQueueClient(QueueClientContract):
    @pytest.fixture
    def manager_client(self, manager_client: HttpManagerClient) -> ManagerClient:
        return manager_client

    @pytest.fixture
    def queue_client(self, queue_client: HttpQueueClient) -> QueueClient:
        return queue_client


OVER_A_STRING: JsonValue = {
    "name": "a",
    "version": "1.0.0",
    "inputs": {"x": "string"},
    "steps": {
        "l": {"fan_out": {"over": "inputs.x"}, "steps": {"t": {"handler": "m:f"}}}
    },
}
"""A version stored before a fan-out over an input had to be over a list."""


async def test_a_stored_flow_a_later_upload_rule_refuses_is_read() -> None:
    with pytest.raises(FlowDefinitionError, match="a fan-out runs over a list"):
        parse_flow(OVER_A_STRING)
    store = MemoryStore(queues={"default": QueueKind.WORKER})
    await store.store_flows(
        [StoredFlow(parse_flow(OVER_A_STRING, stored=True), OVER_A_STRING)]
    )
    manager = Manager(store, tasks=MemoryTaskNotifier(), events=MemoryTaskNotifier())

    async with (
        running(served(manager)) as app,
        HttpManagerClient(
            ADDRESS, transport=role_tokens_transport(app, manager)
        ) as client,
    ):
        read = await client.get_flow("a")

    assert read == parse_flow(OVER_A_STRING, stored=True)


async def test_an_unreachable_manager_is_reported_as_such() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    transport = httpx.MockTransport(refuse)
    async with (
        HttpManagerClient("127.0.0.1:1", transport=transport) as manager_client,
        HttpQueueClient("127.0.0.1:1", transport=transport) as queue_client,
    ):
        with pytest.raises(ManagerUnavailableError, match="connection refused"):
            await manager_client.upload_flows([])
        with pytest.raises(ManagerUnavailableError, match="connection refused"):
            await queue_client.task_definitions("default")


async def test_an_answer_that_is_not_the_managers_is_unavailability() -> None:
    """A proxy's error page names no core error: it is not the manager talking."""

    def gateway(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="<html>Bad Gateway</html>")

    async with HttpManagerClient(
        "manager.test", transport=httpx.MockTransport(gateway)
    ) as client:
        with pytest.raises(ManagerUnavailableError, match="502"):
            await client.upload_flows([])


async def test_a_success_that_is_not_the_managers_is_unavailability() -> None:
    """A health endpoint's 200 {} must not end a worker or scheduler loop."""

    def something_else(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "ok"})

    transport = httpx.MockTransport(something_else)
    async with (
        HttpManagerClient("manager.test", transport=transport) as manager_client,
        HttpQueueClient("manager.test", transport=transport) as queue_client,
    ):
        for call in (
            manager_client.upload_flows([]),
            manager_client.get_run(uuid.uuid4()),
            manager_client.wait_for_events(0, timeout=0),
            queue_client.task_definitions("default"),
            queue_client.receive_task("default", timeout=0),
            queue_client.extend_lease(uuid.uuid4()),
        ):
            with pytest.raises(ManagerUnavailableError, match="unexpected body"):
                await call


@pytest.mark.parametrize("who", ["scheduler", "worker"])
async def test_the_manager_caps_a_long_poll_at_its_own_deadline(
    manager_client: HttpManagerClient, queue_client: HttpQueueClient, who: str
) -> None:
    """A poll asking for an hour is answered at the manager's limit, not its own."""
    loop = asyncio.get_running_loop()
    begun = loop.time()

    if who == "scheduler":
        assert await manager_client.wait_for_events(0, timeout=3600) == []
    else:
        assert await queue_client.receive_task("default", timeout=3600) is None

    assert loop.time() - begun < 10


# With a token.


SENT = "the secret sent by the client"
"""The token both clients are given; the transport checks every request has it."""


@pytest.fixture
def secured(app: FastAPI, manager: Manager) -> tuple[httpx.AsyncBaseTransport, str]:
    """The application, which needs a caller of the right role for every request."""
    return role_tokens_transport(app, manager, expect=SENT), SENT


class TestHttpClientsWithATokenRequired(ManagerClientContract, QueueClientContract):
    """Every request of both clients carries the token, and every write is JSON.

    With a token of the role each request needs, as the transport swaps in.
    """

    @pytest.fixture
    async def manager_client(
        self, secured: tuple[httpx.AsyncBaseTransport, str]
    ) -> AsyncIterator[ManagerClient]:
        transport, secret = secured
        async with HttpManagerClient(
            "https://manager.test", token=secret, transport=transport
        ) as client:
            yield client

    @pytest.fixture
    async def queue_client(
        self, secured: tuple[httpx.AsyncBaseTransport, str]
    ) -> AsyncIterator[QueueClient]:
        transport, secret = secured
        async with HttpQueueClient(
            "https://manager.test", token=secret, transport=transport
        ) as client:
            yield client


async def test_a_refused_token_raises_authentication_error(app: FastAPI) -> None:
    transport = httpx.ASGITransport(app=app)
    async with (
        HttpManagerClient(
            ADDRESS, token="a secret no caller holds", transport=transport
        ) as manager_client,
        HttpQueueClient(ADDRESS, transport=transport) as queue_client,
    ):
        with pytest.raises(AuthenticationError, match="proves no calling application"):
            await manager_client.wait_for_events(0, timeout=0)
        with pytest.raises(AuthenticationError, match="sign in first"):
            await queue_client.receive_task("default", timeout=0)


async def test_a_request_the_role_may_not_make_raises_permission_denied(
    app: FastAPI,
) -> None:
    transport = httpx.ASGITransport(app=app)
    ci, on_default = secret_of(CI), secret_of(worker("default"))
    async with (
        HttpManagerClient(ADDRESS, token=ci, transport=transport) as manager_client,
        HttpQueueClient(ADDRESS, token=on_default, transport=transport) as queue_client,
    ):
        with pytest.raises(PermissionDeniedError, match="neorc/events:read"):
            await manager_client.wait_for_events(0, timeout=0)
        with pytest.raises(PermissionDeniedError, match="neorc/queues/gpu:work"):
            await queue_client.receive_task("gpu", timeout=0)


async def test_a_client_reaches_the_api_under_neorc_at_the_address() -> None:
    seen: list[str] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(204)

    transport = httpx.MockTransport(record)
    for address in ("manager.test:8420", "https://manager.test/", "localhost"):
        async with HttpManagerClient(address, transport=transport) as client:
            await client.cancel_run(uuid.UUID(int=1))

    run = "00000000-0000-0000-0000-000000000001"
    assert seen == [
        f"http://manager.test:8420/neorc/runs/{run}/cancel",
        f"https://manager.test/neorc/runs/{run}/cancel",
        f"http://localhost/neorc/runs/{run}/cancel",
    ]


@pytest.mark.parametrize(
    "address",
    ["manager.internal:8420", "http://10.0.0.5:8420", "http://example.com"],
)
def test_a_token_is_not_sent_over_plain_http_beyond_loopback(address: str) -> None:
    for client in (HttpManagerClient, HttpQueueClient):
        with pytest.raises(InvalidValueError, match=r"https://.*INSECURE_HTTP"):
            client(address, token="a secret")


@pytest.mark.parametrize(
    "address",
    [
        "https://manager.internal:8420",
        "127.0.0.1:8420",
        "http://localhost:8420",
        "http://[::1]:8420",
        "http://api.localhost",
    ],
)
async def test_a_token_is_sent_over_https_or_to_loopback(address: str) -> None:
    seen: list[str | None] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("authorization"))
        return httpx.Response(204)

    async with HttpManagerClient(
        address, token="a secret", transport=httpx.MockTransport(record)
    ) as client:
        await client.cancel_run(uuid.uuid4())

    assert seen == ["Bearer a secret"]


async def test_plain_http_beyond_loopback_is_allowed_when_asked_for() -> None:
    seen: list[str | None] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("authorization"))
        return httpx.Response(204)

    async with HttpManagerClient(
        "manager.internal:8420",
        token="a secret",
        allow_insecure=True,
        transport=httpx.MockTransport(record),
    ) as client:
        await client.cancel_run(uuid.uuid4())

    assert seen == ["Bearer a secret"]


async def test_every_post_is_sent_as_json_body_or_not() -> None:
    seen: list[tuple[str, str | None]] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.headers.get("content-type")))
        return httpx.Response(204)

    transport = httpx.MockTransport(record)
    async with (
        HttpManagerClient("manager.test", transport=transport) as manager_client,
        HttpQueueClient("manager.test", transport=transport) as queue_client,
    ):
        await manager_client.cancel_run(uuid.uuid4())
        await queue_client.claim_task(uuid.uuid4())
        await queue_client.receive_task("default", timeout=0)

    assert seen == [("POST", "application/json")] * 3
