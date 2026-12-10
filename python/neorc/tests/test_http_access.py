# Copyright 2026 The neorc Authors
# SPDX-License-Identifier: Apache-2.0

"""neorc's permissions on the manager's routes, on oneberth-access.

Over an ASGI transport, on the memory stores. How a person signs in, and when
a session or a caller is refused, is oneberth-access's; here, only what neorc
adds: the permission each route needs, the roles that hold them, and the
queues a worker's or a responder's permissions name.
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
    CI,
    PUBLIC_URL,
    SCHEDULER,
    SCRIPT,
    TRIGGER,
    as_person,
    responder,
    running,
    secret_of,
    served,
    sign_in,
    worker,
)
from fastapi import FastAPI
from fastapi.routing import APIRoute
from starlette.routing import Route

from neorc.manager._routes import PERMISSION_ATTRIBUTE
from neorc_core import Manager

FLOW = {"name": "f", "version": "1.0.0", "steps": {"work": {"handler": "m:work"}}}
JSON = {"content-type": "application/json"}


@pytest.fixture
def static(tmp_path: Path) -> Path:
    (tmp_path / "index.html").write_text("<!doctype html><title>ui</title>")
    return tmp_path


@pytest.fixture
async def app(manager: Manager, static: Path) -> AsyncIterator[FastAPI]:
    async with running(served(manager, long_poll_timeout=1, ui=static)) as started:
        yield started


@pytest.fixture
async def guarded(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=f"{PUBLIC_URL}/neorc"
    ) as client:
        yield client


@pytest.fixture
async def ada(app: FastAPI) -> dict[str, str]:
    """The headers of Ada's browser, signed in."""
    return {**as_person(await sign_in(app)), **JSON}


def bearer(caller: str) -> dict[str, str]:
    """The headers of a call of ``caller``, with its secret."""
    return {"authorization": f"Bearer {secret_of(caller)}", **JSON}


def _error(response: httpx.Response) -> str:
    error: str = response.json()["error"]
    return error


# Credentials.


async def test_a_request_with_no_credential_is_refused(
    guarded: httpx.AsyncClient,
) -> None:
    response = await guarded.get("/runs")

    assert (response.status_code, _error(response)) == (401, "Unauthenticated")


@pytest.mark.parametrize(
    "authorization",
    [
        "Bearer a secret no caller of the manager holds",
        "Bearer ",
        "Basic dXNlcjpwYXNz",
        "a-secret-without-a-scheme",
    ],
)
async def test_a_credential_not_accepted_is_refused(
    guarded: httpx.AsyncClient, authorization: str
) -> None:
    response = await guarded.get("/runs", headers={"authorization": authorization})

    assert (response.status_code, _error(response)) == (401, "Unauthenticated")
    secret = authorization.partition(" ")[2]
    assert not secret or secret not in response.text


async def test_a_caller_and_a_person_reach_the_routes_their_roles_may_use(
    guarded: httpx.AsyncClient, ada: dict[str, str]
) -> None:
    uploaded = await guarded.post("/flows", json={"flows": [FLOW]}, headers=bearer(CI))
    run = await guarded.post("/flows/f/runs", json={"inputs": {}}, headers=ada)
    listed = await guarded.get("/runs", headers=ada)
    received = await guarded.post(
        "/queues/default/tasks/receive",
        params={"timeout": 0},
        headers=bearer(worker("default")),
    )
    events = await guarded.get("/events/latest", headers=bearer(SCRIPT))

    assert uploaded.status_code == 200
    assert run.status_code == 201
    assert listed.json()["runs"][0]["id"] == run.json()["id"]
    assert received.status_code == 204
    assert events.status_code == 200


async def test_the_credential_is_checked_before_the_request_is_read(
    guarded: httpx.AsyncClient,
) -> None:
    malformed = await guarded.post("/flows", content=b"{not json", headers=JSON)
    bad_id = await guarded.get("/runs/not-a-uuid")
    bad_query = await guarded.get("/runs", params={"limit": "many"})

    for response in (malformed, bad_id, bad_query):
        assert (response.status_code, _error(response)) == (401, "Unauthenticated")


async def test_what_holds_no_data_is_open_with_no_credential(app: FastAPI) -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=PUBLIC_URL
    ) as client:
        health = await client.get("/health")
        root = await client.get("/")
        page = await client.get("/ui/")
        schema = await client.get("/neorc/openapi.json")
        session = await client.get("/auth/session")
        helper = await client.get("/auth/oneberth.js")

    assert (health.status_code, health.json()) == (200, {"status": "ok"})
    assert (root.status_code, root.headers["location"]) == (307, "/ui/")
    assert page.status_code == 200
    assert schema.status_code == 200
    assert "/neorc/runs" in schema.json()["paths"]
    assert session.json() == {"principal": None}
    assert "export async function session" in helper.text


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


async def test_every_route_needs_a_credential(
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

WORK = "queues/{queue}:work"
RESPOND = "queues/{queue}:respond"
BOUND_WORK = "queues/<queue>:work"
BOUND_RESPOND = "queues/<queue>:respond"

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
    ("POST", "/runs/{run_id}/retry"): "runs:retry",
    ("POST", "/runs/{run_id}/tasks"): "runs:schedule",
    ("POST", "/runs/{run_id}/sub-runs"): "runs:schedule",
    ("POST", "/runs/{run_id}/succeed"): "runs:schedule",
    ("POST", "/runs/{run_id}/fail"): "runs:schedule",
    ("GET", "/events"): "events:read",
    ("GET", "/events/latest"): "events:read",
    ("GET", "/queues/{queue}/tasks"): WORK,
    ("POST", "/queues/{queue}/tasks/receive"): WORK,
    ("POST", "/tasks/{task_id}/claim"): BOUND_WORK,
    ("POST", "/tasks/{task_id}/heartbeat"): BOUND_WORK,
    ("POST", "/tasks/{task_id}/finished"): BOUND_WORK,
    ("GET", "/queues/{queue}/tasks/pending"): RESPOND,
    ("POST", "/tasks/{task_id}/complete"): BOUND_RESPOND,
    ("GET", "/queues"): "queues:read",
    ("PUT", "/queues/{queue}"): "queues:declare",
    ("GET", "/queues/{queue}/tasks/recent"): "queues:read",
    ("GET", "/tasks/{task_id}/inputs"): "runs:read",
}
"""The table of routes of roles.md, written out rather than read from the routes."""

PERSON = "person"

ALLOWED = {
    worker("default"): {WORK, BOUND_WORK},
    responder("default"): {RESPOND, BOUND_RESPOND},
    SCHEDULER: {"flows:read", "runs:read", "runs:schedule", "events:read"},
    CI: {"flows:upload", "queues:declare"},
    PERSON: {
        "flows:read",
        "runs:start",
        "runs:read",
        "runs:cancel",
        "runs:retry",
        "events:read",
        "queues:read",
        BOUND_RESPOND,
    },
    TRIGGER: {"runs:start"},
}
"""What each caller of the test's roles, and a person, may reach."""


def permissions_asked(dependant: Any) -> list[str]:
    """Every permission a route's dependencies ask, at any depth."""
    asked = []
    for dependency in dependant.dependencies:
        declared = getattr(dependency.call, PERMISSION_ATTRIBUTE, None)
        if isinstance(declared, str):
            asked.append(declared)
        asked.extend(permissions_asked(dependency))
    return asked


async def test_every_route_asks_for_exactly_the_permission_it_needs(
    app: FastAPI,
) -> None:
    asked = {
        (method, path): permissions_asked(route.dependant)
        for method, path, route in neorc_routes(app)
        if isinstance(route, APIRoute)
    }

    assert asked == {
        key: [f"neorc/{value}"] for key, value in ROUTE_PERMISSIONS.items()
    }


def sample_url(path: str, queue: str = "default") -> str:
    samples = {
        "run_id": str(uuid.uuid4()),
        "task_id": str(uuid.uuid4()),
        "queue": queue,
        "name": "f",
        "version": "1.0.0",
    }
    return re.sub(r"{(\w+)}", lambda m: samples[m.group(1)], path)


@pytest.mark.parametrize("who", list(ALLOWED))
async def test_a_role_reaches_its_routes_and_is_refused_the_rest(
    guarded: httpx.AsyncClient, ada: dict[str, str], who: str
) -> None:
    headers = ada if who == PERSON else bearer(who)

    for (method, path), permission in ROUTE_PERMISSIONS.items():
        response = await guarded.request(
            method, sample_url(path), params={"timeout": 0}, headers=headers
        )
        where = f"{who}: {method} {path} answered {response.status_code}"
        if permission in ALLOWED[who]:
            assert response.status_code not in (401, 403), where
        else:
            assert response.status_code == 403, where
            assert _error(response) == "Forbidden", where
            needed = f"neorc/{permission}".replace("{queue}", "default")
            assert needed in response.json()["detail"], where


async def _published(guarded: httpx.AsyncClient, ada: dict[str, str]) -> str:
    """A task of a run of ``FLOW`` on ``default``, published; its id."""
    await guarded.post("/flows", json={"flows": [FLOW]}, headers=bearer(CI))
    run = await guarded.post("/flows/f/runs", json={"inputs": {}}, headers=ada)
    published = await guarded.post(
        f"/runs/{run.json()['id']}/tasks",
        json={"address": {"step": "work", "scope": []}},
        headers=bearer(SCHEDULER),
    )
    task_id: str = published.json()["id"]
    return task_id


async def test_a_worker_is_refused_another_queue_and_does_not_see_its_tasks(
    guarded: httpx.AsyncClient, ada: dict[str, str]
) -> None:
    task_id = await _published(guarded, ada)
    default, other = bearer(worker("default")), bearer(worker("other"))

    for path in ("/queues/default/tasks", "/queues/default/tasks/receive"):
        method = "GET" if path.endswith("/tasks") else "POST"
        refused = await guarded.request(method, path, headers=other)
        assert (refused.status_code, _error(refused)) == (403, "Forbidden")
        assert "neorc/queues/default:work" in refused.json()["detail"]
    received = await guarded.post(
        "/queues/default/tasks/receive", params={"timeout": 0}, headers=default
    )
    assert received.json()["task"]["id"] == task_id
    steps = [
        ("claim", None),
        ("heartbeat", {"lease_seconds": 30}),
        ("finished", {"result": "done"}),
    ]
    for action, body in steps:
        hidden = await guarded.post(
            f"/tasks/{task_id}/{action}", json=body, headers=other
        )
        assert (hidden.status_code, _error(hidden)) == (404, "TaskNotFoundError")
    for action, body in steps:
        done = await guarded.post(
            f"/tasks/{task_id}/{action}", json=body, headers=default
        )
        assert done.status_code in (200, 204), action
    task = await guarded.get(f"/tasks/{task_id}", headers=ada)
    assert task.json()["status"] == "succeeded"


async def test_a_responder_is_confined_to_its_queue_and_a_worker_cannot_complete(
    guarded: httpx.AsyncClient, ada: dict[str, str]
) -> None:
    task_id = await _published(guarded, ada)
    mine, other = bearer(responder("default")), bearer(responder("other"))
    done = {"result": "done"}

    elsewhere = await guarded.get("/queues/default/tasks/pending", headers=other)
    assert (elsewhere.status_code, _error(elsewhere)) == (403, "Forbidden")
    assert "neorc/queues/default:respond" in elsewhere.json()["detail"]
    hidden = await guarded.post(f"/tasks/{task_id}/complete", json=done, headers=other)
    assert (hidden.status_code, _error(hidden)) == (404, "TaskNotFoundError")
    for caller in (worker("default"), CI, SCHEDULER):
        refused = await guarded.post(
            f"/tasks/{task_id}/complete", json=done, headers=bearer(caller)
        )
        assert (refused.status_code, _error(refused)) == (403, "Forbidden")
        assert "neorc/queues/<queue>:respond" in refused.json()["detail"]
    for path in ("/queues/default/tasks", "/queues/default/tasks/receive"):
        method = "GET" if path.endswith("/tasks") else "POST"
        refused = await guarded.request(method, path, headers=mine)
        assert (refused.status_code, _error(refused)) == (403, "Forbidden")

    listed = await guarded.get("/queues/default/tasks/pending", headers=mine)
    assert [d["task"]["id"] for d in listed.json()["tasks"]] == [task_id]
    completed = await guarded.post(
        f"/tasks/{task_id}/complete", json=done, headers=mine
    )
    assert completed.status_code == 204
    task = await guarded.get(f"/tasks/{task_id}", headers=ada)
    assert (task.json()["status"], task.json()["result"]) == ("succeeded", "done")


async def test_a_person_sees_every_queue_and_completes_a_task_of_any(
    guarded: httpx.AsyncClient, ada: dict[str, str]
) -> None:
    task_id = await _published(guarded, ada)

    queues = await guarded.get("/queues", headers=ada)
    listed = await guarded.get("/queues/default/tasks/recent", headers=ada)
    inputs = await guarded.get(f"/tasks/{task_id}/inputs", headers=ada)
    for path in ("/queues", "/queues/default/tasks/recent"):
        refused = await guarded.get(path, headers=bearer(responder("default")))
        assert (refused.status_code, _error(refused)) == (403, "Forbidden")
    completed = await guarded.post(
        f"/tasks/{task_id}/complete", json={"result": "done"}, headers=ada
    )
    task = await guarded.get(f"/tasks/{task_id}", headers=ada)

    assert {"name": "default", "kind": "worker"} in queues.json()["queues"]
    assert [t["task"]["id"] for t in listed.json()["tasks"]] == [task_id]
    assert inputs.json()["inputs"] == {}
    assert completed.status_code == 204
    assert (task.json()["status"], task.json()["result"]) == ("succeeded", "done")


# oneberth-access's checks on a write, on the manager's routes.


@pytest.mark.parametrize(
    "where",
    [
        {"origin": "https://elsewhere.example"},
        {"sec-fetch-site": "cross-site"},
        {"origin": ""},
    ],
)
async def test_a_write_with_the_cookie_from_another_origin_is_refused(
    guarded: httpx.AsyncClient, ada: dict[str, str], where: dict[str, str]
) -> None:
    await guarded.post("/flows", json={"flows": [FLOW]}, headers=bearer(CI))
    run = await guarded.post("/flows/f/runs", json={"inputs": {}}, headers=ada)

    cancelled = await guarded.post(
        f"/runs/{run.json()['id']}/cancel", headers={**ada, **where}
    )

    assert (cancelled.status_code, _error(cancelled)) == (403, "CrossOrigin")
    status = (await guarded.get(f"/runs/{run.json()['id']}", headers=ada)).json()
    assert status["status"] == "active"


async def test_a_call_writes_with_no_origin(guarded: httpx.AsyncClient) -> None:
    uploaded = await guarded.post(
        "/flows", json={"flows": [FLOW]}, headers={**bearer(CI), "origin": ""}
    )

    assert uploaded.status_code == 200


# Who started a run.

WHO = {
    "name": "who",
    "version": "1.0.0",
    "steps": {
        "by": {"handler": "m:by", "params": {"by": "neorc.started_by"}},
        "call": {"flow": "f", "params": {}},
    },
}

ADA = {"kind": "user", "id": "ada", "name": "Ada Lovelace"}
"""Ada as a run records her: her subject at the identity provider, and her name."""


async def _started(
    guarded: httpx.AsyncClient, headers: dict[str, str]
) -> httpx.Response:
    await guarded.post("/flows", json={"flows": [FLOW, WHO]}, headers=bearer(CI))
    return await guarded.post("/flows/who/runs", json={"inputs": {}}, headers=headers)


async def test_a_run_a_person_starts_in_the_browser_is_theirs(
    guarded: httpx.AsyncClient, ada: dict[str, str]
) -> None:
    started = await _started(guarded, ada)
    listed = await guarded.get("/runs", headers=ada)

    assert started.status_code == 201
    assert started.json()["started_by"] == ADA
    assert listed.json()["runs"][0]["started_by"] == ADA


async def test_a_run_a_caller_starts_is_that_callers(
    guarded: httpx.AsyncClient, ada: dict[str, str]
) -> None:
    started = await _started(guarded, bearer(TRIGGER))

    expected = {"kind": "service", "id": TRIGGER, "name": TRIGGER}
    assert started.json()["started_by"] == expected
    run = await guarded.get(f"/runs/{started.json()['id']}", headers=ada)
    assert run.json()["started_by"] == expected


async def test_a_run_a_caller_starts_for_a_person_is_that_persons(
    guarded: httpx.AsyncClient,
) -> None:
    started = await _started(guarded, {**bearer(SCRIPT), "oneberth-user": "grace"})

    assert started.json()["started_by"] == {
        "kind": "user",
        "id": "grace",
        "name": "grace",
    }


async def test_what_the_scheduler_starts_and_a_handler_receives_are_the_starters(
    guarded: httpx.AsyncClient, ada: dict[str, str]
) -> None:
    """The scheduler starts no top-level run; a sub-flow run it starts, and the
    tasks it publishes, are of the person who started the tree."""
    run_id = (await _started(guarded, ada)).json()["id"]

    refused = await guarded.post(
        "/flows/who/runs", json={"inputs": {}}, headers=bearer(SCHEDULER)
    )
    sub_run = await guarded.post(
        f"/runs/{run_id}/sub-runs",
        json={"address": {"step": "call", "scope": []}},
        headers=bearer(SCHEDULER),
    )
    await guarded.post(
        f"/runs/{run_id}/tasks",
        json={"address": {"step": "by", "scope": []}},
        headers=bearer(SCHEDULER),
    )
    received = await guarded.post(
        "/queues/default/tasks/receive",
        params={"timeout": 0},
        headers=bearer(worker("default")),
    )

    assert (refused.status_code, _error(refused)) == (403, "Forbidden")
    assert sub_run.json()["started_by"] == ADA
    assert received.json()["inputs"] == {"by": ADA}


# The configuration of examples/manager.

MANAGER_EXAMPLE = Path(__file__).parents[3] / "examples" / "manager"


def test_the_example_configuration_is_one_oneberth_access_takes() -> None:
    import tomllib

    from oneberth_access import read_config

    with (MANAGER_EXAMPLE / "oneberth.toml").open("rb") as handle:
        table = tomllib.load(handle)
    names = [
        value
        for entry in [table, table["identity_provider"], *table["callers"].values()]
        for key, value in entry.items()
        if key.endswith("_env")
    ]
    environ = {name: f"the secret in {name}".ljust(40, ".") for name in names}

    config = read_config(table, base=MANAGER_EXAMPLE, environ=environ)

    assert config.roles.roles_of(["neorc-users"]) == {"user"}
    assert config.roles.roles_of(["neorc-readers"]) == {"reader"}
    assert config.roles.roles_of([]) == frozenset()
    assert set(config.callers) == {
        application for role in config.roles.roles for application in role.applications
    }


def test_the_example_roles_hold_neorcs_permissions_alone() -> None:
    from conftest import USER_PERMISSIONS
    from oneberth_access import load_roles

    from neorc_core import Permission, QueueAction, queues_of

    roles = {
        role.name: role for role in load_roles(MANAGER_EXAMPLE / "roles.toml").roles
    }
    for role in roles.values():
        on_queues = {
            permission
            for permission in role.permissions
            if any(queues_of({permission}, action) for action in QueueAction)
        }
        assert role.permissions - on_queues <= set(Permission), role.name

    assert roles["user"].permissions == USER_PERMISSIONS
    assert roles["reader"].permissions < USER_PERMISSIONS
