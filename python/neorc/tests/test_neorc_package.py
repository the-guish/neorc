# Copyright 2026 The neorc Authors
# SPDX-License-Identifier: Apache-2.0

import importlib
import importlib.metadata
from importlib.metadata import PackageNotFoundError, version

import pytest

import neorc


def test_version_matches_distribution_metadata() -> None:
    assert neorc.__version__ == version("neorc")


def test_imports_without_distribution_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    def not_installed(name: str) -> str:
        raise PackageNotFoundError(name)

    monkeypatch.setattr(importlib.metadata, "version", not_installed)
    try:
        assert importlib.reload(neorc).__version__ == "0+unknown"
    finally:
        monkeypatch.undo()
        importlib.reload(neorc)


def test_depends_on_neorc_core() -> None:
    import neorc_core

    assert neorc_core.__version__


def test_the_default_policy_is_read_without_a_manager() -> None:
    policy = neorc.default_policy(["default"])

    assert "p, neorc/user, neorc/runs, start\n" in policy
    assert "p, neorc/worker/default, neorc/queue/default, work\n" in policy


def test_the_package_imports_nothing_of_the_manager() -> None:
    """A worker's host installs no manager extra: no FastAPI, no oneberth-access."""
    import subprocess
    import sys

    guarded = ("fastapi", "oneberth_access", "starlette")
    code = (
        "import neorc, sys; "
        f"print(sorted(m for m in sys.modules if m.split('.')[0] in {guarded!r}))"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )

    assert out.stdout.strip() == "[]"
