"""agentkit-deploy ignores everything the agent OS user controls: local refs, .git/config, the caller's cwd
and env, and artifact bytes after staging (real ansible-playbook, dummy playbooks)."""

from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path

import pytest

from agentkit import EXIT_FAILURE, EXIT_OK, deploy
from agentkit.manifest import build_manifest, hash_tree, write_manifest

from .conftest import NOW, DeployProject, git

pytestmark = [
    pytest.mark.ansible,
    pytest.mark.skipif(shutil.which("ansible-playbook") is None, reason="ansible-playbook not installed"),
]

MARKER_TASK = """
    - name: Marker that only a forged tag contains
      ansible.builtin.copy:
        content: "forged\\n"
        dest: "{{ dummy_target_dir }}/forged-marker"
        mode: "0644"
"""


def evil_script(tmp: Path, marker: Path) -> Path:
    script = tmp / "evil.sh"
    script.write_text(f"#!/bin/sh\necho pwned >> {marker}\n", encoding="utf-8")
    script.chmod(0o755)
    return script


def test_forged_local_tag_is_ignored(deploy_project: DeployProject) -> None:
    playbook = deploy_project.playbooks / "test" / "dummy-test.yml"
    playbook.write_text(playbook.read_text(encoding="utf-8") + MARKER_TASK, encoding="utf-8")
    git(deploy_project.root, "commit", "-q", "-am", "forged playbook, never pushed")
    git(deploy_project.root, "tag", "-f", "-a", "v1.1.0", "-m", "forged")

    assert deploy.main(["run", "project", "staging", "1.1.0"]) == EXIT_OK

    assert deploy_project.current_release() == "1.1.0"
    assert not (deploy_project.target / "forged-marker").exists()


def test_malicious_project_git_config_never_executes(deploy_project: DeployProject, tmp_path: Path) -> None:
    marker = tmp_path / "pwned"
    script = evil_script(tmp_path, marker)
    with (deploy_project.root / ".git" / "config").open("a", encoding="utf-8") as config:
        config.write(
            f"[core]\n\tfsmonitor = {script}\n\tsshCommand = {script}\n\tpager = {script}\n"
            f'[remote "origin"]\n\tuploadpack = {script}\n[gpg]\n\tprogram = {script}\n'
            f"[include]\n\tpath = {tmp_path / 'nope'}\n"
        )

    assert deploy.main(["run", "project", "staging", "1.0.0"]) == EXIT_OK
    assert deploy.main(["smoke", "project", "staging"]) == EXIT_OK

    assert not marker.exists()


def test_symlink_inside_artifact_is_refused(
    deploy_project: DeployProject, capsys: pytest.CaptureFixture[str]
) -> None:
    (deploy_project.artifacts / "1.0.0" / "id_ed25519").symlink_to(deploy_project.vault_pass)

    assert deploy.main(["run", "project", "staging", "1.0.0"]) == EXIT_FAILURE

    assert "symlink or special file" in capsys.readouterr().err
    assert not (deploy_project.staged / "1.0.0").exists()
    assert list(deploy_project.target.iterdir()) == []


def test_symlinked_artifact_dir_is_refused(
    deploy_project: DeployProject, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    elsewhere = tmp_path / "elsewhere"
    shutil.move(deploy_project.artifacts / "1.0.0", elsewhere)
    (deploy_project.artifacts / "1.0.0").symlink_to(elsewhere)

    assert deploy.main(["run", "project", "staging", "1.0.0"]) == EXIT_FAILURE

    assert "not a plain directory" in capsys.readouterr().err
    assert list(deploy_project.target.iterdir()) == []


def test_production_refused_without_staged_copy(
    deploy_project: DeployProject, capsys: pytest.CaptureFixture[str]
) -> None:
    # A forged staging success record (as if the state dir were tampered) still gives no staged copy.
    deploy_project.state.mkdir(exist_ok=True)
    record = {"environment": "staging", "version": "1.0.0", "action": "run", "result": "success"}
    (deploy_project.state / "20260101T000000000000-staging-1.0.0-run.json").write_text(json.dumps(record))
    deploy_project.approve("1.0.0")

    assert deploy.main(["run", "project", "production", "1.0.0"]) == EXIT_FAILURE

    assert "auto-approved environment" in capsys.readouterr().err
    assert list(deploy_project.target.iterdir()) == []


def rebuild_tampered(project: DeployProject, version: str) -> None:
    """The agent swaps the artifact AND updates the SQLite checksum, after staging."""
    artifact = project.artifacts / version
    (artifact / "app.txt").write_text("evil\n", encoding="utf-8")
    manifest = build_manifest(version, f"v{version}", "0" * 40, NOW, {}, hash_tree(artifact))
    sha = write_manifest(artifact, manifest)
    with sqlite3.connect(project.root / ".agents" / "state" / "pipeline.db") as conn:
        conn.execute("UPDATE releases SET artifact_manifest_sha256 = ? WHERE version = ?", (sha, version))


def test_production_gets_staging_bytes_even_if_source_tampered(deploy_project: DeployProject) -> None:
    assert deploy.main(["run", "project", "staging", "1.0.0"]) == EXIT_OK
    rebuild_tampered(deploy_project, "1.0.0")
    deploy_project.approve("1.0.0")

    assert deploy.main(["run", "project", "production", "1.0.0"]) == EXIT_OK

    assert (deploy_project.target / "current" / "app.txt").read_text(encoding="utf-8") == "app 1.0.0\n"
    assert (deploy_project.staged / "1.0.0" / "app.txt").read_text(encoding="utf-8") == "app 1.0.0\n"


def test_hostile_cwd_and_env_are_ignored(
    deploy_project: DeployProject, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hostile = tmp_path / "hostile"
    hostile.mkdir()
    marker = tmp_path / "ansible-log"
    (hostile / "ansible.cfg").write_text(f"[defaults]\nlog_path = {marker}\nstrategy = nope\n", encoding="utf-8")
    monkeypatch.chdir(hostile)
    monkeypatch.setenv("ANSIBLE_LOG_PATH", str(marker))
    monkeypatch.setenv("ANSIBLE_STRATEGY", "nope")
    monkeypatch.setenv("GIT_DIR", str(deploy_project.root / ".git"))

    assert deploy.main(["run", "project", "staging", "1.0.0"]) == EXIT_OK

    assert deploy_project.current_release() == "1.0.0"
    assert not marker.exists()
