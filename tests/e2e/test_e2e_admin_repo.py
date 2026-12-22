"""Admin repo mode: the backlog and specs live in a separate admin repo; the code repo only gets code."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from harness import Project, git, task_md

pytestmark = pytest.mark.e2e

BACKLOG = {"T-0001-greeting.md": task_md("T-0001", "Greeting")}
KIT_PATHS = (".agentkit", "specs", "backlog", ".agents", ".claude")


def test_task_runs_against_the_code_repo_and_keeps_its_specs_in_the_admin_repo(
    make_project: Callable[..., Project],
) -> None:
    project = make_project(BACKLOG, admin=True)

    assert project.run() == 0

    # Arrange-free walk: po -> architect -> developer -> qa -> gate -> MR, all on the code clone
    assert project.agents.roles() == ["po", "architect", "developer", "qa"]
    assert project.task("T-0001").step == "review"
    assert (project.root / ".agents" / "code" / ".git").is_dir()
    # the agents saw the admin snapshot and wrote their specs there; the admin repo has them
    for name in ("story.md", "design.md", "acceptance.md", "qa-report.md"):
        assert project.read_admin(f"specs/T-0001/{name}"), name
    assert "Admin repo mode" in project.agents.calls[1].prompt
    # the code branch has only code
    files = git("ls-tree", "-r", "--name-only", "feat/T-0001", cwd=project.origin).splitlines()
    assert not [f for f in files if f.split("/")[0] in KIT_PATHS], files
    assert "src/T-0001.txt" in files
    # the MR is for the code repo and names the backlog file in the admin repo
    (mr,) = project.forge.created
    assert "`backlog/T-0001-greeting.md` in the admin repo" in mr["description"]
    assert "## Story" in mr["description"]

    # Act: the human merges the MR
    merge_sha = project.merge_into_main("feat/T-0001")
    project.forge.set_state(1, "merged", merge_sha)
    assert project.run() == 0

    # Assert: done is set in the admin repo by the orchestrator; nothing new starts
    assert project.task("T-0001").step == "merged"
    backlog = project.read_admin("backlog/T-0001-greeting.md") or ""
    assert "status: done" in backlog
    assert git("log", "-1", "--format=%ae %s", "main", cwd=project.admin_hub).startswith(
        "agent@example.com chore(backlog): T-0001 done"
    )
    assert project.agents.roles().count("po") == 1


def test_qa_round_clears_the_old_report_in_the_admin_repo(make_project: Callable[..., Project]) -> None:
    project = make_project(BACKLOG, admin=True)
    project.agents.qa.extend(["FAIL", "PASS"])

    assert project.run() == 0

    assert project.agents.roles() == ["po", "architect", "developer", "qa", "developer", "qa"]
    report = project.read_admin("specs/T-0001/qa-report.md") or ""
    assert report.startswith("PASS")
    log = git("log", "--format=%s", "main", cwd=project.admin_hub)
    assert "chore(T-0001): clear qa-report.md" in log
