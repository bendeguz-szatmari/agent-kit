"""A stopped task resumes only when its dependencies are done, on a branch that has their code."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from harness import Project, agentctl, discord, git, task_md

pytestmark = pytest.mark.e2e

FILE, DEP_FILE = "T-0001-greeting.md", "T-0002-names.md"
BACKLOG = {FILE: task_md("T-0001", "Greeting"), DEP_FILE: task_md("T-0002", "Names", status="idea")}
BRANCH = "feat/T-0001"


def depend(project: Project, **files: str) -> None:
    """The human answers with a dependency, which becomes `todo` in the same commit."""
    path, dep = f"backlog/{FILE}", f"backlog/{DEP_FILE}"
    project.commit_on_main(
        {
            path: project.read_main(path).replace("depends_on: []", "depends_on: [T-0002]") + "\nAfter T-0002.\n",
            dep: project.read_main(dep).replace("status: idea", "status: todo"),
            **files,
        },
        "T-0001 needs T-0002",
    )


def finish_dependency(project: Project, files: dict[str, str] | None = None) -> None:
    """T-0002 is merged."""
    dep = f"backlog/{DEP_FILE}"
    done = project.read_main(dep).replace("status: todo", "status: done")
    project.commit_on_main({dep: done, **(files or {"src/names.txt": "names\n"})}, "T-0002")


def blocked_project(make_project: Callable[..., Project], role: str = "developer") -> Project:
    project = make_project(BACKLOG)
    getattr(project.agents, role).append("blocked")
    assert project.run() == 0
    assert project.task("T-0001").step == "blocked"
    return project


def test_answered_task_waits_for_its_dependency(
    make_project: Callable[..., Project], capsys: pytest.CaptureFixture[str]
) -> None:
    project = blocked_project(make_project)
    depend(project)

    # The dependency is worked on instead; the blocked task stays quiet
    assert project.run() == 0
    assert project.task("T-0001").step == "blocked"
    assert project.task("T-0002").step == "review"
    assert len(project.sent("T-0001")) == 1
    capsys.readouterr()
    assert agentctl(project, "status") == 0
    (line,) = [x for x in capsys.readouterr().out.splitlines() if x.startswith("T-0001")]
    assert line.endswith("waiting for T-0002")

    # Once it is merged, the task resumes without another edit, with the dependency's code
    project.merge_into_main("feat/T-0002")
    project.forge.set_state(1, "merged")
    seen: list[bool] = []
    developer = project.agents._developer

    def look(request):  # type: ignore[no-untyped-def]
        seen.append((request.cwd / "src" / "T-0002.txt").exists())
        return developer(request)

    project.agents._developer = look  # type: ignore[method-assign]
    assert project.run() == 0
    assert seen == [True]
    assert project.task("T-0001").step == "review"
    changed = git("diff", "--name-only", f"main...{BRANCH}", cwd=project.origin).splitlines()
    assert "src/T-0001.txt" in changed
    assert "src/T-0002.txt" not in changed


def test_resume_refuses_open_dependencies_without_force(
    make_project: Callable[..., Project], capsys: pytest.CaptureFixture[str]
) -> None:
    project = blocked_project(make_project)
    depend(project)

    assert agentctl(project, "resume", "T-0001") != 0
    assert "waiting for T-0002" in capsys.readouterr().err
    assert project.task("T-0001").step == "blocked"

    assert agentctl(project, "resume", "T-0001", "--force") == 0
    assert project.task("T-0001").step == "developing"


def test_resume_refuses_a_task_that_is_not_stopped(make_project: Callable[..., Project]) -> None:
    project = make_project(BACKLOG)
    assert project.run() == 0

    assert agentctl(project, "resume", "T-0001") != 0

    assert project.task("T-0001").step == "review"


def test_question_at_selection_waits_too(make_project: Callable[..., Project]) -> None:
    project = blocked_project(make_project, "po")
    depend(project)
    assert project.run() == 0
    assert project.task("T-0001").step == "blocked"

    finish_dependency(project)
    project.forge.set_state(1, "merged")
    assert project.run() == 0

    assert project.task("T-0001").step == "review"


def test_conflict_with_the_dependency_stops_the_task_once(make_project: Callable[..., Project]) -> None:
    project = blocked_project(make_project)
    depend(project)
    finish_dependency(project, {"src/half.txt": "from T-0002\n"})

    assert project.run() == 0
    assert project.run() == 0  # no repeat

    row = project.task("T-0001")
    assert (row.step, row.blocked_from_step) == ("needs_human", "developing")
    (delivery,) = project.sent("needs human")
    assert "src/half.txt" in row.blocked_reason
    assert "--force" in str(discord(delivery))

    assert agentctl(project, "resume", "T-0001") != 0
    assert project.task("T-0001").step == "needs_human"
    assert agentctl(project, "resume", "T-0001", "--force") == 0
    assert project.task("T-0001").step == "developing"


def test_human_commits_survive_a_conflict_after_a_question_at_selection(
    make_project: Callable[..., Project],
) -> None:
    project = blocked_project(make_project, "po")
    project.commit_on_branch(BRANCH, {"src/names.txt": "by hand\n"}, "my part")
    depend(project)
    finish_dependency(project)
    assert project.run() == 0
    assert project.task("T-0001").step == "needs_human"

    assert agentctl(project, "resume", "T-0001", "--force") == 0

    assert project.task("T-0001").step == "designing"
    assert git("show", f"{BRANCH}:src/names.txt", cwd=project.root) == "by hand"


def test_commits_pushed_after_the_merge_do_not_copy_the_default_branch(
    make_project: Callable[..., Project],
) -> None:
    project = blocked_project(make_project)
    depend(project)
    finish_dependency(project)
    qa = project.agents._qa

    def push_during_qa(request):  # type: ignore[no-untyped-def]
        if project.agents.roles().count("qa") == 1:
            project.commit_on_branch(BRANCH, {"src/human.txt": "by hand\n"}, "my part")
        return qa(request)

    project.agents._qa = push_during_qa  # type: ignore[method-assign]
    assert project.run() == 0

    assert project.task("T-0001").step == "review"
    changed = git("diff", "--name-only", f"main...{BRANCH}", cwd=project.origin).splitlines()
    assert {"src/human.txt", "src/T-0001.txt"} <= set(changed)
    assert "src/names.txt" not in changed
    subjects = git("log", "--format=%s", f"main..{BRANCH}", cwd=project.origin).splitlines()
    assert "T-0002" not in subjects


def test_admin_repo_mode(make_project: Callable[..., Project]) -> None:
    project = make_project({FILE: BACKLOG[FILE].replace("depends_on: []", "depends_on: [T-0002]"),
                            DEP_FILE: BACKLOG[DEP_FILE].replace("idea", "done")}, admin=True)  # fmt: skip
    project.agents.developer.append("blocked")
    assert project.run() == 0
    project.commit_on_main({"src/names.txt": "names\n"}, "T-0002")

    assert agentctl(project, "resume", "T-0001") == 0
    assert project.run() == 0

    assert project.task("T-0001").step == "review"
    assert git("show", f"{BRANCH}:src/names.txt", cwd=project.origin) == "names"
