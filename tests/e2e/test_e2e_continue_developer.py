"""A developer run that stops early but made progress is continued; one without progress goes to the human."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from harness import Project, agentctl, git, task_md

pytestmark = pytest.mark.e2e

BACKLOG = {"T-0001-greeting.md": task_md("T-0001", "Greeting")}


def _developer_prompts(project: Project) -> list[str]:
    return [c.prompt for c in project.agents.calls if c.role == "developer"]


def test_an_unfinished_run_with_new_code_is_continued(make_project: Callable[..., Project]) -> None:
    project = make_project(BACKLOG)
    project.agents.developer.extend(["partial", "partial", "ok"])

    assert project.run() == 0

    # the task finished without a hand-off or a spent QA round, on top of the earlier runs' work
    row = project.task("T-0001")
    assert (row.step, row.qa_round) == ("review", 0)
    assert not project.sent("needs human")
    assert ["CONTINUE." in p for p in _developer_prompts(project)] == [False, True, True]
    files = git("ls-tree", "-r", "--name-only", "feat/T-0001", cwd=project.root).splitlines()
    assert {"src/step-3.txt", "src/step-4.txt", "src/T-0001.txt"} <= set(files)
    # a continuation keeps the files the run before it wrote
    assert "specs/T-0001/merge-request.md" in files


@pytest.mark.parametrize(
    ("plan", "runs"),
    [
        (["partial"] * 10, 4),  # the first run and max_developer_continues (3) more
        (["partial", "fail"], 2),
        (["partial_notes"], 1),  # notes are no progress
        (["partial", "blocked"], 2),
    ],
)
def test_it_stops_at_the_limit_without_progress_or_with_a_question(
    make_project: Callable[..., Project], plan: list[str], runs: int
) -> None:
    project = make_project(BACKLOG)
    project.agents.developer.extend(plan)

    assert project.run() == 0

    assert len(_developer_prompts(project)) == runs
    row = project.task("T-0001")
    assert row.step == ("blocked" if plan[-1] == "blocked" else "needs_human")
    assert row.blocked_from_step == "developing"


def test_a_resumed_developer_is_told_to_continue(make_project: Callable[..., Project]) -> None:
    project = make_project(BACKLOG)
    project.agents.developer.append("fail")
    assert project.run() == 0

    assert agentctl(project, "resume", "T-0001") == 0
    assert project.run() == 0

    assert ["CONTINUE." in p for p in _developer_prompts(project)] == [False, True]
    assert project.task("T-0001").step == "review"
