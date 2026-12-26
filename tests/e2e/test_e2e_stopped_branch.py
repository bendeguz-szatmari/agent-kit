"""A stopped task's branch is pushed, so its questions are readable; an open MR never gets unchecked work."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from harness import Project, agentctl, discord, git, task_md

from agentkit.notify import Delivery

pytestmark = pytest.mark.e2e

BACKLOG_FILE = "T-0001-greeting.md"
BACKLOG = {BACKLOG_FILE: task_md("T-0001", "Greeting")}
BRANCH = "feat/T-0001"
WEB = "https://gitlab.example.com/group/demo/-"
QUESTIONS = "specs/T-0001/open-questions.md"


def fields(delivery: Delivery) -> dict[str, str]:
    return {f["name"]: f["value"] for f in discord(delivery)["embeds"][0]["fields"]}


def pushed(project: Project) -> bool:
    return bool(git("ls-remote", "--heads", str(project.origin), BRANCH, cwd=project.tmp))


def on_branch(project: Project, path: str) -> str:
    return git("show", f"{BRANCH}:{path}", cwd=project.origin)


def answer(project: Project, text: str = "Text files.") -> None:
    path = f"backlog/{BACKLOG_FILE}"
    project.commit_on_main({path: project.read_main(path) + f"\n{text}\n"}, "clarify T-0001")


def test_failed_task_is_pushed_and_linked(make_project: Callable[..., Project]) -> None:
    project = make_project(BACKLOG)
    project.agents.developer.append("fail")

    assert project.run() == 0

    (delivery,) = project.sent("needs human")
    assert discord(delivery)["embeds"][0]["url"] == f"{WEB}/tree/{BRANCH}"
    assert "Not pushed" not in fields(delivery)
    assert on_branch(project, "specs/T-0001/design.md")
    assert project.forge.created == []
    assert project.forge.statuses == []  # no gate status: it can't be merged as checked work


def test_question_text_is_not_sent_to_the_chat(make_project: Callable[..., Project]) -> None:
    project = make_project(BACKLOG)
    project.agents.developer.append("blocked")

    assert project.run() == 0

    (delivery,) = project.sent("blocked")
    assert "/close" not in str(discord(delivery))
    assert f"{WEB}/blob/{BRANCH}/{QUESTIONS}" in fields(delivery)["Links"]
    assert on_branch(project, "src/half.txt")


def test_protected_files_keep_the_branch_unpushed(make_project: Callable[..., Project]) -> None:
    project = make_project(BACKLOG)
    project.agents.developer.append("blocked_approval")

    assert project.run() == 0

    assert not pushed(project)
    (delivery,) = project.sent("blocked")
    assert "releases/approvals/9.9.9-production" in fields(delivery)["Not pushed"]
    assert BRANCH not in fields(delivery)["Links"]
    assert discord(delivery)["embeds"][0]["url"] == f"{WEB}/blob/main/backlog/{BACKLOG_FILE}"


def test_failed_push_still_notifies(make_project: Callable[..., Project]) -> None:
    project = make_project(BACKLOG)
    project.agents.developer.append("blocked")
    hook = project.origin / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)

    assert project.run() == 0

    assert project.task("T-0001").step == "blocked"
    (delivery,) = project.sent("blocked")
    assert "pushing it failed" in fields(delivery)["Not pushed"]
    assert BRANCH not in fields(delivery)["Links"]

    # The server accepts pushes again: the task goes on normally
    hook.unlink()
    answer(project)
    assert project.run() == 0
    assert project.task("T-0001").step == "review"


def test_agents_continue_from_commits_pushed_while_stopped(make_project: Callable[..., Project]) -> None:
    project = make_project(BACKLOG)
    project.agents.developer.append("blocked")
    assert project.run() == 0
    human = project.commit_on_branch(BRANCH, {"src/human.txt": "by hand\n"}, "my part")

    # The commit alone doesn't resume the task
    assert project.run() == 0
    assert project.task("T-0001").step == "blocked"

    answer(project)
    assert project.run() == 0

    assert project.task("T-0001").step == "review"
    assert on_branch(project, "src/human.txt") == "by hand"
    git("merge-base", "--is-ancestor", human, BRANCH, cwd=project.origin)


def test_commits_pushed_during_later_agent_work_are_merged_in(make_project: Callable[..., Project]) -> None:
    project = make_project(BACKLOG)
    project.agents.developer.append("fail")
    assert project.run() == 0
    assert agentctl(project, "resume", "T-0001") == 0
    qa = project.agents._qa

    def push_during_qa(request):  # type: ignore[no-untyped-def]
        if len([r for r in project.agents.roles() if r == "qa"]) == 1:
            project.commit_on_branch(BRANCH, {"src/human.txt": "by hand\n"}, "my part")
        return qa(request)

    project.agents._qa = push_during_qa  # type: ignore[method-assign]
    assert project.run() == 0

    # QA runs again on the combined branch
    assert project.agents.roles().count("qa") == 2
    assert project.task("T-0001").step == "review"
    assert on_branch(project, "src/human.txt") == "by hand"
    assert on_branch(project, "src/T-0001.txt")


def test_conflicting_human_commits_are_never_overwritten(make_project: Callable[..., Project]) -> None:
    project = make_project(BACKLOG)
    project.agents.developer.append("fail")
    assert project.run() == 0
    human: list[str] = []
    project.agents.during_rework = lambda: human.append(
        project.commit_on_branch(BRANCH, {"src/half.txt": "by hand\n"}, "my part")
    )
    answer(project)
    project.agents.developer.append("blocked")

    assert project.run() == 0

    assert project.origin_sha(f"refs/heads/{BRANCH}") == human[0]
    assert "new commits" in fields(project.sent("blocked")[-1])["Not pushed"]


def test_human_commits_survive_a_question_at_selection(make_project: Callable[..., Project]) -> None:
    project = make_project(BACKLOG)
    project.agents.po.append("blocked")
    assert project.run() == 0
    project.commit_on_branch(BRANCH, {QUESTIONS: "Casual, please.\n"}, "answer")

    assert agentctl(project, "resume", "T-0001") == 0
    assert project.run() == 0

    assert project.agents.roles() == ["po", "architect", "developer", "qa"]
    assert on_branch(project, QUESTIONS) == "Casual, please."


def test_open_mr_gets_the_questions_but_not_the_work(make_project: Callable[..., Project]) -> None:
    project = make_project(BACKLOG)
    assert project.run() == 0
    head = project.origin_sha(f"refs/heads/{BRANCH}")
    project.forge.review(1, "Use another format")
    project.agents.developer.append("blocked")

    assert project.run() == 0

    assert project.task("T-0001").step == "blocked"
    assert project.origin_sha(f"refs/heads/{BRANCH}") == head
    (iid, body) = project.forge.comments[-1]
    assert iid == 1
    assert "> 1. Which file format?" in body
    assert "\n/close" not in body  # quoted: no GitLab quick action
    assert discord(project.sent("blocked")[-1])["embeds"][0]["url"] == f"{WEB}/merge_requests/1"


def test_answered_questions_are_not_posted_again(make_project: Callable[..., Project]) -> None:
    project = make_project(BACKLOG)
    project.agents.developer.append("blocked")
    assert project.run() == 0
    answer(project)
    assert project.run() == 0
    project.forge.review(1, "Use another format")
    project.agents.developer.append("blocked_silent")

    assert project.run() == 0

    body = project.forge.comments[-1][1]
    assert "**Reason:** BLOCKED: Which file format?" in body
    assert "> 1. Which file format?" not in body


def test_retried_task_does_not_push_to_the_old_open_mr(make_project: Callable[..., Project]) -> None:
    project = make_project(BACKLOG)
    assert project.run() == 0
    head = project.origin_sha(f"refs/heads/{BRANCH}")
    assert agentctl(project, "retry", "T-0001", "--yes") == 0
    project.agents.developer.append("blocked")

    assert project.run() == 0

    assert project.origin_sha(f"refs/heads/{BRANCH}") == head
    assert "> 1. Which file format?" in project.forge.comments[-1][1]


def test_retry_overwrites_the_branch_of_the_stopped_attempt(make_project: Callable[..., Project]) -> None:
    project = make_project(BACKLOG)
    project.agents.developer.append("blocked")
    assert project.run() == 0
    project.commit_on_branch(BRANCH, {"src/human.txt": "by hand\n"}, "my part")
    assert agentctl(project, "retry", "T-0001", "--yes") == 0

    assert project.run() == 0

    assert project.task("T-0001").step == "review"
    assert "human.txt" not in git("ls-tree", "-r", "--name-only", BRANCH, cwd=project.origin)


def test_admin_repo_mode_names_the_files_and_keeps_questions_out_of_the_code_repo(
    make_project: Callable[..., Project],
) -> None:
    project = make_project(BACKLOG, admin=True)
    project.agents.architect.append("blocked")
    project.agents.developer.append("blocked")

    # Stopped before any code exists: nothing to push, and no link to a missing page
    assert project.run() == 0
    assert not pushed(project)
    first = project.sent("blocked")[0]
    assert fields(first)["Links"].splitlines() == [
        f"`{QUESTIONS}` in the admin repo",
        f"`backlog/{BACKLOG_FILE}` in the admin repo",
    ]
    assert not discord(first)["embeds"][0].get("url")
    assert "Which colour" in (project.read_admin(QUESTIONS) or "")

    # Stopped with code: the code branch is pushed, without the specs
    assert agentctl(project, "resume", "T-0001") == 0
    assert project.run() == 0
    files = git("ls-tree", "-r", "--name-only", BRANCH, cwd=project.origin).splitlines()
    assert "src/half.txt" in files
    assert QUESTIONS not in files
