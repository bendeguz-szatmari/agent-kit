"""Admin repo mode: the backlog and specs live in a separate admin repo; the code repo only gets code."""

from __future__ import annotations

import shutil
from collections.abc import Callable

import pytest
from harness import Project, agentctl, git, real_deploy_for, task_md
from test_e2e_release_flow import BACKLOG as RELEASE_BACKLOG
from test_e2e_release_flow import VERSION, _drive_to_tagged, _record_provisioned

from agentkit.deploy import session
from agentkit.deploystate import dev_config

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


@pytest.mark.skipif(shutil.which("ansible-playbook") is None, reason="needs ansible-playbook")
def test_release_with_deploy_takes_profile_and_approval_from_the_admin_repo(
    make_project: Callable[..., Project],
) -> None:
    # Arrange: a done milestone, deploy on; the playbooks live in the code repo, the profile in the admin repo
    project = make_project(RELEASE_BACKLOG, admin=True, deploy=True)
    project.agents.deploy_hook = real_deploy_for(project.root)
    _drive_to_tagged(project)  # release notes come from specs/release-1.0.0/ in the admin repo
    assert project.read_admin(f"specs/release-{VERSION}/release-notes.md")
    _record_provisioned(project, "staging", "production")

    # Act: tag → build → staging
    assert project.run() == 0

    # Assert: staging deployed with the admin repo's profile; production waits for an approval there
    assert project.release(VERSION).step == "awaiting_production"
    with session(dev_config(project.root)) as deployer:
        (staging,) = [r for r in deployer.history("staging") if r["result"] == "success"]
    assert staging["admin_commit"] == git("rev-parse", "main", cwd=project.admin_hub)

    # Act: the human approves; the approval is a commit in the admin repo, not in the code repo
    assert agentctl(project, "approve-production", VERSION, "--yes") == 0
    approval = f"releases/approvals/{VERSION}-production"
    assert project.read_admin(approval)
    assert git("log", "--format=%ae", "main", "--", approval, cwd=project.admin_hub) == "human@example.com"
    assert not git("log", "--format=%H", "main", "--", approval, cwd=project.origin)
    assert project.run() == 0

    # Assert
    assert project.release(VERSION).step == "released"
    deployed = project.tmp / "dummy-target" / "current"
    assert (deployed / "web" / "VERSION").read_text(encoding="utf-8") == "1.0.0\n"
