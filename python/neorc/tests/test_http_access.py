# Copyright 2026 The neorc Authors
# SPDX-License-Identifier: Apache-2.0

"""neorc's roles on the manager's routes, as standalone neorc composes them.

Over an ASGI transport, on the memory stores. What a credential is, and when
it is refused, is oneberth-access's; here, only what neorc adds: the
permission each route needs, the roles of the default policy that hold them,
and the queue a worker's or a responder's role is for.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import AsyncIterator, Iterable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import (
    PUBLIC_URL,
    composed,
    person_token,
    provider_of,
    service_token,
    sign_in,
    started,
)
from fastapi import FastAPI
from oneberth_access.testing import StandInProvider
from starlette.routing import Route

from neorc_core import Manager, Role

FLOW = {"name": "f", "version": "1.0.0", "steps": {"work": {"handler": "m:work"}}}
JSON = {"content-type": "application/json"}


@pytest.fixture
def static(tmp_path: Path) -> Path:
    (tmp_path / "index.html").write_text("<!doctype html><title>ui</title>")
    return tmp_path


@pytest.fixture
async def app(manager: Manager, static: Path) -> AsyncIterator[FastAPI]:
    composition = await composed(manager, long_poll_timeout=1, interface=static)
    async with started(composition):
        yield composition


@pytest.fixture
async def guarded(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=f"{PUBLIC_URL}/neorc"
    ) as client:
        yield client


async def token(app: FastAPI, role: Role, queue: str | None = None) -> str:
    """A token of ``role``: a person's own for ``neorc/user``, else a service's."""
    if role is Role.USER:
        return await person_token(app)
    return await service_token(app, role, queue)


def bearer(secret: str) -> dict[str, str]:
    return {"authorization": f"Bearer {secret}", **JSON}


def _error(response: httpx.Response) -> str:
    error: str = response.json()["error"]
    return error


# Tokens.


async def test_a_request_without_a_token_is_refused_and_told_how(
    guarded: httpx.AsyncClient,
) -> None:
    response = await guarded.get("/runs")

    assert (response.status_code, _error(response)) == (401, "Unauthenticated")
    assert response.headers["www-authenticate"] == "Bearer"
    assert "sign in, or send a bearer" in response.json()["detail"]


async def test_a_request_with_a_token_not_accepted_is_refused(
    guarded: httpx.AsyncClient, app: FastAPI
) -> None:
    idp = provider_of(app)
    forged = StandInProvider().access_token("ci", groups=[Role.CI.value])
    refused = {
        "Bearer not-even-shaped-like-one": "invalid_token",
        f"Bearer {forged}": "invalid_token",
        f"Bearer {idp.access_token('ci', lifetime=-60)}": "token has expired",
        f"Bearer {idp.access_token('ci', aud='another-api')}": "invalid_token",
        "Basic dXNlcjpwYXNz": "Bearer",
        "a-token-without-a-scheme": "Bearer",
    }

    for authorization, challenge in refused.items():
        response = await guarded.get("/runs", headers={"authorization": authorization})

        assert (response.status_code, _error(response)) == (401, "Unauthenticated")
        assert challenge in response.headers["www-authenticate"], authorization
        secret = authorization.partition(" ")[2]
        assert not secret or secret not in response.text


async def test_a_token_is_accepted_on_the_routes_its_role_may_use(
    guarded: httpx.AsyncClient, app: FastAPI
) -> None:
    ci = await token(app, Role.CI)
    user = await token(app, Role.USER)
    worker = await token(app, Role.WORKER, "default")

    uploaded = await guarded.post("/flows", json={"flows": [FLOW]}, headers=bearer(ci))
    run = await guarded.post("/flows/f/runs", json={"inputs": {}}, headers=bearer(user))
    listed = await guarded.get("/runs", headers=bearer(user))
    received = await guarded.post(
        "/queues/default/tasks/receive", params={"timeout": 0}, headers=bearer(worker)
    )
    events = await guarded.get("/events/latest", headers=bearer(user))

    assert uploaded.status_code == 200
    assert run.status_code == 201
    assert listed.json()["runs"][0]["id"] == run.json()["id"]
    assert received.status_code == 204
    assert events.status_code == 200


async def test_a_role_the_policy_does_not_name_gives_nothing(
    guarded: httpx.AsyncClient, app: FastAPI
) -> None:
    """A group of the provider that no ``g`` line maps, and a worker's role of
    a queue the policy has no line for."""
    idp = provider_of(app)
    stranger = idp.access_token("eve", groups=["everyone", "neorc/worker/nowhere"])

    runs = await guarded.get("/runs", headers=bearer(stranger))
    tasks = await guarded.get("/queues/nowhere/tasks", headers=bearer(stranger))

    for response in (runs, tasks):
        assert (response.status_code, _error(response)) == (403, "Forbidden")


async def test_the_token_is_checked_before_the_request_is_read(
    guarded: httpx.AsyncClient,
) -> None:
    malformed = await guarded.post("/flows", content=b"{not json", headers=JSON)
    bad_id = await guarded.get("/runs/not-a-uuid")
    bad_query = await guarded.get("/runs", params={"limit": "many"})

    for response in (malformed, bad_id, bad_query):
        assert (response.status_code, _error(response)) == (401, "Unauthenticated")


async def test_what_holds_no_data_is_open_without_a_token(app: FastAPI) -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=PUBLIC_URL
    ) as client:
        health = await client.get("/health")
        root = await client.get("/")
        page = await client.get("/ui/")
        schema = await client.get("/neorc/openapi.json")

    assert (health.status_code, health.json()) == (200, {"status": "ok"})
    assert (root.status_code, root.headers["location"]) == (307, "/ui/")
    assert page.status_code == 200
    assert schema.status_code == 200
    assert "/neorc/runs" in schema.json()["paths"]


def every_route(
    routes: Iterable[Any], prefix: str = ""
) -> Iterator[tuple[str, str, Any]]:
    """Method, path and route of every route an app serves, schema or not.

    FastAPI keeps an included router whole in the app's routes, from 0.141,
    rather than copying its routes in; both shapes are walked.
    """
    for route in routes:
        included = getattr(route, "original_router", None)
        if included is not None:
            yield from every_route(
                included.routes, prefix + route.include_context.prefix
            )
        elif isinstance(route, Route):
            for method in sorted(route.methods or ()):
                yield method, prefix + route.path, route


def neorc_routes(app: FastAPI) -> Iterator[tuple[str, str, Any]]:
    """Method, path and route of every route the application serves under /neorc/."""
    for method, path, route in every_route(app.routes):
        if path.startswith("/neorc/") and path != "/neorc/openapi.json":
            yield method, path.removeprefix("/neorc"), route


async def test_every_route_needs_a_token(
    app: FastAPI, guarded: httpx.AsyncClient
) -> None:
    """Asked of the application's routes, not its schema, which leaves some out."""
    samples = {"run_id": str(uuid.uuid4()), "task_id": str(uuid.uuid4())}
    operations = sorted({(method, path) for method, path, _ in neorc_routes(app)})
    assert len(operations) > 20

    for method, path in operations:
        url = re.sub(
            r"{(\w+)}", lambda m: samples.get(m.group(1), "sample"), path
        ).replace("/versions/sample", "/versions/1.0.0")
        response = await guarded.request(method, url, headers=JSON)
        assert response.status_code == 401, f"{method} {path}"


# Permissions.

ROUTE_PERMISSIONS = {
    ("POST", "/flows"): "flows:upload",
    ("GET", "/flows"): "flows:read",
    ("GET", "/flows/{name}"): "flows:read",
    ("GET", "/flows/{name}/versions"): "flows:read",
    ("GET", "/flows/{name}/versions/{version}"): "flows:read",
    ("POST", "/flows/{name}/runs"): "runs:start",
    ("GET", "/runs"): "runs:read",
    ("GET", "/runs/{run_id}"): "runs:read",
    ("GET", "/runs/{run_id}/tasks"): "runs:read",
    ("GET", "/runs/{run_id}/sub-runs"): "runs:read",
    ("GET", "/runs/{run_id}/state"): "runs:read",
    ("GET", "/tasks/{task_id}"): "runs:read",
    ("POST", "/runs/{run_id}/cancel"): "runs:cancel",
    ("POST", "/runs/{run_id}/tasks"): "runs:schedule",
    ("POST", "/runs/{run_id}/sub-runs"): "runs:schedule",
    ("POST", "/runs/{run_id}/succeed"): "runs:schedule",
    ("POST", "/runs/{run_id}/fail"): "runs:schedule",
    ("GET", "/events"): "events:read",
    ("GET", "/events/latest"): "events:read",
    ("GET", "/queues/{queue}/tasks"): "queue:work",
    ("POST", "/queues/{queue}/tasks/receive"): "queue:work",
    ("POST", "/tasks/{task_id}/claim"): "queue:work",
    ("POST", "/tasks/{task_id}/heartbeat"): "queue:work",
    ("POST", "/tasks/{task_id}/finished"): "queue:work",
    ("GET", "/queues/{queue}/tasks/pending"): "queue:respond",
    ("POST", "/tasks/{task_id}/complete"): "queue:respond",
    ("GET", "/queues"): "queues:read",
    ("PUT", "/queues/{queue}"): "queues:declare",
    ("GET", "/queues/{queue}/tasks/recent"): "queues:read",
    ("GET", "/tasks/{task_id}/inputs"): "runs:read",
}
"""The plan's table of routes, written out rather than read from the routes."""

ALLOWED = {
    Role.WORKER: {"queue:work"},
    Role.RESPONDER: {"queue:respond"},
    Role.SCHEDULER: {"flows:read", "runs:read", "runs:schedule", "events:read"},
    Role.CI: {"flows:upload", "queues:declare"},
    Role.USER: {
        "flows:read",
        "runs:start",
        "runs:read",
        "runs:cancel",
        "events:read",
        "queues:read",
        "queue:respond",
    },
    Role.EXTERNAL_TRIGGER: {"runs:start"},
}


def test_the_table_names_every_route(app: FastAPI) -> None:
    served = {(method, path) for method, path, _ in neorc_routes(app)}

    assert served == set(ROUTE_PERMISSIONS)


def sample_url(path: str, queue: str = "default") -> str:
    samples = {
        "run_id": str(uuid.uuid4()),
        "task_id": str(uuid.uuid4()),
        "queue": queue,
        "name": "f",
        "version": "1.0.0",
    }
    return re.sub(r"{(\w+)}", lambda m: samples[m.group(1)], path)


@pytest.mark.parametrize("role", list(Role))
async def test_a_role_reaches_its_routes_and_is_refused_the_rest(
    guarded: httpx.AsyncClient, app: FastAPI, role: Role
) -> None:
    queue = "default" if role in (Role.WORKER, Role.RESPONDER) else None
    secret = await token(app, role, queue)

    for (method, path), permission in ROUTE_PERMISSIONS.items():
        response = await guarded.request(
            method, sample_url(path), params={"timeout": 0}, headers=bearer(secret)
        )
        where = f"{role.value}: {method} {path} answered {response.status_code}"
        if permission in ALLOWED[role]:
            assert response.status_code not in (401, 403), where
        else:
            assert response.status_code == 403, where
            assert _error(response) == "Forbidden", where
            resource, _, action = permission.partition(":")
            detail = response.json()["detail"]
            assert f"no role allows {action} on " in detail, where
            assert f"neorc/{resource}" in detail or "a queue" in detail, where


async def test_a_worker_is_refused_another_queue_and_does_not_see_its_tasks(
    guarded: httpx.AsyncClient, app: FastAPI
) -> None:
    ci = await token(app, Role.CI)
    user = await token(app, Role.USER)
    scheduler = await token(app, Role.SCHEDULER)
    default = await token(app, Role.WORKER, "default")
    other = await token(app, Role.WORKER, "other")
    flow = {"name": "f", "version": "1.0.0", "steps": {"work": {"handler": "m:w"}}}
    await guarded.post("/flows", json={"flows": [flow]}, headers=bearer(ci))
    run = await guarded.post("/flows/f/runs", json={"inputs": {}}, headers=bearer(user))
    published = await guarded.post(
        f"/runs/{run.json()['id']}/tasks",
        json={"address": {"step": "work", "scope": []}},
        headers=bearer(scheduler),
    )
    task_id = published.json()["id"]

    for path in ("/queues/default/tasks", "/queues/default/tasks/receive"):
        method = "GET" if path.endswith("/tasks") else "POST"
        refused = await guarded.request(method, path, headers=bearer(other))
        assert (refused.status_code, _error(refused)) == (403, "Forbidden")
        assert "on neorc/queue/default" in refused.json()["detail"]
    received = await guarded.post(
        "/queues/default/tasks/receive", params={"timeout": 0}, headers=bearer(default)
    )
    assert received.json()["task"]["id"] == task_id
    for action, body in (
        ("claim", None),
        ("heartbeat", {"lease_seconds": 30}),
        ("finished", {"result": "done"}),
    ):
        hidden = await guarded.post(
            f"/tasks/{task_id}/{action}", json=body, headers=bearer(other)
        )
        assert (hidden.status_code, _error(hidden)) == (404, "TaskNotFoundError")
    for action, body in (
        ("claim", None),
        ("heartbeat", {"lease_seconds": 30}),
        ("finished", {"result": "done"}),
    ):
        done = await guarded.post(
            f"/tasks/{task_id}/{action}", json=body, headers=bearer(default)
        )
        assert done.status_code in (200, 204), action
    task = await guarded.get(f"/tasks/{task_id}", headers=bearer(user))
    assert task.json()["status"] == "succeeded"


async def test_a_responder_is_confined_to_its_queue_and_a_worker_cannot_complete(
    guarded: httpx.AsyncClient, app: FastAPI
) -> None:
    ci = await token(app, Role.CI)
    user = await token(app, Role.USER)
    scheduler = await token(app, Role.SCHEDULER)
    worker = await token(app, Role.WORKER, "default")
    responder = await token(app, Role.RESPONDER, "default")
    other = await token(app, Role.RESPONDER, "other")
    flow = {"name": "f", "version": "1.0.0", "steps": {"work": {"handler": "m:w"}}}
    await guarded.post("/flows", json={"flows": [flow]}, headers=bearer(ci))
    run = await guarded.post("/flows/f/runs", json={"inputs": {}}, headers=bearer(user))
    published = await guarded.post(
        f"/runs/{run.json()['id']}/tasks",
        json={"address": {"step": "work", "scope": []}},
        headers=bearer(scheduler),
    )
    task_id = published.json()["id"]
    done = {"result": "done"}

    elsewhere = await guarded.get(
        "/queues/default/tasks/pending", headers=bearer(other)
    )
    assert (elsewhere.status_code, _error(elsewhere)) == (403, "Forbidden")
    assert "on neorc/queue/default" in elsewhere.json()["detail"]
    hidden = await guarded.post(
        f"/tasks/{task_id}/complete", json=done, headers=bearer(other)
    )
    assert (hidden.status_code, _error(hidden)) == (404, "TaskNotFoundError")
    for secret in (worker, ci, scheduler):
        refused = await guarded.post(
            f"/tasks/{task_id}/complete", json=done, headers=bearer(secret)
        )
        assert (refused.status_code, _error(refused)) == (403, "Forbidden")
        assert "no role allows respond on a queue" in refused.json()["detail"]
    for path in ("/queues/default/tasks", "/queues/default/tasks/receive"):
        method = "GET" if path.endswith("/tasks") else "POST"
        refused = await guarded.request(method, path, headers=bearer(responder))
        assert (refused.status_code, _error(refused)) == (403, "Forbidden")

    listed = await guarded.get(
        "/queues/default/tasks/pending", headers=bearer(responder)
    )
    assert [d["task"]["id"] for d in listed.json()["tasks"]] == [task_id]
    completed = await guarded.post(
        f"/tasks/{task_id}/complete", json=done, headers=bearer(responder)
    )
    assert completed.status_code == 204
    task = await guarded.get(f"/tasks/{task_id}", headers=bearer(user))
    assert (task.json()["status"], task.json()["result"]) == ("succeeded", "done")


async def test_a_caller_of_two_queues_is_confined_to_them(
    guarded: httpx.AsyncClient, app: FastAPI
) -> None:
    """A service whose groups give it two queues' roles works on both, and a
    task of a third is not found."""
    ci = await token(app, Role.CI)
    user = await token(app, Role.USER)
    scheduler = await token(app, Role.SCHEDULER)
    idp = provider_of(app)
    both = idp.access_token(
        "w", cid="w", groups=["neorc/worker/default", "neorc/worker/other"]
    )
    apart = idp.access_token(
        "v", cid="v", groups=["neorc/worker/voice", "neorc/worker/other"]
    )
    flow = {"name": "f", "version": "1.0.0", "steps": {"work": {"handler": "m:w"}}}
    await guarded.post("/flows", json={"flows": [flow]}, headers=bearer(ci))
    run = await guarded.post("/flows/f/runs", json={"inputs": {}}, headers=bearer(user))
    published = await guarded.post(
        f"/runs/{run.json()['id']}/tasks",
        json={"address": {"step": "work", "scope": []}},
        headers=bearer(scheduler),
    )
    task_id = published.json()["id"]

    refused = await guarded.get("/queues/default/tasks", headers=bearer(apart))
    hidden = await guarded.post(f"/tasks/{task_id}/claim", headers=bearer(apart))
    missing = await guarded.post(f"/tasks/{uuid.uuid4()}/claim", headers=bearer(both))
    received = await guarded.post(
        "/queues/default/tasks/receive", params={"timeout": 0}, headers=bearer(both)
    )
    claimed = await guarded.post(f"/tasks/{task_id}/claim", headers=bearer(both))

    assert (refused.status_code, _error(refused)) == (403, "Forbidden")
    assert (hidden.status_code, _error(hidden)) == (404, "TaskNotFoundError")
    assert (missing.status_code, _error(missing)) == (404, "TaskNotFoundError")
    assert received.json()["task"]["id"] == task_id
    assert claimed.status_code == 204


# The checks on a write the browser sends, on the manager's routes.


async def started_run(guarded: httpx.AsyncClient, app: FastAPI) -> str:
    """A run of ``FLOW``, uploaded and started; its id."""
    ci, user = await token(app, Role.CI), await token(app, Role.USER)
    await guarded.post("/flows", json={"flows": [FLOW]}, headers=bearer(ci))
    run = await guarded.post("/flows/f/runs", json={"inputs": {}}, headers=bearer(user))
    run_id: str = run.json()["id"]
    return run_id


def browser_of(app: FastAPI) -> httpx.AsyncClient:
    """A client that keeps cookies, as a browser on the manager's pages does."""
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=PUBLIC_URL
    )


@pytest.mark.parametrize(
    "headers",
    [
        {"origin": "https://evil.example", "sec-fetch-site": "cross-site"},
        {"origin": PUBLIC_URL, "sec-fetch-site": "same-site"},
        {"origin": "http://127.0.0.1:9000"},
        {},
    ],
    ids=["another-site", "a-sibling-site", "another-port", "no-origin"],
)
async def test_a_write_with_the_session_from_elsewhere_is_refused(
    guarded: httpx.AsyncClient, app: FastAPI, headers: dict[str, str]
) -> None:
    run_id = await started_run(guarded, app)
    async with browser_of(app) as browser:
        await sign_in(browser, app)

        cancelled = await browser.post(f"/neorc/runs/{run_id}/cancel", headers=headers)
        status = (await browser.get(f"/neorc/runs/{run_id}")).json()

    assert (cancelled.status_code, _error(cancelled)) == (403, "CrossOrigin")
    assert status["status"] == "active"


async def test_a_write_from_the_managers_own_page_passes(
    guarded: httpx.AsyncClient, app: FastAPI
) -> None:
    run_id = await started_run(guarded, app)
    async with browser_of(app) as browser:
        await sign_in(browser, app)

        cancelled = await browser.post(
            f"/neorc/runs/{run_id}/cancel",
            headers={"origin": PUBLIC_URL, "sec-fetch-site": "same-origin"},
        )
        signed_out = await browser.post("/auth/logout", headers={"origin": PUBLIC_URL})
        after = await browser.get("/neorc/runs")

    assert cancelled.status_code == 204
    assert signed_out.status_code == 204
    assert (after.status_code, _error(after)) == (401, "Unauthenticated")


async def test_a_bearer_and_the_session_together_are_refused(
    guarded: httpx.AsyncClient, app: FastAPI
) -> None:
    user = await token(app, Role.USER)
    async with browser_of(app) as browser:
        await sign_in(browser, app)

        response = await browser.get("/neorc/runs", headers=bearer(user))

    assert (response.status_code, _error(response)) == (400, "TwoCredentials")


async def test_a_person_sees_every_queue_and_completes_a_task_of_any(
    guarded: httpx.AsyncClient, app: FastAPI
) -> None:
    ci = await token(app, Role.CI)
    user = await token(app, Role.USER)
    scheduler = await token(app, Role.SCHEDULER)
    responder = await token(app, Role.RESPONDER, "default")
    flow = {"name": "f", "version": "1.0.0", "steps": {"work": {"handler": "m:w"}}}
    await guarded.post("/flows", json={"flows": [flow]}, headers=bearer(ci))
    run = await guarded.post("/flows/f/runs", json={"inputs": {}}, headers=bearer(user))
    published = await guarded.post(
        f"/runs/{run.json()['id']}/tasks",
        json={"address": {"step": "work", "scope": []}},
        headers=bearer(scheduler),
    )
    task_id = published.json()["id"]

    queues = await guarded.get("/queues", headers=bearer(user))
    listed = await guarded.get("/queues/default/tasks/recent", headers=bearer(user))
    inputs = await guarded.get(f"/tasks/{task_id}/inputs", headers=bearer(user))
    for path in ("/queues", "/queues/default/tasks/recent"):
        refused = await guarded.get(path, headers=bearer(responder))
        assert (refused.status_code, _error(refused)) == (403, "Forbidden")
    completed = await guarded.post(
        f"/tasks/{task_id}/complete", json={"result": "done"}, headers=bearer(user)
    )
    task = await guarded.get(f"/tasks/{task_id}", headers=bearer(user))

    assert {"name": "default", "kind": "worker"} in queues.json()["queues"]
    assert [t["task"]["id"] for t in listed.json()["tasks"]] == [task_id]
    assert inputs.json()["inputs"] == {}
    assert completed.status_code == 204
    assert (task.json()["status"], task.json()["result"]) == ("succeeded", "done")


# Who started a run.

WHO = {
    "name": "who",
    "version": "1.0.0",
    "steps": {
        "by": {"handler": "m:by", "params": {"by": "neorc.started_by"}},
        "call": {"flow": "f", "params": {}},
    },
}


async def _ada(app: FastAPI) -> dict[str, Any]:
    """Ada as a starter: the subject and the name her provider gives her."""
    return {"kind": "user", "id": "ada", "name": "Ada"}


async def _started(
    guarded: httpx.AsyncClient, app: FastAPI, headers: dict[str, str]
) -> httpx.Response:
    ci = await token(app, Role.CI)
    await guarded.post("/flows", json={"flows": [FLOW, WHO]}, headers=bearer(ci))
    return await guarded.post("/flows/who/runs", json={"inputs": {}}, headers=headers)


async def _read(guarded: httpx.AsyncClient, app: FastAPI, run_id: str) -> Any:
    user = await token(app, Role.USER)
    return (await guarded.get(f"/runs/{run_id}", headers=bearer(user))).json()


async def test_a_run_a_person_starts_in_the_browser_is_theirs(
    guarded: httpx.AsyncClient, app: FastAPI
) -> None:
    ci = await token(app, Role.CI)
    await guarded.post("/flows", json={"flows": [FLOW, WHO]}, headers=bearer(ci))
    async with browser_of(app) as browser:
        await sign_in(browser, app)
        started = await browser.post(
            "/neorc/flows/who/runs", json={"inputs": {}}, headers={"origin": PUBLIC_URL}
        )
        listed = await browser.get("/neorc/runs")

    assert started.status_code == 201
    assert started.json()["started_by"] == await _ada(app)
    assert listed.json()["runs"][0]["started_by"] == await _ada(app)


async def test_a_run_a_persons_own_token_starts_is_that_persons(
    guarded: httpx.AsyncClient, app: FastAPI
) -> None:
    started = await _started(guarded, app, bearer(await token(app, Role.USER)))

    assert started.json()["started_by"] == await _ada(app)
    assert (await _read(guarded, app, started.json()["id"]))["started_by"] == (
        await _ada(app)
    )


async def test_a_run_a_service_token_starts_is_that_services(
    guarded: httpx.AsyncClient, app: FastAPI
) -> None:
    trigger = await service_token(app, Role.EXTERNAL_TRIGGER, name="nightly")

    started = await _started(guarded, app, bearer(trigger))

    expected = {"kind": "service", "id": "nightly", "name": "nightly"}
    assert started.json()["started_by"] == expected
    assert (await _read(guarded, app, started.json()["id"]))["started_by"] == expected


async def test_what_the_scheduler_starts_and_a_handler_receives_are_the_starters(
    guarded: httpx.AsyncClient, app: FastAPI
) -> None:
    """The scheduler starts no top-level run; a sub-flow run it starts, and the
    tasks it publishes, are of the person who started the tree."""
    scheduler = await token(app, Role.SCHEDULER)
    worker = await token(app, Role.WORKER, "default")
    run_id = (await _started(guarded, app, bearer(await token(app, Role.USER)))).json()[
        "id"
    ]

    refused = await guarded.post(
        "/flows/who/runs", json={"inputs": {}}, headers=bearer(scheduler)
    )
    sub_run = await guarded.post(
        f"/runs/{run_id}/sub-runs",
        json={"address": {"step": "call", "scope": []}},
        headers=bearer(scheduler),
    )
    await guarded.post(
        f"/runs/{run_id}/tasks",
        json={"address": {"step": "by", "scope": []}},
        headers=bearer(scheduler),
    )
    received = await guarded.post(
        "/queues/default/tasks/receive", params={"timeout": 0}, headers=bearer(worker)
    )

    assert (refused.status_code, _error(refused)) == (403, "Forbidden")
    assert sub_run.json()["started_by"] == await _ada(app)
    assert received.json()["inputs"] == {"by": await _ada(app)}
