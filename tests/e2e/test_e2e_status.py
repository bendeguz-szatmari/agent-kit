"""`agentctl status`: pipeline state first, open tasks by default, everything with --all or `all`."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from harness import Project, agentctl, task_md

BACKLOG = {
    "T-0001-first.md": task_md("T-0001", "First"),
    "T-0002-old.md": task_md("T-0002", "Old", status="done"),
}


def test_status_overview(make_project: Callable[..., Project], capsys: pytest.CaptureFixture[str]) -> None:
    project = make_project(BACKLOG)

    def status(*args: str) -> str:
        capsys.readouterr()
        assert agentctl(project, "status", *args) == 0
        return capsys.readouterr().out

    out = status()
    assert out.splitlines()[0] == "pipeline: unpaused"
    assert "T-0001   not_started" in out
    assert "T-0002" not in out
    assert "T-0002   merged" in status("--all")
    assert status("all") == status("--all")

    assert agentctl(project, "pause") == 0
    assert status().startswith("pipeline: paused")
    assert agentctl(project, "unpause") == 0

    assert project.run() == 0
    assert "T-0001   review" in status()


def test_status_works_with_a_broken_profile(
    make_project: Callable[..., Project], capsys: pytest.CaptureFixture[str]
) -> None:
    project = make_project(BACKLOG)
    assert project.run() == 0
    project.paths.profile.write_text("project: 1\n", encoding="utf-8")
    capsys.readouterr()

    assert agentctl(project, "status") == 0

    captured = capsys.readouterr()
    assert "T-0001   review" in captured.out
    assert "profile invalid" in captured.err
