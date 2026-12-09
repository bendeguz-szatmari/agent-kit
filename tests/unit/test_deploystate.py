"""Tests for agentkit.deploystate: deploy config and the shared deploy-results location."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from agentkit.deploystate import DeployConfigError, config_from_data, results_dir


@pytest.fixture
def config_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "deploy.yaml"
    monkeypatch.setenv("AGENTKIT_DEPLOY_CONFIG", str(path))
    monkeypatch.delenv("SUDO_USER", raising=False)
    return path


def test_results_dir_uses_state_dir_when_config_pins_this_project(tmp_path: Path, config_file: Path) -> None:
    config_file.write_text(yaml.safe_dump({"project_root": str(tmp_path / "app"), "state_dir": "/srv/state"}))

    assert results_dir(tmp_path / "app") == Path("/srv/state")


def test_results_dir_defaults_to_var_lib_for_the_pinned_project(tmp_path: Path, config_file: Path) -> None:
    config_file.write_text(yaml.safe_dump({"project_root": str(tmp_path / "app")}))

    assert results_dir(tmp_path / "app") == Path("/var/lib/agentkit/app")


def test_results_dir_falls_back_to_project_dir_for_other_projects(tmp_path: Path, config_file: Path) -> None:
    config_file.write_text(yaml.safe_dump({"project_root": str(tmp_path / "other"), "state_dir": "/srv/x"}))

    assert results_dir(tmp_path / "app") == (tmp_path / "app" / ".agents" / "deploy-results").resolve()


def test_results_dir_without_config_is_project_dir(tmp_path: Path, config_file: Path) -> None:
    assert results_dir(tmp_path) == tmp_path.resolve() / ".agents" / "deploy-results"


def test_remote_url_is_required_under_sudo(tmp_path: Path) -> None:
    with pytest.raises(DeployConfigError, match="remote_url is required"):
        config_from_data({"project_root": str(tmp_path)}, sudo=True)


def test_config_from_data_reads_all_fields(tmp_path: Path) -> None:
    data = {"project_root": str(tmp_path), "remote_url": "git@h:g/p.git", "state_dir": "/s", "token_file": "/t"}

    config = config_from_data(data, sudo=True)

    assert (config.remote_url, config.mirror, config.token_file) == (
        "git@h:g/p.git",
        Path("/s/mirror.git"),
        Path("/t"),
    )
