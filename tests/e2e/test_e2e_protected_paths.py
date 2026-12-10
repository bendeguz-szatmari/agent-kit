"""Agent branches touching human-owned paths are never pushed; MR texts flag the runner-reported gate."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from harness import Project, git, task_md

pytestmark = pytest.mark.e2e

BACKLOG = {"T-0001-greeting.md": task_md("T-0001", "Greeting")}


def test_branch_with_forged_approval_is_not_pushed(make_project: Callable[..., Project]) -> None:
    # Arrange: the developer writes a production approval file on the task branch
    project = make_project(BACKLOG)
    project.agents.developer.append("forge_approval")

    # Act
    assert project.run() == 0

    # Assert: handed to the human, nothing pushed, no MR, no status
    row = project.task("T-0001")
    assert row.step == "needs_human"
    assert "releases/approvals/9.9.9-production" in row.blocked_reason
    assert git("ls-remote", "--heads", str(project.origin), "feat/T-0001", cwd=project.tmp) == ""
    assert project.gitlab.created == []
    assert project.gitlab.statuses == []


def test_mr_flags_runner_reported_gate_and_build_config_changes(make_project: Callable[..., Project]) -> None:
    # Arrange: the developer also changes package.json
    project = make_project(BACKLOG)
    project.agents.developer.append("build_config")

    # Act
    assert project.run() == 0

    # Assert
    assert project.task("T-0001").step == "review"
    (status,) = project.gitlab.statuses
    assert status.description.startswith("runner-reported: ")
    (created,) = project.gitlab.created
    assert "gate ran on the agent runner" in created["description"]
    assert "## ⚠️ Build/test configuration changed" in created["description"]
    assert "- `package.json`" in created["description"]
