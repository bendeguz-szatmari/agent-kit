"""agentkit-deploy against REAL ansible-playbook with the dummy-test playbooks (spec §11.5)."""

from __future__ import annotations

import json
import shutil

import pytest

from agentkit import EXIT_CONFIG, EXIT_FAILURE, EXIT_OK, deploy

from .conftest import AGENT_EMAIL, DeployProject, git

pytestmark = [
    pytest.mark.ansible,
    pytest.mark.skipif(shutil.which("ansible-playbook") is None, reason="ansible-playbook not installed"),
]

MARKER_TASK = """
    - name: Marker that only exists on main, never in a release tag
      ansible.builtin.copy:
        content: "main\\n"
        dest: "{{ dummy_target_dir }}/main-marker"
        mode: "0644"
"""


def all_records(project: DeployProject) -> list[dict[str, str]]:
    directory = project.state
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(directory.glob("*.json"))]


def records(project: DeployProject) -> list[dict[str, str]]:
    """Final deploy records (the `started` markers left out)."""
    return [r for r in all_records(project) if r["result"] != "started"]


def test_check_runs_ansible_without_changing_target_or_history(deploy_project: DeployProject) -> None:
    assert deploy.main(["check", "project", "staging", "1.0.0"]) == EXIT_OK

    assert list(deploy_project.target.iterdir()) == []
    assert records(deploy_project) == []


def test_run_copies_artifact_records_and_logs(deploy_project: DeployProject) -> None:
    assert deploy.main(["run", "project", "staging", "1.0.0"]) == EXIT_OK

    assert deploy_project.current_release() == "1.0.0"
    assert (deploy_project.target / "current" / "app.txt").read_text(encoding="utf-8") == "app 1.0.0\n"
    [record] = records(deploy_project)
    assert (record["environment"], record["version"], record["action"], record["result"]) == (
        "staging",
        "1.0.0",
        "run",
        "success",
    )
    logs = list((deploy_project.state / "logs").glob("deploy-staging-1.0.0-*.log"))
    assert len(logs) == 1
    log_text = logs[0].read_text(encoding="utf-8")
    assert "--extra-vars app_version=1.0.0" in log_text
    assert "[exit 0]" in log_text


def test_smoke_passes_after_deploy_and_fails_before(
    deploy_project: DeployProject, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(deploy, "SMOKE_ATTEMPTS", 1)
    assert deploy.main(["smoke", "project", "staging"]) == EXIT_FAILURE

    assert deploy.main(["run", "project", "staging", "1.0.0"]) == EXIT_OK
    assert deploy.main(["smoke", "project", "staging"]) == EXIT_OK


def test_rollback_uses_previous_successful_version(deploy_project: DeployProject) -> None:
    assert deploy.main(["run", "project", "staging", "1.0.0"]) == EXIT_OK
    assert deploy.main(["run", "project", "staging", "1.1.0"]) == EXIT_OK
    assert deploy_project.current_release() == "1.1.0"

    assert deploy.main(["rollback", "project", "staging"]) == EXIT_OK

    assert deploy_project.current_release() == "1.0.0"
    last = records(deploy_project)[-1]
    assert (last["version"], last["action"], last["result"]) == ("1.0.0", "rollback", "success")


def test_rollback_without_previous_version_is_refused(
    deploy_project: DeployProject, capsys: pytest.CaptureFixture[str]
) -> None:
    assert deploy.main(["run", "project", "staging", "1.0.0"]) == EXIT_OK

    assert deploy.main(["rollback", "project", "staging"]) == EXIT_FAILURE
    assert "no previous successful version" in capsys.readouterr().err


def test_unknown_environment_is_rejected(
    deploy_project: DeployProject, capsys: pytest.CaptureFixture[str]
) -> None:
    assert deploy.main(["run", "project", "qa", "1.0.0"]) == EXIT_CONFIG
    assert "unknown environment: qa" in capsys.readouterr().err
    assert deploy.main(["smoke", "project", "qa"]) == EXIT_CONFIG


def test_version_without_artifact_is_rejected(
    deploy_project: DeployProject, capsys: pytest.CaptureFixture[str]
) -> None:
    deploy_project.tag("1.2.0")

    assert deploy.main(["run", "project", "staging", "1.2.0"]) == EXIT_FAILURE

    assert "no built artifact recorded for version 1.2.0" in capsys.readouterr().err
    assert list(deploy_project.target.iterdir()) == []


def test_version_without_tag_is_rejected(deploy_project: DeployProject) -> None:
    assert deploy.main(["run", "project", "staging", "9.9.9"]) == EXIT_FAILURE
    assert list(deploy_project.target.iterdir()) == []


def test_tampered_artifact_is_rejected(deploy_project: DeployProject, capsys: pytest.CaptureFixture[str]) -> None:
    (deploy_project.root / ".agents" / "artifacts" / "1.0.0" / "app.txt").write_text("evil\n", encoding="utf-8")

    assert deploy.main(["run", "project", "staging", "1.0.0"]) == EXIT_FAILURE

    assert "checksum mismatch: app.txt" in capsys.readouterr().err
    assert list(deploy_project.target.iterdir()) == []


def test_added_file_in_artifact_is_rejected(
    deploy_project: DeployProject, capsys: pytest.CaptureFixture[str]
) -> None:
    (deploy_project.root / ".agents" / "artifacts" / "1.0.0" / "extra.sh").write_text("x", encoding="utf-8")

    assert deploy.main(["check", "project", "staging", "1.0.0"]) == EXIT_FAILURE
    assert "unexpected file: extra.sh" in capsys.readouterr().err


@pytest.mark.parametrize(
    "argv",
    [
        ["run", "project", "staging", "1.0.0", "--extra-vars", "x=y"],
        ["run", "project", "staging", "1.0.0", "-e", "x=y"],
        ["run", "project", "staging", "1.0.0", "extra"],
        ["check", "project", "staging", "1.0.0", "--limit", "all"],
        ["rollback", "project", "staging", "1.0.0"],
    ],
)
def test_extra_arguments_are_rejected_by_argparse(deploy_project: DeployProject, argv: list[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        deploy.main(argv)
    assert exc.value.code == 2
    assert list(deploy_project.target.iterdir()) == []


def test_deploy_uses_playbook_from_tag_not_main(deploy_project: DeployProject) -> None:
    playbook = deploy_project.playbooks / "test" / "dummy-test.yml"
    playbook.write_text(playbook.read_text(encoding="utf-8") + MARKER_TASK, encoding="utf-8")
    deploy_project.commit_and_push("change dummy playbook on main after tagging")

    assert deploy.main(["run", "project", "staging", "1.1.0"]) == EXIT_OK
    assert deploy_project.current_release() == "1.1.0"
    assert not (deploy_project.target / "main-marker").exists()

    # Positive control: once a tag contains the change, the marker task does run.
    deploy_project.tag("1.2.0")
    deploy_project.build_artifact("1.2.0")
    assert deploy.main(["run", "project", "staging", "1.2.0"]) == EXIT_OK
    assert (deploy_project.target / "main-marker").read_text(encoding="utf-8") == "main\n"


def test_production_without_approval_is_refused(
    deploy_project: DeployProject, capsys: pytest.CaptureFixture[str]
) -> None:
    assert deploy.main(["run", "project", "staging", "1.0.0"]) == EXIT_OK

    assert deploy.main(["run", "project", "production", "1.0.0"]) == EXIT_FAILURE

    assert "not approved: approval file not present" in capsys.readouterr().err
    assert [r["environment"] for r in records(deploy_project)] == ["staging"]


def test_production_after_human_approval_is_allowed(deploy_project: DeployProject) -> None:
    assert deploy.main(["run", "project", "staging", "1.0.0"]) == EXIT_OK
    deploy_project.approve("1.0.0")

    assert deploy.main(["run", "project", "production", "1.0.0"]) == EXIT_OK

    last = records(deploy_project)[-1]
    assert (last["environment"], last["version"], last["result"]) == ("production", "1.0.0", "success")


def test_production_refused_when_approval_touched_by_agent(
    deploy_project: DeployProject, capsys: pytest.CaptureFixture[str]
) -> None:
    assert deploy.main(["run", "project", "staging", "1.0.0"]) == EXIT_OK
    deploy_project.approve("1.0.0")
    deploy_project.approve("1.0.0", email=AGENT_EMAIL)

    assert deploy.main(["run", "project", "production", "1.0.0"]) == EXIT_FAILURE

    assert "agent-authored" in capsys.readouterr().err


def test_production_refused_for_version_never_on_staging(
    deploy_project: DeployProject, capsys: pytest.CaptureFixture[str]
) -> None:
    assert deploy.main(["run", "project", "staging", "1.0.0"]) == EXIT_OK
    deploy_project.approve("1.1.0")

    assert deploy.main(["run", "project", "production", "1.1.0"]) == EXIT_FAILURE
    assert "never deployed successfully to staging" in capsys.readouterr().err
    assert not (deploy_project.staged / "1.1.0").exists()


def test_approval_only_in_local_worktree_is_not_enough(
    deploy_project: DeployProject, capsys: pytest.CaptureFixture[str]
) -> None:
    """The approval must be on origin's default branch, not just committed locally."""
    assert deploy.main(["run", "project", "staging", "1.0.0"]) == EXIT_OK
    approval = deploy_project.root / "releases" / "approvals" / "1.0.0-production"
    approval.parent.mkdir(parents=True)
    approval.write_text("ok\n", encoding="utf-8")
    git(deploy_project.root, "add", "releases")
    git(deploy_project.root, "commit", "-q", "-m", "local only")

    assert deploy.main(["run", "project", "production", "1.0.0"]) == EXIT_FAILURE
    assert "not approved" in capsys.readouterr().err


def deploy_both_to_production(project: DeployProject) -> None:
    for version in ("1.0.0", "1.1.0"):
        assert deploy.main(["run", "project", "staging", version]) == EXIT_OK
        project.approve(version)
        assert deploy.main(["run", "project", "production", version]) == EXIT_OK


def test_production_rollback_rechecks_approval_and_succeeds(deploy_project: DeployProject) -> None:
    deploy_both_to_production(deploy_project)

    assert deploy.main(["rollback", "project", "production"]) == EXIT_OK

    assert deploy_project.current_release() == "1.0.0"
    last = records(deploy_project)[-1]
    assert (last["environment"], last["version"], last["action"]) == ("production", "1.0.0", "rollback")


def test_production_rollback_refused_when_target_approval_agent_touched(
    deploy_project: DeployProject, capsys: pytest.CaptureFixture[str]
) -> None:
    deploy_both_to_production(deploy_project)
    deploy_project.approve("1.0.0", email=AGENT_EMAIL)

    assert deploy.main(["rollback", "project", "production"]) == EXIT_FAILURE

    assert "agent-authored" in capsys.readouterr().err
    assert deploy_project.current_release() == "1.1.0"


def test_dry_run_prints_argv_and_records_nothing(
    deploy_project: DeployProject, capsys: pytest.CaptureFixture[str]
) -> None:
    assert deploy.main(["--dry-run", "run", "project", "staging", "1.0.0"]) == EXIT_OK

    out = capsys.readouterr().out
    assert "dry-run: ansible-playbook" in out
    assert "--extra-vars app_version=1.0.0" in out
    assert records(deploy_project) == []
    assert list(deploy_project.target.iterdir()) == []


def test_build_record_is_read_when_state_dir_is_read_only(deploy_project: DeployProject) -> None:
    # Arrange: like the real setup, the deploy user cannot create pipeline.db-shm next to the WAL database
    state = deploy_project.root / ".agents" / "state"
    state.chmod(0o555)
    try:
        # Act
        result = deploy.main(["check", "project", "staging", "1.0.0"])
    finally:
        state.chmod(0o755)

    # Assert
    assert result == EXIT_OK
