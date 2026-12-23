"""Tests for agentkit.deploystate: deploy config and the shared deploy-results location."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml

from agentkit.deploystate import DeployConfigError, config_from_data, config_path, dev_config, results_dir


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


def test_config_reads_the_admin_remote(tmp_path: Path) -> None:
    data = {"project_root": str(tmp_path), "remote_url": "https://example.com/app.git", "state_dir": "/srv/s"}

    plain = config_from_data(data, sudo=True)
    admin = config_from_data({**data, "admin_remote_url": "https://example.com/admin.git"}, sudo=True)

    assert plain.admin_remote_url == ""
    assert admin.admin_remote_url == "https://example.com/admin.git"
    assert admin.admin_mirror == Path("/srv/s/admin-mirror.git")


def test_dev_config_in_an_admin_checkout_names_both_remotes(tmp_path: Path) -> None:
    root = tmp_path / "admin"
    code = root / ".agents" / "code"
    for repo, url in ((root, "/hub/admin.git"), (code, "https://example.com/app.git")):
        repo.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", url], check=True)

    config = dev_config(root)

    assert (config.remote_url, config.admin_remote_url) == ("https://example.com/app.git", "/hub/admin.git")


def test_each_project_has_its_own_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    layout = tmp_path / "layout.yaml"
    layout.write_text(yaml.safe_dump({"etc_dir": str(tmp_path / "etc")}), encoding="utf-8")
    monkeypatch.setenv("AGENTKIT_LAYOUT_FILE", str(layout))
    monkeypatch.delenv("AGENTKIT_DEPLOY_CONFIG", raising=False)
    monkeypatch.delenv("SUDO_USER", raising=False)
    (tmp_path / "etc" / "deploy.d").mkdir(parents=True)
    for name in ("one", "two"):
        data = {"project_root": str(tmp_path / name), "state_dir": f"/srv/{name}-state"}
        config_path(name).write_text(yaml.safe_dump(data), encoding="utf-8")

    assert config_path("one") == tmp_path / "etc" / "deploy.d" / "one.yaml"
    assert results_dir(tmp_path / "one") == Path("/srv/one-state")
    assert results_dir(tmp_path / "two") == Path("/srv/two-state")
    assert results_dir(tmp_path / "three") == tmp_path.resolve() / "three" / ".agents" / "deploy-results"


@pytest.mark.parametrize("name", ["", "..", "../app", "a/b", ".hidden", "-x", "app\n", "a b"])
def test_a_project_name_cannot_reach_another_file(name: str) -> None:
    with pytest.raises(DeployConfigError, match="invalid project name"):
        config_path(name)
