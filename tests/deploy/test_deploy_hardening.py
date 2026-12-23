"""agentkit-deploy hardening: sanitized caller output, deploy-only logs, lock, version floor, started
records and first-parent approvals (real ansible-playbook with the dummy playbooks)."""

from __future__ import annotations

import shutil
import stat
from pathlib import Path

import pytest

from agentkit import EXIT_FAILURE, EXIT_OK, deploy
from agentkit.locks import exclusive

from .conftest import HUMAN_EMAIL, DeployProject, git
from .test_deploy_cli import all_records, records

pytestmark = [
    pytest.mark.ansible,
    pytest.mark.skipif(shutil.which("ansible-playbook") is None, reason="ansible-playbook not installed"),
]

SECRET = "s3cr3t-value-from-a-module-result"
LEAK_TASK = f"""
    - name: Module output that must never reach the caller
      ansible.builtin.debug:
        msg: "{SECRET}"
"""


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def add_leaky_release(project: DeployProject, version: str) -> None:
    playbook = project.playbooks / "test" / "dummy-test.yml"
    playbook.write_text(playbook.read_text(encoding="utf-8") + LEAK_TASK, encoding="utf-8")
    project.commit_and_push("leaky task")
    project.tag(version)
    project.build_artifact(version)


def test_run_prints_only_a_summary_and_logs_are_deploy_only(
    deploy_project: DeployProject, capsys: pytest.CaptureFixture[str]
) -> None:
    # Arrange
    add_leaky_release(deploy_project, "1.2.0")

    # Act
    result = deploy.main(["run", "project", "staging", "1.2.0"])

    # Assert: the caller sees task names, the recap and the exit code, never module output
    out = capsys.readouterr().out
    assert result == EXIT_OK
    assert SECRET not in out
    assert "TASK Switch current to this release on agentkit-dummy: changed" in out
    assert "PLAY RECAP" in out
    assert "ansible-playbook exit 0" in out
    [log] = (deploy_project.state / "logs").glob("deploy-staging-1.2.0-*.log")
    assert SECRET in log.read_text(encoding="utf-8")
    assert mode(log) == 0o600
    assert mode(deploy_project.state / "logs") == 0o700
    assert all(mode(p) == 0o644 for p in deploy_project.state.glob("*.json"))


def test_check_output_has_no_diff_bodies(
    deploy_project: DeployProject, capsys: pytest.CaptureFixture[str]
) -> None:
    assert deploy.main(["check", "project", "staging", "1.0.0"]) == EXIT_OK

    out = capsys.readouterr().out
    assert "--- before" not in out
    assert "+++ after" not in out
    assert "ansible-playbook exit 0" in out


def test_run_writes_started_then_final_record_with_the_same_id(deploy_project: DeployProject) -> None:
    assert deploy.main(["run", "project", "staging", "1.0.0"]) == EXIT_OK

    started, final = all_records(deploy_project)
    assert (started["result"], final["result"]) == ("started", "success")
    assert started["deploy_id"] == final["deploy_id"] != ""


def test_ansible_crash_still_writes_a_failed_final_record(
    deploy_project: DeployProject, monkeypatch: pytest.MonkeyPatch
) -> None:
    def crash(*_args: object, **_kwargs: object) -> bool:
        raise RuntimeError("ansible blew up")

    monkeypatch.setattr(deploy.Deployer, "ansible", crash)

    assert deploy.main(["run", "project", "staging", "1.0.0"]) == EXIT_FAILURE

    assert [r["result"] for r in all_records(deploy_project)] == ["started", "failed"]


def test_busy_lock_fails_fast(deploy_project: DeployProject, capsys: pytest.CaptureFixture[str]) -> None:
    deploy_project.state.mkdir(parents=True, exist_ok=True)
    with exclusive(deploy_project.state / "deploy.lock"):
        assert deploy.main(["run", "project", "staging", "1.0.0"]) == EXIT_FAILURE
        assert deploy.main(["check", "project", "staging", "1.0.0"]) == EXIT_FAILURE
        assert deploy.main(["rollback", "project", "staging"]) == EXIT_FAILURE

    assert "in progress" in capsys.readouterr().err
    assert all_records(deploy_project) == []
    assert list(deploy_project.target.iterdir()) == []


def test_production_run_of_an_older_version_is_refused(
    deploy_project: DeployProject, capsys: pytest.CaptureFixture[str]
) -> None:
    # Arrange: 1.0.0 then 1.1.0 on production, both approved
    for version in ("1.0.0", "1.1.0"):
        assert deploy.main(["run", "project", "staging", version]) == EXIT_OK
        deploy_project.approve(version)
        assert deploy.main(["run", "project", "production", version]) == EXIT_OK

    # Act: replaying the old approval
    result = deploy.main(["run", "project", "production", "1.0.0"])

    # Assert
    assert result == EXIT_FAILURE
    assert "older than 1.1.0" in capsys.readouterr().err
    assert deploy_project.current_release() == "1.1.0"
    # rollback is still the way back
    assert deploy.main(["rollback", "project", "production"]) == EXIT_OK
    assert deploy_project.current_release() == "1.0.0"
    assert records(deploy_project)[-1]["action"] == "rollback"


def test_staging_may_run_an_older_version(deploy_project: DeployProject) -> None:
    assert deploy.main(["run", "project", "staging", "1.1.0"]) == EXIT_OK

    assert deploy.main(["run", "project", "staging", "1.0.0"]) == EXIT_OK
    assert deploy_project.current_release() == "1.0.0"


def test_approval_merged_from_a_side_branch_is_refused(
    deploy_project: DeployProject, capsys: pytest.CaptureFixture[str]
) -> None:
    # Arrange: a human-authored approval commit that reached main through a merge commit
    assert deploy.main(["run", "project", "staging", "1.0.0"]) == EXIT_OK
    root = deploy_project.root
    git(root, "checkout", "-q", "-b", "side")
    approval = root / "releases" / "approvals" / "1.0.0-production"
    approval.parent.mkdir(parents=True)
    approval.write_text("approved\n", encoding="utf-8")
    git(root, "add", "releases")
    git(root, "commit", "-q", "-m", "approve on a branch", email=HUMAN_EMAIL)
    git(root, "checkout", "-q", "main")
    git(root, "merge", "-q", "--no-ff", "-m", "merge side", "side", email=HUMAN_EMAIL)
    git(root, "push", "-q", "origin", "HEAD:refs/heads/main")

    # Act
    result = deploy.main(["run", "project", "production", "1.0.0"])

    # Assert
    assert result == EXIT_FAILURE
    assert "first-parent" in capsys.readouterr().err
