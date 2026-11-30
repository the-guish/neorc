# Copyright 2026 The neorc Authors
# SPDX-License-Identifier: Apache-2.0

"""The built UI in a real browser, against the whole deployment.

The manager, on oneberth-access, uvicorn and Postgres, serves the assets
``ts/neorc-ui`` built. A scheduler and workers run ``examples/wordplay`` over
HTTP with the secrets of their callers, and Chromium, driven by Playwright,
signs in from neorc's page at oneberth-access's stand-in identity provider,
sees a flow's steps as a graph, starts a run from the form with its tags,
watches it succeed, looks at it as a graph, cancels another, lists the runs by
their tags, and signs out.
The browser visits the stand-in's sign-in page on a loopback address, and the
page sends it back at once with the callback the stand-in gives.
A second journey is a person's on ``examples/approval``: the queues, a
queue's tasks, and the two answers its run waits for. A third is a person's
on ``examples/review_loop``: a list of issues triaged on a queue's page, two
rounds of it, and the run ending with the result. A fourth is on
``examples/vip_booking``: a switch and its cases on a flow's page, and on the
pages of two runs, each with the case it chose.
Skipped without a built UI or a browser: CI builds and installs both for one
Python, and contributing/dev-environment.md says how to locally.
``NEORC_TEST_CHROMIUM`` names a Chromium to launch instead of Playwright's own.
"""

from __future__ import annotations

import contextlib
import os
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from conftest import (
    EXAMPLES,
    Tokens,
    access_for,
    declare_queues,
    deployed_example,
    free_port,
    role_tokens,
    serve_app,
)
from fastapi import FastAPI
from oneberth_access.testing import StandInIdentityProvider
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response
from starlette.routing import Route

from neorc.manager import build_app
from neorc_core.flows import read_flows
from neorc_core.testing import examples

if TYPE_CHECKING:
    from playwright.async_api import Page

    from neorc_core import ManagerClient

pytestmark = pytest.mark.postgres

BUILT = Path(__file__).parents[3] / "ts" / "neorc-ui" / "dist"
RUN_TIMEOUT_MS = 90_000
SENTENCE = "potato tomate berry watermelon"


def _built_ui() -> Path:
    if (BUILT / "index.html").is_file():
        return BUILT
    import neorc_ui

    if (neorc_ui.STATIC / "index.html").is_file():
        return neorc_ui.STATIC
    pytest.skip("no built UI: run `npm run build` in ts/neorc-ui")


@dataclass(frozen=True)
class Deployed:
    address: str
    tokens: Tokens
    """What the scheduler, workers and uploads send; people sign in instead."""
    app: FastAPI
    idp: StandInIdentityProvider


@contextlib.asynccontextmanager
async def _deployment(
    pg_schema: str,
    example: str,
    *,
    queues: list[str],
    served: list[str],
    external: list[str] | None = None,
) -> AsyncIterator[tuple[Deployed, ManagerClient]]:
    """The manager serving the built UI, an example uploaded, some queues served.

    People sign in at oneberth-access's stand-in identity provider. The
    scheduler and workers send the secrets of their callers. ``queues`` are
    declared worker queues, and ``external`` external ones; ``served`` get a
    worker.
    """
    from neorc.postgres import create_schema
    from neorc_core import QueueKind

    port, idp_port = free_port(), free_port()
    # The browser reaches the stand-in for real, on a loopback address over
    # http, as it reaches the manager: no host to resolve, no https to fake.
    idp = StandInIdentityProvider(f"http://127.0.0.1:{idp_port}/realms/test")
    await create_schema(pg_schema)
    await declare_queues(pg_schema, *queues)
    await declare_queues(pg_schema, *(external or []), kind=QueueKind.EXTERNAL)
    app = build_app(
        access_for(idp, f"http://127.0.0.1:{port}"),
        database_url=pg_schema,
        create_schema=True,
        long_poll_timeout=2,
        ui=_built_ui(),
    )
    async with (
        serve_app(_sign_in_page(idp), port=idp_port),
        serve_app(app, port=port) as address,
    ):
        tokens = role_tokens(queues)
        async with deployed_example(address, example, served, tokens=tokens) as client:
            await client.upload_flows(read_flows(EXAMPLES / example / "flows"))
            yield Deployed(address, tokens, app, idp), client


def _sign_in_page(idp: StandInIdentityProvider) -> Starlette:
    """The stand-in identity provider's sign-in page, served to the browser:
    Ada signs in at once, and the browser goes back with the callback.

    The manager's own requests to the stand-in go through its transport, in
    memory."""

    async def authorize(request: Request) -> Response:
        callback = idp.authorize(
            str(request.url),
            sub="ada",
            name="Ada Lovelace",
            email="ada@example.com",
            email_verified=True,
        )
        return RedirectResponse(callback, status_code=302)

    return Starlette(routes=[Route("/realms/test/authorize", authorize)])


async def _sign_in_with_the_button(page: Page) -> None:
    """Click "Sign in", and wait for Ada's name at the end of the panel.

    A failure says where the page ended, and which requests failed on the way.
    """
    from playwright.async_api import expect

    failed: list[str] = []
    page.on(
        "requestfailed",
        lambda request: failed.append(
            f"{request.method} {request.url}: {request.failure}"
        ),
    )
    await page.get_by_role("button", name="Sign in").click()
    sidebar = page.get_by_role("complementary", name="Sidebar")
    try:
        await expect(sidebar.get_by_text("Ada Lovelace")).to_be_visible()
    except AssertionError as exc:
        raise AssertionError(
            f"not signed in: the page is at {page.url}; failed requests: {failed}"
        ) from exc


async def _open_signed_in(page: Page, deployed: Deployed, hash_: str) -> None:
    """Open ``hash_`` with Ada signed in, by a sign-in that returns there.

    The browser's context asks for the sign-in, and the stand-in gives the
    callback, which the page then opens.
    """
    from urllib.parse import quote

    back = quote(f"/ui/{hash_}", safe="/")
    login = await page.request.get(
        f"{deployed.address}/auth/login?return_to={back}", max_redirects=0
    )
    assert login.status == 302, await login.text()
    callback = deployed.idp.authorize(
        login.headers["location"],
        sub="ada",
        name="Ada Lovelace",
        email="ada@example.com",
        email_verified=True,
    )
    await page.goto(callback)
    await page.wait_for_url(f"{deployed.address}/ui/{hash_}")


@pytest.fixture
async def deployed(pg_schema: str) -> AsyncIterator[Deployed]:
    """The manager serving the built UI, wordplay uploaded, its default queue served.

    The ``scoring`` queue, which every run of ``word_picker_rounds`` reaches
    through its sub-flow, gets a worker only where the test wants a run to
    finish: without one, a run stays active for as long as it takes to cancel.
    """
    async with _deployment(
        pg_schema,
        "wordplay",
        queues=["default", "scoring"],
        served=["default"],
    ) as (deployment, _):
        yield deployment


@pytest.fixture
async def approving(
    pg_schema: str,
) -> AsyncIterator[tuple[Deployed, ManagerClient]]:
    """The manager serving the built UI, the approval example uploaded.

    Its ``default`` queue has a worker. Its ``editors`` queue is external:
    nobody serves it but the person in the browser.
    """
    async with _deployment(
        pg_schema,
        "approval",
        queues=["default"],
        served=["default"],
        external=["editors"],
    ) as deployment:
        yield deployment


@pytest.fixture
async def triaging(
    pg_schema: str,
) -> AsyncIterator[tuple[Deployed, ManagerClient]]:
    """The manager serving the built UI, the review_loop example uploaded.

    Its ``default`` queue has a worker, which reviews. Its ``editors`` queue
    is external: the person in the browser triages.
    """
    async with _deployment(
        pg_schema,
        "review_loop",
        queues=["default"],
        served=["default"],
        external=["editors"],
    ) as deployment:
        yield deployment


@pytest.fixture
async def routing(
    pg_schema: str,
) -> AsyncIterator[tuple[Deployed, ManagerClient]]:
    """The manager serving the built UI, the vip_booking example uploaded.

    Its one queue, ``default``, has a worker: a run goes to its end alone.
    """
    async with _deployment(
        pg_schema,
        "vip_booking",
        queues=["default"],
        served=["default"],
    ) as deployment:
        yield deployment


@pytest.fixture
async def browsing() -> AsyncIterator[tuple[Page, list[str]]]:
    """A Chromium page, and the console errors and page errors it raises."""
    playwright = pytest.importorskip("playwright.async_api")
    async with playwright.async_playwright() as driver:
        try:
            browser = await driver.chromium.launch(
                executable_path=os.environ.get("NEORC_TEST_CHROMIUM") or None
            )
        except playwright.Error as exc:  # no browser downloaded
            pytest.skip(f"no Chromium for Playwright: {str(exc).splitlines()[0]}")
        page = await browser.new_page()
        complaints: list[str] = []
        page.on(
            "console",
            lambda message: (
                complaints.append(message.text) if message.type == "error" else None
            ),
        )
        page.on("pageerror", lambda error: complaints.append(str(error)))
        try:
            yield page, complaints
        finally:
            with contextlib.suppress(Exception):
                await browser.close()


async def _start_word_picker_rounds(
    page: Page, ui_address: str, tags: str = ""
) -> None:
    from playwright.async_api import expect

    await page.goto(f"{ui_address}/ui/#/flows/word_picker_rounds")
    # The flow's steps as a graph, before any run: each loop and fan-out once.
    steps = page.get_by_label("Flow graph")
    await expect(steps.locator(".react-flow__node")).to_have_count(9)
    await expect(steps.get_by_role("link", name="word_picker")).to_be_visible()
    await page.get_by_label("sentence").fill(SENTENCE)
    await page.get_by_label("preferred_letter").fill("t")
    await page.get_by_label("requested_at").fill("2026-09-13T10:00")
    await page.get_by_label("Tags").fill(tags)
    await page.get_by_role("button", name="Start run").click()
    await page.wait_for_url(re.compile(r"#/runs/[0-9a-f-]{36}$"))


@pytest.mark.usefixtures("own_tasks_module")
async def test_a_run_is_started_watched_and_another_cancelled_in_the_browser(
    deployed: Deployed, browsing: tuple[Page, list[str]]
) -> None:
    from playwright.async_api import expect

    page, complaints = browsing
    ui_address = deployed.address
    expect.set_options(timeout=10_000)
    heading = page.get_by_role("heading", level=1)

    # Signed out, neorc's page asks for a sign-in; signing in at the identity
    # provider comes back to the screen she opened, with Ada's name at the end
    # of the panel.
    await page.goto(f"{ui_address}/ui/#/flows")
    await _sign_in_with_the_button(page)
    sidebar = page.get_by_role("complementary", name="Sidebar")
    await expect(page).to_have_url(re.compile(r"/ui/#/flows$"))
    main_nav = page.get_by_role("navigation", name="Main")
    await main_nav.get_by_role("link", name="Flows", exact=True).click()
    table = page.get_by_role("table")
    await expect(table.get_by_role("link", name="word_picker_rounds")).to_be_visible()

    # A run started from the form, with every declared input, watched to its
    # end: with a worker on the scoring queue for as long as that takes.
    async with deployed_example(
        ui_address, "wordplay", ["scoring"], scheduler=False, tokens=deployed.tokens
    ):
        await _start_word_picker_rounds(
            page, ui_address, tags="team/payments, project:web"
        )
        await expect(heading).to_contain_text("succeeded", timeout=RUN_TIMEOUT_MS)

    # The run has its tags, sorted, each a link to the runs that have it.
    tags = page.locator("dd", has=page.locator(".neorc-tags")).get_by_role("link")
    await expect(tags).to_have_text(["project:web", "team/payments"])

    # The fan-out ran a branch per word, and the results are shown.
    await expect(page.get_by_role("region", name="decorate branch 2")).to_be_visible()
    report = page.locator("li.neorc-step-task", has_text="report")
    await report.get_by_text("details").click()
    await expect(report).to_contain_text("potato**")
    await expect(report).to_contain_text("tomate**")

    # The same run as a graph: a node per step, the fan-out's branches side
    # by side, zoomable, a task's details from its node.
    await page.get_by_role("link", name="Graph").click()
    canvas = page.get_by_label("Run graph")
    await expect(canvas.get_by_text("branch 1", exact=True)).to_be_visible()
    await expect(canvas.get_by_text("branch 2", exact=True)).to_be_visible()
    await expect(canvas.locator(".react-flow__node")).to_have_count(13)
    await expect(canvas.locator(".react-flow__edge")).to_have_count(8)
    # A loop is one box, at its latest iteration; an earlier one when picked.
    shown = canvas.get_by_label("runs: iteration shown")
    await expect(shown).to_have_value("2")
    ended = "ran_enough returned true: the loop ended here"
    await expect(canvas.get_by_text(ended)).to_be_visible()
    await canvas.get_by_role("button", name="runs: previous iteration").click()
    await expect(shown).to_have_value("1")
    went_on = "ran_enough returned false: iteration 2 followed"
    await expect(canvas.get_by_text(went_on)).to_be_visible()
    await expect(canvas.locator(".react-flow__node")).to_have_count(13)
    await canvas.get_by_text("report", exact=True).click()
    panel = page.get_by_role("complementary", name="report details")
    await expect(panel).to_contain_text("potato**")
    await panel.get_by_role("button", name="Close").click()
    await expect(panel).to_have_count(0)
    # Zooming out keeps every node on the canvas, whatever the window's size.
    viewport = canvas.locator(".react-flow__viewport")
    before = await viewport.get_attribute("style")
    await canvas.get_by_role("button", name="Zoom Out").click()
    await expect(viewport).not_to_have_attribute("style", before or "")
    # And fitting the view brings them back, after the graph has changed.
    zoomed_out = await viewport.get_attribute("style")
    await canvas.get_by_role("button", name="Fit View").click()
    await expect(viewport).not_to_have_attribute("style", zoomed_out or "")
    # Back to the outline, which the next run opens with: the choice is kept.
    await page.get_by_role("link", name="Outline").click()
    await expect(page.get_by_role("region", name="decorate branch 2")).to_be_visible()

    # Another run, which cannot finish with nobody serving the scoring queue,
    # cancelled from its page.
    await _start_word_picker_rounds(page, ui_address, tags="project:api")
    await page.get_by_role("button", name="Cancel run").click()
    asking = page.get_by_role("group", name="Confirm cancelling")
    await expect(asking).to_contain_text("every active run in its tree")
    await page.get_by_role("button", name="Cancel it").click()
    await expect(heading).to_contain_text("cancelled", timeout=RUN_TIMEOUT_MS)
    await expect(page.locator("dd", has_text="cancelled by hand")).to_be_visible()

    # The runs list has both, newest first.
    await main_nav.get_by_role("link", name="Runs", exact=True).click()
    rows = page.get_by_role("row")
    await expect(rows).to_have_count(3)
    await expect(rows.nth(1)).to_contain_text("cancelled")
    await expect(rows.nth(2)).to_contain_text("succeeded")

    # A run's tag lists the runs that have it; the Tag field lists by others.
    await expect(rows.nth(1)).to_contain_text("project:api")
    await rows.nth(2).get_by_role("link", name="project:web").click()
    await expect(page).to_have_url(re.compile(r"#/runs\?tag=project%3Aweb$"))
    await expect(rows).to_have_count(2)
    await expect(rows.nth(1)).to_contain_text("succeeded")
    tag = page.get_by_label("Tag", exact=True)
    await expect(tag).to_have_value("project:web")

    async def list_by(tags: str, address: str) -> None:
        await tag.fill(tags)
        await tag.press("Enter")
        await expect(page).to_have_url(re.compile(address + "$"))

    await list_by("project:web team/payments", r"tag=project%3Aweb&tag=team%2Fpayments")
    await expect(rows).to_have_count(2)
    await expect(rows.nth(1)).to_contain_text("succeeded")
    await list_by("project:api", r"\?tag=project%3Aapi")
    await expect(rows).to_have_count(2)
    await expect(rows.nth(1)).to_contain_text("cancelled")
    # The field stays hers while the listing changes under it. Emptied key by
    # key, it lists every run, and takes what she types next.
    await expect(tag).to_be_focused()
    for _ in "project:api":
        await tag.press("Backspace")
    await expect(page).to_have_url(re.compile(r"#/runs$"))
    await expect(rows).to_have_count(3)
    await page.keyboard.type("project:web project:api")
    await expect(tag).to_have_value("project:web project:api")
    await tag.press("Enter")
    both = r"tag=project%3Aweb&tag=project%3Aapi"
    await expect(page).to_have_url(re.compile(both + "$"))
    await expect(page.get_by_text("No runs tagged")).to_be_visible()
    await tag.fill("not a tag!")
    await tag.press("Enter")
    await expect(page.get_by_role("alert")).to_contain_text("is not a tag")
    await tag.fill("")
    await expect(page).to_have_url(re.compile(r"#/runs$"))
    await expect(rows).to_have_count(3)
    # Typed and not entered, a tag is no filter yet: a slow click on a run
    # opens the run, and going back finds the runs as she left them.
    await tag.fill("urg")
    await rows.nth(2).get_by_role("link", name="word_picker_rounds").click(delay=150)
    await expect(page).to_have_url(re.compile(r"#/runs/[0-9a-f-]{36}$"))
    await expect(heading).to_contain_text("succeeded")
    await page.go_back()
    await expect(page).to_have_url(re.compile(r"#/runs$"))
    await expect(rows).to_have_count(3)

    # Signing out ends the session: the pages give way to the sign-in again,
    # and the API refuses the browser.
    await sidebar.get_by_role("button", name="Sign out").click()
    await expect(page.get_by_role("button", name="Sign in")).to_be_visible()
    refused = await page.request.get(f"{ui_address}/neorc/runs")
    assert refused.status == 401

    assert complaints == [], "the browser complained: " + "; ".join(complaints)


@pytest.mark.usefixtures("own_tasks_module")
async def test_a_person_answers_the_tasks_of_an_external_queue_in_the_browser(
    approving: tuple[Deployed, ManagerClient], browsing: tuple[Page, list[str]]
) -> None:
    """docs/specs/task-completion.md, from the page a person uses.

    The queues by kind, a queue's tasks by state, flow and time, a task with
    its inputs, the form of its step and the plain one, what the manager
    refuses, and the run going on with both answers.
    """
    from playwright.async_api import expect

    (deployed, client), (page, complaints) = approving, browsing
    ui_address = deployed.address
    expect.set_options(timeout=10_000)
    run = await client.start_run("approval", {"topic": "tea"})

    # Signed in, a person sees every queue, with its kind.
    await _open_signed_in(page, deployed, "#/queues")
    await expect(page.get_by_role("button", name="Sign out")).to_be_visible()
    await expect(page.get_by_role("button", name="Sign in")).to_have_count(0)
    await expect(page).to_have_url(re.compile(r"/ui/#/queues$"))
    rows = page.get_by_role("row")
    filters = page.get_by_role("form", name="Filters")
    await expect(rows).to_have_count(3)
    await expect(rows.nth(1)).to_contain_text("default")
    await expect(rows.nth(1)).to_contain_text("worker")
    await expect(rows.nth(2)).to_contain_text("editors")
    await expect(rows.nth(2)).to_contain_text("external")
    await filters.get_by_label("Kind").select_option("external")
    await expect(rows).to_have_count(2)
    await expect(rows.nth(1)).to_contain_text("editors")

    # The sidebar lists the queues too, below its "Queues" entry, of the kind
    # chosen there. The entry's arrow folds the list away and brings it back.
    main_nav = page.get_by_role("navigation", name="Main")
    sidebar = main_nav.get_by_role("navigation", name="Queues")
    kinds = sidebar.get_by_role("group", name="Kind of queue")
    await expect(sidebar.get_by_role("link")).to_have_count(2)
    await main_nav.get_by_role("button", name="Collapse Queues").click()
    await expect(sidebar).to_have_count(0)
    await expect(
        main_nav.get_by_role("link", name="Queues", exact=True)
    ).to_be_visible()
    await main_nav.get_by_role("button", name="Expand Queues").click()
    await expect(sidebar.get_by_role("link")).to_have_count(2)
    await kinds.get_by_role("button", name="worker").click()
    await expect(sidebar.get_by_role("link")).to_have_text(["default"])
    await kinds.get_by_role("button", name="external").click()
    await expect(sidebar.get_by_role("link")).to_have_text(["editors"])
    await kinds.get_by_role("button", name="all").click()
    await sidebar.get_by_role("link", name="editors").click()

    # The queue's pending tasks, once a worker has written the draft.
    await expect(page.get_by_role("heading", level=1)).to_contain_text("editors")
    await expect(filters.get_by_label("State")).to_have_value("pending")
    await expect(filters.get_by_label("Flow")).to_have_value("")
    await expect(filters.get_by_label("Changed in the last")).to_have_value("24h")
    await expect(rows).to_have_count(3, timeout=RUN_TIMEOUT_MS)
    await expect(rows.nth(1)).to_contain_text("approval")
    await filters.get_by_label("Flow").select_option("approval")
    await expect(page).to_have_url(re.compile(r"flow=approval"))
    await expect(rows).to_have_count(3)

    # A task with a form: its inputs, and the form of its step.
    await page.get_by_role("link", name=re.compile("review_draft")).click()
    panel = page.get_by_role("complementary", name="Task")
    await expect(panel).to_contain_text("review-draft")
    await expect(panel).to_contain_text("A first draft about tea.")
    form = panel.get_by_role("form", name="Complete review_draft")
    await expect(form.get_by_label("Approve")).to_be_checked()
    await form.get_by_label("Ask for changes").check()
    # The form's own check, said before anything is sent.
    await form.get_by_label("Comment for the author").fill("x" * 501)
    await form.get_by_role("button", name="Complete").click()
    await expect(form.get_by_role("alert")).to_have_text(
        "Comment for the author: Keep the comment under 500 characters."
    )
    # What the form cannot submit, the manager refuses, and the task waits.
    await form.get_by_role("button", name="Edit as JSON").click()
    await form.get_by_label("Result as JSON").fill('{"decision": "later"}')
    await form.get_by_role("button", name="Complete").click()
    await expect(form.get_by_role("alert")).to_contain_text("no field 'comment'")
    await form.get_by_role("button", name="Back to the form").click()
    await form.get_by_label("Comment for the author").fill("Shorter, please.")
    await form.get_by_role("button", name="Complete").click()
    await expect(panel.locator("[data-status]")).to_have_attribute(
        "data-status", "succeeded"
    )
    await expect(panel).to_contain_text("Shorter, please.")
    await expect(form).to_have_count(0)
    await expect(rows).to_have_count(2)  # it left the pending tasks

    # A task with no form: a text is the answer.
    await page.get_by_role("link", name=re.compile("suggest_title")).click()
    plain = panel.get_by_role("form", name="Complete suggest_title")
    await plain.get_by_role("button", name="Complete").click()
    await expect(plain.get_by_role("alert")).to_have_text("Write an answer.")
    await plain.get_by_label("Answer").fill("On tea")
    await plain.get_by_role("button", name="Complete").click()
    await expect(panel.locator("[data-status]")).to_have_attribute(
        "data-status", "succeeded"
    )
    await expect(page.get_by_text("No pending task of approval")).to_be_visible()

    # The run went on with both answers.
    await panel.get_by_role("link", name=str(run.id)[:8]).click()
    heading = page.get_by_role("heading", level=1)
    await expect(heading).to_contain_text("succeeded", timeout=RUN_TIMEOUT_MS)
    finished = await client.get_run(run.id)
    assert finished.output == (
        "Not published. The editor asked for changes: Shorter, please."
    )

    # Every state, and further back: the two answers, the latest first.
    await page.goto(f"{ui_address}/ui/#/queues/editors")
    await filters.get_by_label("State").select_option("all")
    await expect(rows).to_have_count(3)
    await expect(rows.nth(1)).to_contain_text("suggest_title")
    await expect(rows.nth(1)).to_contain_text("succeeded")
    await filters.get_by_label("Changed in the last").select_option("1y")
    await expect(page).to_have_url(re.compile(r"window=1y"))
    await expect(rows).to_have_count(3)
    await filters.get_by_label("State").select_option("failed")
    await expect(page.get_by_text("No failed task")).to_be_visible()

    # A worker queue's tasks are listed and read, with no form to complete.
    await sidebar.get_by_role("link", name="default").click()
    await expect(heading).to_contain_text("default")
    await filters.get_by_label("State").select_option("succeeded")
    await expect(rows).to_have_count(3)
    await page.get_by_role("link", name=re.compile("write_draft")).click()
    await expect(panel).to_contain_text("A first draft about tea.")
    await expect(panel.get_by_role("form")).to_have_count(0)

    # A run that ends takes its waiting tasks with it: the list drops them,
    # and the task that was open loses its form.
    ended = await client.start_run("approval", {"topic": "coffee"})
    await page.goto(f"{ui_address}/ui/#/queues/editors")
    await expect(rows).to_have_count(3, timeout=RUN_TIMEOUT_MS)
    await page.get_by_role("link", name=re.compile("review_draft")).click()
    await expect(panel.get_by_role("form")).to_be_visible()
    await client.cancel_run(ended.id)
    await expect(panel).to_contain_text("Its run ended (cancelled: cancelled by hand)")
    await expect(panel.get_by_role("form")).to_have_count(0)
    await expect(page.get_by_text("No pending task")).to_be_visible()

    # The browser's console names the one completion the manager refused.
    assert len(complaints) == 1 and "status of 422" in complaints[0], complaints


@pytest.mark.usefixtures("own_tasks_module")
async def test_a_person_triages_a_list_of_issues_in_the_browser(
    triaging: tuple[Deployed, ManagerClient], browsing: tuple[Page, list[str]]
) -> None:
    """docs/architecture/forms.md, a task with a form that reads its inputs.

    One card per issue of the review, a bar of three buttons in each, and
    Re-work and Ready to complete the task: twice, as the loop goes round.
    """
    from playwright.async_api import expect

    (deployed, client), (page, complaints) = triaging, browsing
    ui_address = deployed.address
    expect.set_options(timeout=10_000)
    run = await client.start_run("review_loop", {"change": "Add a retry"})

    await _open_signed_in(page, deployed, "#/queues/editors")
    await expect(page.get_by_role("button", name="Sign out")).to_be_visible()
    rows = page.get_by_role("row")
    panel = page.get_by_role("complementary", name="Task")
    await expect(rows).to_have_count(2, timeout=RUN_TIMEOUT_MS)

    # The first round: the review's issues, one card each, read from the
    # task's input.
    await page.get_by_role("link", name=re.compile("triage")).click()
    form = panel.get_by_role("form", name="Complete triage")
    await expect(form).to_contain_text("The review of 'Add a retry' found 3 issues.")
    cards = form.get_by_role("article")
    await expect(cards).to_have_count(3)
    await expect(cards.nth(0)).to_contain_text("blocker")
    await expect(cards.nth(0)).to_contain_text("Crash on empty input")
    await expect(cards.nth(0)).to_contain_text("a.py:9")
    await expect(cards.nth(2)).to_contain_text("Typo in a docstring")
    # Re-work and Ready complete the task: the form has no other button.
    await expect(form.get_by_role("button", name="Complete")).to_have_count(0)
    # Every issue needs a decision, before anything is sent.
    first = cards.nth(0).get_by_role("group", name="Decision")
    await first.get_by_role("button", name="Fix").click()
    await expect(first.get_by_role("button", name="Fix")).to_have_attribute(
        "aria-pressed", "true"
    )
    await form.get_by_role("button", name="Ready").click()
    await expect(form.get_by_role("alert")).to_have_text("Decision, item 2: choose one")
    # What the form cannot submit, the manager refuses: a decision per item.
    await form.get_by_role("button", name="Edit as JSON").click()
    await form.get_by_label("Result as JSON").fill(
        '{"decision": ["fix"], "verdict": "ready"}'
    )
    await form.get_by_role("button", name="Complete").click()
    await expect(form.get_by_role("alert")).to_contain_text(
        "field 'decision' has 1 values, and /inputs/review/issues has 3 items"
    )
    await form.get_by_role("button", name="Back to the form").click()
    for card, decision in zip(range(3), ["Defer", "Defer", "Discard"], strict=True):
        bar = cards.nth(card).get_by_role("group", name="Decision")
        await bar.get_by_role("button", name=decision).click()
    await form.get_by_role("button", name="Re-work").click()
    await expect(panel.locator("[data-status]")).to_have_attribute(
        "data-status", "succeeded"
    )
    await expect(panel).to_contain_text('"verdict": "rework"')

    # Re-work starts another round, with a task of its own.
    await expect(rows).to_have_count(2, timeout=RUN_TIMEOUT_MS)
    await page.get_by_role("link", name=re.compile("triage")).click()
    await expect(cards).to_have_count(3)
    for card, decision in zip(range(3), ["Fix", "Fix", "Discard"], strict=True):
        bar = cards.nth(card).get_by_role("group", name="Decision")
        await bar.get_by_role("button", name=decision).click()
    await form.get_by_role("button", name="Ready").click()
    await expect(panel.locator("[data-status]")).to_have_attribute(
        "data-status", "succeeded"
    )

    # Ready ends the loop, and the run goes on with the triage. The task was
    # a round's, a sub-flow's run; the run started is the loop's.
    await page.goto(f"{ui_address}/ui/#/runs/{run.id}")
    heading = page.get_by_role("heading", level=1)
    await expect(heading).to_contain_text("succeeded", timeout=RUN_TIMEOUT_MS)
    finished = await client.get_run(run.id)
    assert finished.output == (
        "Ready after 2 rounds: 2 to fix, 0 deferred, 1 discarded."
    )

    # The browser's console names the one completion the manager refused.
    assert len(complaints) == 1 and "status of 422" in complaints[0], complaints


@pytest.mark.usefixtures("own_tasks_module")
async def test_a_switch_shows_its_cases_and_the_one_a_run_chose_in_the_browser(
    routing: tuple[Deployed, ManagerClient], browsing: tuple[Page, list[str]]
) -> None:
    """docs/specs/switch.md, on a flow's page and on the pages of two runs.

    A switch is a box holding a box per case. A run says which case it chose,
    in the outline and in the graph, and the other case stays as it was.
    """
    from playwright.async_api import expect

    (deployed, client), (page, complaints) = routing, browsing
    ui_address = deployed.address
    expect.set_options(timeout=10_000)
    vip = await client.start_run("vip_booking", {"booking_id": 2})
    other = await client.start_run("vip_booking", {"booking_id": 1})
    for run in (vip, other):
        await examples.wait_for_run(client, run.id, timeout=RUN_TIMEOUT_MS / 1000)

    # The flow's page: the switch, its two cases, and the steps of each.
    await _open_signed_in(page, deployed, "#/flows/vip_booking")
    await expect(page.get_by_role("button", name="Sign out")).to_be_visible()
    steps = page.get_by_label("Flow graph")
    await expect(steps.locator(".react-flow__node")).to_have_count(8)
    await expect(steps.locator(".react-flow__edge")).to_have_count(7)
    await expect(steps.get_by_text("switch on tasks.check_vip")).to_be_visible()
    await expect(steps.get_by_text("case, output tasks.send_gift")).to_be_visible()
    await expect(steps.get_by_text("case, no output")).to_be_visible()
    # A definition has no run: no case is chosen, and none is said not to be.
    await expect(steps.get_by_text("not chosen yet")).to_have_count(0)

    # The VIP's run, as an outline: the gift's case chosen, its tasks done.
    await page.goto(f"{ui_address}/ui/#/runs/{vip.id}")
    heading = page.get_by_role("heading", level=1)
    await expect(heading).to_contain_text("succeeded")
    is_vip = page.get_by_role("region", name="route case is_vip")
    not_vip = page.get_by_role("region", name="route case not_vip")
    await expect(is_vip.get_by_role("heading").first).to_have_text(
        "case is_vip · chosen · output tasks.send_gift"
    )
    await expect(not_vip.get_by_role("heading")).to_have_text(
        "case not_vip · not chosen · no output"
    )
    await expect(not_vip).to_contain_text("no steps")
    gift = is_vip.locator("li.neorc-step-task", has_text="send_gift")
    await gift.get_by_text("details").click()
    await expect(gift).to_contain_text("champagne is on its way to Grace")
    confirm = page.locator("li.neorc-step-task", has_text="confirm")
    await confirm.get_by_text("details").click()
    await expect(confirm).to_contain_text("switches.route")

    # The same run as a graph: the switch says its case, each case whether
    # it is the one, and the switch feeds the step that reads its output.
    await page.get_by_role("link", name="Graph").click()
    canvas = page.get_by_label("Run graph")
    await expect(canvas.locator(".react-flow__node")).to_have_count(8)
    await expect(canvas.locator(".react-flow__edge")).to_have_count(7)
    await expect(canvas.get_by_text("case is_vip", exact=True)).to_be_visible()
    await expect(canvas.get_by_text("chosen", exact=True)).to_be_visible()
    await expect(canvas.get_by_text("not chosen", exact=True)).to_be_visible()
    await canvas.get_by_text("send_gift", exact=True).click()
    panel = page.get_by_role("complementary", name="send_gift details")
    await expect(panel).to_contain_text("champagne is on its way to Grace")
    await panel.get_by_role("button", name="Close").click()

    # The other booking's run: the other case, and the gift's tasks never
    # published. The graph is still chosen: the choice of view is kept.
    await page.goto(f"{ui_address}/ui/#/runs/{other.id}")
    await expect(heading).to_contain_text("succeeded")
    await expect(canvas.get_by_text("case not_vip", exact=True)).to_be_visible()
    await page.get_by_role("link", name="Outline").click()
    await expect(not_vip.get_by_role("heading")).to_have_text(
        "case not_vip · chosen · no output"
    )
    await expect(is_vip.get_by_role("heading").first).to_have_text(
        "case is_vip · not chosen · output tasks.send_gift"
    )
    await expect(is_vip.get_by_text("not published")).to_have_count(2)
    await expect(page.locator("h2:text-is('Output') + pre")).to_have_text(
        '"Booking 1 is confirmed."'
    )

    assert complaints == [], "the browser complained: " + "; ".join(complaints)
