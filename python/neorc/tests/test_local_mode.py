# Copyright 2026 The neorc Authors
# SPDX-License-Identifier: Apache-2.0

"""Standalone neorc in the local mode: one person, at this machine.

The local mode is for development. It needs no configuration and no sign-in:
every request to the manager's loopback address is that person's, and so are
those of the workers they start beside it.
"""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from conftest import free_port, started

from neorc import _cli
from neorc.manager import build_app, local_access

LOCAL = "http://127.0.0.1:8000"


async def test_the_person_at_the_machine_and_a_worker_reach_the_manager(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "neorc.db"
    app = build_app(database_file=path, access=local_access(port=8000), ui=False)

    async with (
        started(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=LOCAL
        ) as client,
    ):
        session = (await client.get("/auth/session")).json()
        flows = await client.get("/neorc/flows")
        # The command, beside the running backend, as a person types it.
        declare = ["queues", "declare", "default", "--kind", "worker"]
        declare += ["--database-file", str(path)]
        assert await asyncio.to_thread(_cli.main, declare) == 0
        capsys.readouterr()
        # A worker on this machine sends no token.
        definitions = await client.get("/neorc/queues/default/tasks")
        declared = await client.put("/neorc/queues/reviews", json={"kind": "external"})

    assert session["local"] is True
    assert session["principal"]["kind"] == "person"
    assert {"resource": "*", "action": "*"} in session["permissions"]
    assert flows.json() == {"flows": []}
    assert definitions.json() == {"tasks": []}
    assert declared.status_code == 201


async def test_a_page_of_another_site_does_not_reach_the_local_manager(
    tmp_path: Path,
) -> None:
    """Nobody signs in, so where a request comes from is all there is to check."""
    app = build_app(
        database_file=tmp_path / "neorc.db", access=local_access(port=8000), ui=False
    )

    async with (
        started(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=LOCAL
        ) as client,
    ):
        by_another_name = await client.get(
            "/neorc/flows", headers={"host": "evil.example:8000"}
        )
        from_another_site = await client.put(
            "/neorc/queues/reviews",
            json={"kind": "external"},
            headers={"origin": "https://evil.example"},
        )
        from_its_own_page = await client.put(
            "/neorc/queues/reviews",
            json={"kind": "external"},
            headers={"origin": LOCAL},
        )

    assert by_another_name.status_code == 403
    assert by_another_name.json()["error"] == "WrongHost"
    assert from_another_site.status_code == 403
    assert from_another_site.json()["error"] == "CrossOrigin"
    assert from_its_own_page.status_code == 201


def test_the_local_mode_serves_a_loopback_address_alone() -> None:
    with pytest.raises(SystemExit, match="loopback address alone"):
        _cli.main(["manager", "start", "--local", "--host", "0.0.0.0", "--no-ui"])


def test_a_start_by_hand_serves_the_person_with_no_sign_in(tmp_path: Path) -> None:
    """The command, in a process of its own, as a person starts it."""
    port = free_port()
    command = Path(sys.executable).with_name("neorc")
    process = subprocess.Popen(
        [
            str(command),
            *("manager", "start", "--local", "--port", str(port), "--no-ui"),
            *("--database-file", str(tmp_path / "neorc.db")),
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        env={**os.environ, "NEORC_ACCESS_CONFIG": ""},
    )
    try:
        assert process.stdout is not None
        assert process.stdout.readline().strip() == "ready"
        with httpx.Client(timeout=10) as browser:
            flows = browser.get(f"http://127.0.0.1:{port}/neorc/flows")
            session = browser.get(f"http://127.0.0.1:{port}/auth/session")
    finally:
        process.send_signal(signal.SIGTERM)
        process.wait(timeout=30)

    assert flows.json() == {"flows": []}
    assert session.json()["local"] is True
    assert process.returncode == 0
