"""Every run gets its own temp dir below the runner root."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from agentkit import runnerwork
from agentkit.runnerwork import TEMP_MAX_AGE_SECONDS, run_temp_dir


def test_temp_dir_is_set_and_removed(tmp_path: Path) -> None:
    with run_temp_dir(tmp_path, {"HOME": "/h"}) as env:
        path = Path(env["TMPDIR"])
        assert path.is_relative_to(tmp_path)
        assert path.stat().st_mode & 0o777 == 0o700
        assert env["CLAUDE_CODE_TMPDIR"] == str(path)
        assert env["HOME"] == "/h"
        (path / "download").mkdir(mode=0o500)
    assert not path.exists()


def test_a_configured_tmpdir_wins(tmp_path: Path) -> None:
    with run_temp_dir(tmp_path, {"TMPDIR": "/elsewhere"}) as env:
        assert env == {"TMPDIR": "/elsewhere"}
    assert list(tmp_path.iterdir()) == []


def test_leftovers_of_killed_runs_are_removed_when_old(tmp_path: Path) -> None:
    stale, recent = tmp_path / ".tmp" / "run-stale", tmp_path / ".tmp" / "run-recent"
    stale.mkdir(parents=True)
    recent.mkdir()
    before = time.time() - TEMP_MAX_AGE_SECONDS - 60
    os.utime(stale, (before, before))

    with run_temp_dir(tmp_path, {}):
        assert not stale.exists()
        assert recent.exists()


def test_a_failed_cleanup_does_not_fail_the_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(path: Path) -> None:
        raise PermissionError(f"owned by a container: {path}")

    monkeypatch.setattr(runnerwork, "remove_tree", refuse)
    with run_temp_dir(tmp_path, {}) as env:
        assert env["TMPDIR"]
