"""§11.3: one task end to end, and kill/resume."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from harness import AGENT_EMAIL, STATUS_NAME, Killed, Project, git, task_md

pytestmark = pytest.mark.e2e

BACKLOG = {"T-0001-greeting.md": task_md("T-0001", "Greeting")}


def test_one_task_end_to_end(make_project: Callable[..., Project]) -> None:
    # Arrange: QA fails once, then the gate is red once (FAIL_LINT committed by developer round 2)
    project = make_project(BACKLOG)
    project.agents.qa.extend(["FAIL", "PASS", "PASS"])
    project.agents.developer.extend(["ok", "fail_lint", "ok"])

    # Act
    assert project.run() == 0

    # Assert: the pipeline went planning → designing → developing ⇄ testing → gating ⇄ developing → review
    assert project.agents.roles() == [
        "po", "architect", "developer", "qa", "developer", "qa", "developer", "qa"
    ]  # fmt: skip
    row = project.task("T-0001")
    assert row.step == "review"
    assert row.qa_round == 2  # one QA FAIL + one red gate
    assert row.gate_result == "success"
    head = project.origin_sha("refs/heads/feat/T-0001")
    assert row.head_sha == head
    assert git("show", "-s", "--format=%ae", head, cwd=project.origin) == AGENT_EMAIL
    assert git("show", f"{head}:specs/T-0001/gate-report.md", cwd=project.origin).startswith("# Gate report")

    # commit status: exactly the pushed head, success, gate status name
    assert [(s.sha, s.state, s.name, s.ref) for s in project.gitlab.statuses] == [
        (head, "success", STATUS_NAME, "feat/T-0001")
    ]
    assert "lint ✓" in project.gitlab.statuses[0].description
    # MR with the human reviewer and a description built from the specs
    (created,) = project.gitlab.created
    assert created["source"] == "feat/T-0001"
    assert created["target"] == "main"
    assert created["reviewer"] == "alice"
    assert "## Acceptance criteria" in created["description"]
    assert "## QA report" in created["description"]
    assert row.mr_iid == 1
    # notifications: gate red after QA pass, then ready for review (log channel)
    assert len(project.sent("gate failed after QA PASS")) == 1
    (ready,) = project.sent("ready for review")
    assert ready.target == "log"

    # Act: the human merges the MR
    merge_sha = project.merge_into_main("feat/T-0001")
    project.gitlab.set_state(1, "merged", merge_sha)
    assert project.run() == 0

    # Assert: merged, worktree removed, backlog done on main, nothing new started
    assert project.task("T-0001").step == "merged"
    assert not project.paths.worktree("T-0001").exists()
    assert "status: done" in project.read_main("backlog/T-0001-greeting.md")
    assert project.agents.roles().count("po") == 1


def test_killed_run_resumes_at_recorded_step(make_project: Callable[..., Project]) -> None:
    # Arrange: the developer "kills" the orchestrator mid-run
    project = make_project(BACKLOG)
    project.agents.developer.extend(["kill"])

    # Act
    with pytest.raises(Killed):
        project.run()

    # Assert: the checkpoint is at developing (design already committed on the branch)
    assert project.task("T-0001").step == "developing"
    assert project.agents.roles() == ["po", "architect", "developer"]

    # Act: the next cron run
    assert project.run() == 0

    # Assert: resumed at developing; po/architect not re-run
    assert project.agents.roles() == ["po", "architect", "developer", "developer", "qa"]
    assert project.task("T-0001").step == "review"
    assert len(project.gitlab.created) == 1


def test_task_not_started_when_po_writes_story_to_wrong_path(make_project: Callable[..., Project]) -> None:
    # Arrange: the po selects T-0001 but writes specs/selection/story.md (seen with a real model)
    project = make_project(BACKLOG)
    project.agents.po.append("wrong_path")

    # Act
    project.run()

    # Assert: no task row, no feat branch; the next run selects again
    with pytest.raises(AssertionError):
        project.task("T-0001")
    assert project.agents.roles().count("po") >= 1
