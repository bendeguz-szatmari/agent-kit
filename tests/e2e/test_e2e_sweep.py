"""Every run removes old runner leftovers, which also retries failed cleanups."""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from harness import Project, task_md

from agentkit import db
from agentkit.runnerwork import STALE_AGE_SECONDS, Workspace

pytestmark = pytest.mark.e2e


def old_clone(project: Project, name: str) -> Path:
    path = project.runner_clone / name
    path.mkdir(parents=True, exist_ok=True)
    before = time.time() - STALE_AGE_SECONDS - 60
    os.utime(path, (before, before))
    return path


def add_task(project: Project, task_id: str, step: str) -> None:
    conn = db.open_db(project.paths.db)
    try:
        now = "2026-01-01T00:00:00Z"
        db.save_task(conn, db.TaskRow(id=task_id, step=step, created_at=now, updated_at=now))
    finally:
        conn.close()


def test_a_failed_cleanup_after_the_merge_is_retried(
    make_project: Callable[..., Project], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Arrange: a task in review whose clone cannot be removed when the MR is merged
    project = make_project({"T-0001-greeting.md": task_md("T-0001", "Greeting")})
    assert project.run() == 0
    assert project.task("T-0001").step == "review"
    project.forge.set_state(1, "merged", project.merge_into_main("feat/T-0001"))

    def refuse(self: Workspace, workspace: str) -> bool:
        raise PermissionError(f"owned by a container: {workspace}")

    with monkeypatch.context() as patch:
        patch.setattr(Workspace, "cleanup", refuse)
        assert project.run() == 0
    assert project.task("T-0001").step == "merged"
    clone = project.runner_clone / "T-0001"
    assert clone.exists()

    # Act
    old_clone(project, "T-0001")
    assert project.run() == 0

    # Assert
    assert not clone.exists()


def test_only_workspaces_nobody_needs_are_removed(make_project: Callable[..., Project]) -> None:
    project = make_project({})
    add_task(project, "T-0007", "needs_human")
    add_task(project, "T-0008", "dropped")
    stopped, dropped = old_clone(project, "T-0007"), old_clone(project, "T-0008")
    killed_gate = old_clone(project, "exec-0a1b2c")

    assert project.run() == 0

    assert stopped.exists()
    assert not dropped.exists()
    assert not killed_gate.exists()


def test_a_failing_sweep_does_not_fail_the_run(
    make_project: Callable[..., Project], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def refuse(self: Workspace, keep: object) -> None:
        raise PermissionError("no access")

    monkeypatch.setattr(Workspace, "sweep", refuse)
    project = make_project({})

    assert project.run() == 0

    assert "runner sweep failed" in caplog.text
