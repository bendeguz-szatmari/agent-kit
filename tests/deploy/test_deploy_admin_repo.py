"""agentkit-deploy in admin repo mode: the profile and approvals come from the deploy-owned mirror of the
admin repo, never from the code repo, and the profile counts only with a human-only history."""

from __future__ import annotations

import shutil

import pytest

from agentkit import EXIT_CONFIG, EXIT_FAILURE, EXIT_OK, deploy

from .conftest import AGENT_EMAIL, AdminRepo, DeployProject, git
from .test_deploy_cli import records

pytestmark = [
    pytest.mark.ansible,
    pytest.mark.skipif(shutil.which("ansible-playbook") is None, reason="ansible-playbook not installed"),
]


def test_staging_deploy_records_the_admin_commit(deploy_project: DeployProject, admin_repo: AdminRepo) -> None:
    assert deploy.main(["run", "project", "staging", "1.1.0"]) == EXIT_OK

    assert deploy_project.current_release() == "1.1.0"
    [record] = records(deploy_project)
    assert record["admin_commit"] == git(admin_repo.root, "rev-parse", "HEAD")
    assert (deploy_project.state / "admin-mirror.git" / "HEAD").is_file()


def test_production_approval_counts_only_in_the_admin_repo(
    deploy_project: DeployProject, admin_repo: AdminRepo, capsys: pytest.CaptureFixture[str]
) -> None:
    # Arrange: staged, and approved in the code repo only
    assert deploy.main(["run", "project", "staging", "1.1.0"]) == EXIT_OK
    deploy_project.approve("1.1.0")

    # Act / Assert: the code repo's approval does not count
    assert deploy.main(["run", "project", "production", "1.1.0"]) == EXIT_FAILURE
    assert "not approved" in capsys.readouterr().err

    admin_repo.approve("1.1.0")
    assert deploy.main(["run", "project", "production", "1.1.0"]) == EXIT_OK
    assert deploy_project.current_release() == "1.1.0"


def test_agent_approval_in_the_admin_repo_is_refused(
    deploy_project: DeployProject, admin_repo: AdminRepo, capsys: pytest.CaptureFixture[str]
) -> None:
    assert deploy.main(["run", "project", "staging", "1.1.0"]) == EXIT_OK
    admin_repo.approve("1.1.0", email=AGENT_EMAIL)

    assert deploy.main(["run", "project", "production", "1.1.0"]) == EXIT_FAILURE

    assert "agent-authored" in capsys.readouterr().err


def test_agent_edited_profile_is_not_trusted(
    deploy_project: DeployProject, admin_repo: AdminRepo, capsys: pytest.CaptureFixture[str]
) -> None:
    admin_repo.edit_profile(AGENT_EMAIL, project={"description": "Edited by an agent."})

    assert deploy.main(["run", "project", "staging", "1.1.0"]) == EXIT_CONFIG

    err = capsys.readouterr().err
    assert "not trusted" in err
    assert "agent-authored" in err
    assert records(deploy_project) == []


def test_code_repo_profile_is_ignored(
    deploy_project: DeployProject, admin_repo: AdminRepo, capsys: pytest.CaptureFixture[str]
) -> None:
    # Staging needs a human approval in the admin repo's profile; the code repo's tag still says auto.
    path = admin_repo.root / ".agents" / "profile.yaml"
    path.write_text(
        path.read_text(encoding="utf-8").replace("approval: auto", "approval: human"), encoding="utf-8"
    )
    admin_repo.commit_and_push("staging needs approval")

    assert deploy.main(["run", "project", "staging", "1.1.0"]) == EXIT_FAILURE

    assert "not approved" in capsys.readouterr().err
