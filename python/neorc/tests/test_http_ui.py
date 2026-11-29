# Copyright 2026 The neorc Authors
# SPDX-License-Identifier: Apache-2.0

"""The web UI served beside the API, from a stand-in assets directory.

The manager serves the UI it is given under ``/ui/``, with its security
headers; ``neorc manager start`` gives it the built UI.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from conftest import PUBLIC_URL, running, served

from neorc.manager._app import CONTENT_SECURITY_POLICY
from neorc_core import Manager


@pytest.fixture
def static(tmp_path: Path) -> Path:
    """What a build leaves: an index.html naming a hashed asset."""
    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text(
        '<!doctype html><script type="module" src="./assets/index-abc123.js">'
        "</script><div id=root></div>"
    )
    (tmp_path / "assets" / "index-abc123.js").write_text("console.log('ui')")
    return tmp_path


@pytest.fixture
async def http(manager: Manager, static: Path) -> AsyncIterator[httpx.AsyncClient]:
    app = served(manager, ui=static)
    async with (
        running(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=PUBLIC_URL
        ) as client,
    ):
        yield client


async def test_the_ui_is_served_at_its_prefix_and_the_root_leads_there(
    http: httpx.AsyncClient,
) -> None:
    root = await http.get("/")
    bare = await http.get("/ui")
    index = await http.get("/ui/")
    asset = await http.get("/ui/assets/index-abc123.js")
    missing = await http.get("/ui/assets/nothing.js")

    assert root.status_code == 307 and root.headers["location"] == "/ui/"
    assert bare.status_code == 307 and bare.headers["location"].endswith("/ui/")
    assert index.status_code == 200
    assert index.text.startswith("<!doctype html>")
    assert asset.status_code == 200 and asset.text == "console.log('ui')"
    assert missing.status_code == 404


async def test_hashed_assets_are_immutable_and_the_page_is_not(
    http: httpx.AsyncClient,
) -> None:
    index = await http.get("/ui/")
    asset = await http.get("/ui/assets/index-abc123.js")

    assert index.headers["cache-control"] == "no-cache"
    assert asset.headers["cache-control"] == "public, max-age=31536000, immutable"


async def test_the_ui_and_the_api_carry_the_security_headers(
    http: httpx.AsyncClient,
) -> None:
    for path in ("/ui/", "/ui/assets/index-abc123.js", "/neorc/runs"):
        response = await http.get(path)

        assert sorted(response.headers.get_list("content-security-policy")) == [
            CONTENT_SECURITY_POLICY,
            "frame-ancestors 'none'",
        ]
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["referrer-policy"] == "same-origin"


async def test_without_a_ui_the_api_stands_alone(manager: Manager) -> None:
    app = served(manager)
    async with (
        running(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=PUBLIC_URL
        ) as http,
    ):
        assert (await http.get("/ui/")).status_code == 404
        assert (await http.get("/health")).status_code == 200


async def test_a_directory_without_index_html_is_refused(
    manager: Manager, tmp_path: Path
) -> None:
    with pytest.raises(FileNotFoundError, match=r"index\.html"):
        served(manager, ui=tmp_path)
