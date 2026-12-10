"""Planning features: `agentctl promote` (human commit on the default branch) and `agentctl report`."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from harness import HUMAN_EMAIL, Project, agentctl, git, task_md

pytestmark = pytest.mark.e2e

VERSION = "1.0.0"
MILESTONES = f"# Milestones\n\n## {VERSION}: First release\nExit criteria:\n- The greeting is live\n"


def _log(project: Project, fmt: str) -> list[str]:
    return git("log", f"--format={fmt}", "main", cwd=project.origin).splitlines()


def test_promote_sets_idea_tasks_to_todo_as_the_human(make_project: Callable[..., Project]) -> None:
    # Arrange: two idea tasks and one done task in the milestone, one idea task outside it
    project = make_project(
        {
            "MILESTONES.md": MILESTONES + "\n## 2.0.0: Later\nExit criteria:\n- later\n",
            "T-0001-a.md": task_md("T-0001", "A", status="idea", milestone=VERSION),
            "T-0002-b.md": task_md("T-0002", "B", status="idea", milestone=VERSION),
            "T-0003-c.md": task_md("T-0003", "C", status="done", milestone=VERSION),
            "T-0004-d.md": task_md("T-0004", "D", status="idea", milestone="2.0.0"),
        }
    )
    commits_before = len(_log(project, "%H"))

    # Act: the done task named explicitly is refused (skipped), the milestone's idea tasks are promoted
    code = agentctl(project, "promote", VERSION, "T-0003", "--yes")

    # Assert: one commit by the human on main, only the idea tasks of the milestone changed
    assert code == 0
    assert len(_log(project, "%H")) == commits_before + 1
    assert _log(project, "%ae")[0] == HUMAN_EMAIL
    assert "status: todo" in project.read_main("backlog/T-0001-a.md")
    assert "status: todo" in project.read_main("backlog/T-0002-b.md")
    assert "status: done" in project.read_main("backlog/T-0003-c.md")
    assert "status: idea" in project.read_main("backlog/T-0004-d.md")


def test_promote_refuses_when_nothing_is_an_idea(make_project: Callable[..., Project]) -> None:
    # Arrange
    project = make_project({"T-0001-a.md": task_md("T-0001", "A", status="todo")})
    commits_before = len(_log(project, "%H"))

    # Act
    code = agentctl(project, "promote", "T-0001", "--yes")

    # Assert: nothing committed
    assert code != 0
    assert len(_log(project, "%H")) == commits_before


def test_report_after_merge_shows_done_task_with_qa_results_and_staging_checklist(
    make_project: Callable[..., Project], tmp_path: Path
) -> None:
    # Arrange: one task through the stub pipeline, merged by the human
    project = make_project(
        {
            "MILESTONES.md": MILESTONES,
            "T-0001-greeting.md": task_md("T-0001", "Greeting", milestone=VERSION),
        }
    )
    assert project.run() == 0
    assert project.task("T-0001").step == "review"
    merge_sha = project.merge_into_main("feat/T-0001")
    project.gitlab.set_state(1, "merged", merge_sha)
    assert project.run() == 0
    assert project.task("T-0001").step == "merged"
    out = tmp_path / "report.md"

    # Act
    code = agentctl(project, "report", VERSION, "--out", str(out))

    # Assert: done, criteria with QA result, and the staging checklist
    assert code == 0
    text = out.read_text(encoding="utf-8")
    assert f"## {VERSION}: First release" in text
    assert "- The greeting is live" in text
    assert "Progress: 1/1 done" in text
    assert "| T-0001 | Greeting | done | 0 | success |" in text
    assert "- AC-1 **PASS**: app.txt mentions the task" in text
    checklist = text.split("### Check on staging before approving production", 1)[1]
    assert "**T-0001 Greeting**" in checklist
    assert "- [ ] AC-1: app.txt mentions the task" in checklist
    # the milestone is complete, so the release MR was opened and carries the same checklist
    assert f"- Release {VERSION}: release_mr_open" in text
    release_mr = project.gitlab.mr_for(f"release/{VERSION}")
    description = next(c["description"] for c in project.gitlab.created if c["source"] == release_mr.source_branch)
    assert "## Check on staging before approving production" in description
    assert "- [ ] AC-1: app.txt mentions the task" in description


def test_report_rejects_an_unknown_milestone(make_project: Callable[..., Project]) -> None:
    project = make_project({"T-0001-a.md": task_md("T-0001", "A", milestone=VERSION)})

    assert agentctl(project, "report", "9.9.9") != 0
