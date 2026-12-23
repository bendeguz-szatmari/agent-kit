"""Several projects on one install: agentkit-deploy picks the config by the project's name."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
import yaml

from agentkit import EXIT_CONFIG, EXIT_FAILURE, EXIT_OK, deploy
from agentkit.deploystate import config_path
from agentkit.locks import exclusive

from .conftest import DeployProject, git

pytestmark = [
    pytest.mark.ansible,
    pytest.mark.skipif(shutil.which("ansible-playbook") is None, reason="ansible-playbook not installed"),
]


@pytest.fixture
def two_projects(
    deploy_project: DeployProject, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> dict[str, Path]:
    """`project` and a copy named `other`, each with its own deploy.d file; name -> state dir."""
    other = tmp_path / "other"
    git(tmp_path, "clone", "-q", str(deploy_project.origin), str(other))
    shutil.copytree(deploy_project.root / ".agents" / "artifacts", other / ".agents" / "artifacts")
    shutil.copytree(deploy_project.root / ".agents" / "state", other / ".agents" / "state", dirs_exist_ok=True)
    layout = tmp_path / "layout.yaml"
    layout.write_text(yaml.safe_dump({"etc_dir": str(tmp_path / "etc")}), encoding="utf-8")
    monkeypatch.setenv("AGENTKIT_LAYOUT_FILE", str(layout))
    monkeypatch.delenv("AGENTKIT_DEPLOY_CONFIG")
    (tmp_path / "etc" / "deploy.d").mkdir(parents=True)
    states = {}
    for root in (deploy_project.root, other):
        states[root.name] = tmp_path / f"state-{root.name}"
        data = {
            "project_root": str(root),
            "remote_url": str(deploy_project.origin),
            "state_dir": str(states[root.name]),
        }
        config_path(root.name).write_text(yaml.safe_dump(data), encoding="utf-8")
    return states


def test_projects_have_separate_records_mirrors_and_locks(two_projects: dict[str, Path]) -> None:
    project, other = two_projects["project"], two_projects["other"]
    project.mkdir()

    with exclusive(project / deploy.LOCK_NAME):
        assert deploy.main(["run", "project", "staging", "1.0.0"]) == EXIT_FAILURE
        assert deploy.main(["run", "other", "staging", "1.0.0"]) == EXIT_OK

    assert (other / "mirror.git").is_dir() and list(other.glob("*.json"))
    assert not (project / "mirror.git").exists() and not list(project.glob("*.json"))


def test_a_config_for_another_root_is_refused(
    two_projects: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    shutil.copy(config_path("project"), config_path("third"))

    assert deploy.main(["run", "third", "staging", "1.0.0"]) == EXIT_CONFIG
    assert "the deploy config is for 'project', not 'third'" in capsys.readouterr().err


def test_a_project_without_a_config_is_refused_under_sudo(
    two_projects: dict[str, Path], capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(deploy, "under_sudo", lambda: True)

    assert deploy.main(["run", "third", "staging", "1.0.0"]) == EXIT_CONFIG
    assert "deploy is not set up for project 'third'" in capsys.readouterr().err
    assert deploy.main(["run", "../project", "staging", "1.0.0"]) == EXIT_CONFIG
    assert "invalid project name" in capsys.readouterr().err
