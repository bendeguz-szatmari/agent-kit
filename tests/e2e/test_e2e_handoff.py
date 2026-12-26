"""§11.3: BLOCKED → Discord payload → resume only after a human commit; agentctl resume/retry/drop/pause."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from harness import AGENT_EMAIL, AGENT_NAME, Project, agentctl, discord, git, task_md

pytestmark = pytest.mark.e2e

BACKLOG_FILE = "T-0001-greeting.md"
BACKLOG = {BACKLOG_FILE: task_md("T-0001", "Greeting")}


def test_blocked_task_resumes_only_after_human_backlog_edit(make_project: Callable[..., Project]) -> None:
    # Arrange
    project = make_project(BACKLOG)
    project.agents.architect.extend(["blocked", "ok"])
    original = project.read_main(f"backlog/{BACKLOG_FILE}")

    # Act
    assert project.run() == 0

    # Assert: blocked, with a Discord payload carrying the handoff fields
    row = project.task("T-0001")
    assert row.step == "blocked"
    assert row.blocked_from_step == "designing"
    assert row.blocked_file_sha == git("rev-parse", f"main:backlog/{BACKLOG_FILE}", cwd=project.origin)
    (delivery,) = project.sent("blocked")
    assert delivery.target == "alerts"
    assert "content" not in discord(delivery)  # normal severity: no @mention
    embed = discord(delivery)["embeds"][0]
    assert embed["title"] == "T-0001 Greeting: blocked"
    assert "Which colour" in embed["description"]
    fields = {f["name"]: f["value"] for f in embed["fields"]}
    assert fields["Stopped at"] == "designing"
    assert fields["QA round"] == "0"
    assert "## Clarifications" in fields["Action needed"]
    assert "backlog/T-0001-greeting.md" in fields["Links"]
    questions = "specs/T-0001/open-questions.md"
    assert embed["url"] == f"https://gitlab.example.com/group/demo/-/blob/feat/T-0001/{questions}"
    assert "Which colour" in git("show", f"feat/T-0001:{questions}", cwd=project.origin)  # the link works

    # Act: an agent-authored commit edits the backlog file on main
    project.commit_on_main(
        {f"backlog/{BACKLOG_FILE}": original + "\nagent note\n"},
        "agent edit",
        name=AGENT_NAME,
        email=AGENT_EMAIL,
    )
    assert project.run() == 0

    # Assert: no resume
    assert project.task("T-0001").step == "blocked"
    assert project.agents.roles() == ["po", "architect"]

    # Act: the human answers under ## Clarifications
    project.commit_on_main({f"backlog/{BACKLOG_FILE}": original + "\nThe button is green.\n"}, "clarify T-0001")
    assert project.run() == 0

    # Assert: resumed at designing with the clarification in the prompt, then on to review
    assert project.agents.roles()[:3] == ["po", "architect", "architect"]
    assert "The button is green." in project.agents.calls[2].prompt
    assert project.task("T-0001").step == "review"


@pytest.mark.parametrize("mode", ["blocked", "blocked_no_story"])
def test_question_at_selection_blocks_only_that_task(make_project: Callable[..., Project], mode: str) -> None:
    """The po selects T-0001 but needs an answer: the human is asked and T-0002 goes ahead meanwhile."""
    # Arrange
    project = make_project({**BACKLOG, "T-0002-farewell.md": task_md("T-0002", "Farewell")})
    project.agents.po.append(mode)
    original = project.read_main(f"backlog/{BACKLOG_FILE}")

    # Act
    assert project.run() == 0

    # Assert: stopped before the architect, and the human gets the question
    row = project.task("T-0001")
    assert (row.step, row.blocked_from_step) == ("blocked", "planning")
    assert project.agents.roles() == ["po"]
    (delivery,) = project.sent("blocked")
    embed = discord(delivery)["embeds"][0]
    assert embed["title"] == "T-0001 Greeting: blocked"
    assert "Formal or casual greeting?" in embed["description"]

    # Act: the next run, still without an answer
    assert project.run() == 0

    # Assert: the other task is done, the blocked one isn't offered or reported again
    assert "- T-0001 " not in project.agents.calls[1].prompt
    assert project.task("T-0002").step == "review"
    assert project.task("T-0001").step == "blocked"
    assert len(project.sent("blocked")) == 1

    # Act: the human answers
    project.commit_on_main({f"backlog/{BACKLOG_FILE}": original + "\nCasual.\n"}, "clarify T-0001")
    calls = len(project.agents.calls)
    assert project.run() == 0

    # Assert: planned again, so the story is written with the answer, and on to review
    assert project.agents.roles()[calls:] == ["po", "architect", "developer", "qa"]
    assert project.task("T-0001").step == "review"


def test_agentctl_resume_after_a_question_at_selection(make_project: Callable[..., Project]) -> None:
    project = make_project(BACKLOG)
    project.agents.po.append("blocked")
    assert project.run() == 0

    assert agentctl(project, "resume", "T-0001") == 0
    assert project.run() == 0

    assert project.agents.roles()[:3] == ["po", "po", "architect"]
    assert project.task("T-0001").step == "review"


def test_agentctl_pause_resume_retry_drop(make_project: Callable[..., Project]) -> None:
    project = make_project(BACKLOG)

    # pause: the orchestrator does nothing
    assert agentctl(project, "pause") == 0
    assert project.run() == 0
    assert project.agents.calls == []

    # unpause: work starts; the developer gives up → needs_human
    assert agentctl(project, "unpause") == 0
    project.agents.developer.extend(["fail"])
    assert project.run() == 0
    row = project.task("T-0001")
    assert row.step == "needs_human"
    (delivery,) = project.sent("needs human")
    assert "agentctl resume T-0001" in discord(delivery)["embeds"][0]["fields"][3]["value"]

    # resume: from the same step (developing) on the next run
    assert agentctl(project, "resume", "T-0001") == 0
    assert project.task("T-0001").step == "developing"
    assert project.run() == 0
    assert project.agents.roles() == ["po", "architect", "developer", "developer", "qa"]
    row = project.task("T-0001")
    assert row.step == "review"
    first_head = row.head_sha

    # retry: discard branch + row; the task restarts from planning (po runs again) and reuses the open MR
    assert agentctl(project, "retry", "T-0001", "--yes") == 0
    assert project.paths.worktree("T-0001").exists() is False
    assert project.run() == 0
    assert project.agents.roles().count("po") == 2
    row = project.task("T-0001")
    assert row.step == "review"
    assert row.head_sha != first_head
    assert project.origin_sha("refs/heads/feat/T-0001") == row.head_sha
    assert len(project.forge.created) == 1

    # drop: committed as the human on main; the orchestrator closes the MR and removes the worktree
    assert agentctl(project, "drop", "T-0001", "--yes") == 0
    assert "status: dropped" in project.read_main(f"backlog/{BACKLOG_FILE}")
    author = git("log", "-1", "--format=%ae", "main", cwd=project.origin)
    assert author != AGENT_EMAIL
    assert project.run() == 0
    assert project.task("T-0001").step == "dropped"
    assert project.forge.closed == [row.mr_iid]
    assert not project.paths.worktree("T-0001").exists()


def test_every_new_stop_sends_a_message(make_project: Callable[..., Project]) -> None:
    """Blocked, answered and blocked again within the 6-hour repeat limit: the second question is sent too."""
    project = make_project(BACKLOG)
    project.agents.architect.append("blocked")
    project.agents.developer.append("blocked")
    path = f"backlog/{BACKLOG_FILE}"

    assert project.run() == 0
    assert project.run() == 0  # still waiting: no repeat
    assert len(project.sent("blocked")) == 1
    project.commit_on_main({path: project.read_main(path) + "\nGreen.\n"}, "clarify T-0001")
    assert project.run() == 0

    first, second = project.sent("blocked")
    assert "Which colour" in discord(first)["embeds"][0]["description"]
    assert "Which file format" in discord(second)["embeds"][0]["description"]
    assert project.run() == 0
    assert len(project.sent("blocked")) == 2


def test_closed_mr_is_reported_after_a_recent_stop(make_project: Callable[..., Project]) -> None:
    project = make_project(BACKLOG)
    project.agents.developer.append("fail")
    assert project.run() == 0
    assert agentctl(project, "resume", "T-0001") == 0
    assert project.run() == 0
    project.forge.set_state(1, "closed")

    assert project.run() == 0

    assert len(project.sent("closed without merge")) == 1
