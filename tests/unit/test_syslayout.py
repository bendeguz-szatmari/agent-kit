"""Tests for agentkit.syslayout (configurable system locations)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

from agentkit import syslayout
from agentkit.syslayout import LAYOUT_FILE_ENV, LayoutError, SystemLayout, load_layout

CUSTOM = {
    "prefix": "/srv/kit/venv",
    "bin_dir": "/srv/kit/bin",
    "etc_dir": "/srv/kit/etc",
    "state_dir": "/srv/kit/state",
    "runner_root": "/srv/kit/runner",
}


def custom_file(tmp_path: Path) -> Path:
    path = tmp_path / "layout.yaml"
    path.write_text("".join(f"{k}: {v}\n" for k, v in CUSTOM.items()), encoding="utf-8")
    return path


@pytest.fixture
def dev_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SUDO_USER", raising=False)
    monkeypatch.setattr(syslayout, "_package_root_owned", lambda: False)
    monkeypatch.setattr(syslayout, "ANCHOR_FILE", Path("/nonexistent/agentkit/layout.yaml"))


def test_defaults_are_the_historical_locations() -> None:
    layout = SystemLayout()

    assert layout.as_dict() == {
        "prefix": "/opt/agentkit",
        "bin_dir": "/usr/local/bin",
        "etc_dir": "/etc/agentkit",
        "state_dir": "/var/lib/agentkit",
        "runner_root": "/var/lib/agentkit-runner",
    }
    assert layout.deploy_bin == "/usr/local/bin/agentkit-deploy"
    assert layout.runner_exec_bin == "/usr/local/bin/agentkit-runner-exec"
    assert layout.deploy_config("app") == Path("/etc/agentkit/deploy.d/app.yaml")
    assert layout.runner_config == Path("/etc/agentkit/runner.yaml")
    assert layout.exchange_root == Path("/var/lib/agentkit/exchange")
    assert layout.safe_path == "/usr/local/bin:/usr/bin:/bin"


def test_safe_path_does_not_repeat_a_system_bin_dir() -> None:
    assert SystemLayout(bin_dir=Path("/usr/bin")).safe_path == "/usr/bin:/bin"


@pytest.mark.usefixtures("dev_mode")
def test_load_layout_without_any_file_returns_defaults() -> None:
    assert load_layout({}) == SystemLayout()


@pytest.mark.usefixtures("dev_mode")
def test_load_layout_reads_the_env_file_in_dev_mode(tmp_path: Path) -> None:
    layout = load_layout({LAYOUT_FILE_ENV: str(custom_file(tmp_path))})

    assert layout.as_dict() == CUSTOM
    assert layout.deploy_bin == "/srv/kit/bin/agentkit-deploy"


@pytest.mark.usefixtures("dev_mode")
def test_partial_file_keeps_defaults_for_missing_keys(tmp_path: Path) -> None:
    path = tmp_path / "layout.yaml"
    path.write_text("bin_dir: /opt/bin\n", encoding="utf-8")

    layout = load_layout({LAYOUT_FILE_ENV: str(path)})

    assert layout == SystemLayout(bin_dir=Path("/opt/bin"))


@pytest.mark.usefixtures("dev_mode")
def test_env_override_is_ignored_under_sudo(tmp_path: Path) -> None:
    layout = load_layout({LAYOUT_FILE_ENV: str(custom_file(tmp_path)), "SUDO_USER": "agent"})

    assert layout == SystemLayout()


@pytest.mark.usefixtures("dev_mode")
def test_env_override_is_ignored_for_a_root_owned_install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(syslayout, "_package_root_owned", lambda: True)

    layout = load_layout({LAYOUT_FILE_ENV: str(custom_file(tmp_path))})

    assert layout == SystemLayout()


@pytest.mark.usefixtures("dev_mode")
def test_trusted_context_reads_the_anchor_only_when_root_owned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(syslayout, "ANCHOR_FILE", custom_file(tmp_path))  # owned by the test user

    with pytest.raises(LayoutError, match="owned by root"):
        load_layout({"SUDO_USER": "agent"})


@pytest.mark.usefixtures("dev_mode")
def test_generated_module_wins_over_env_and_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    module = ModuleType("agentkit._layout")
    module.LAYOUT = {**CUSTOM, "bin_dir": "/generated/bin"}  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "agentkit._layout", module)

    layout = load_layout({LAYOUT_FILE_ENV: str(custom_file(tmp_path))})

    assert layout.bin_dir == Path("/generated/bin")


@pytest.mark.usefixtures("dev_mode")
@pytest.mark.parametrize(
    "content",
    [
        "bin_dir: relative/bin\n",
        "bin_dir: /usr/local/../bin\n",
        "bin_dir: /a b\n",
        "bin_dir: /a*\n",
        "other: /x\n",
    ],
)
def test_invalid_layout_files_are_rejected(tmp_path: Path, content: str) -> None:
    path = tmp_path / "layout.yaml"
    path.write_text(content, encoding="utf-8")

    with pytest.raises(LayoutError):
        load_layout({LAYOUT_FILE_ENV: str(path)})


@pytest.mark.usefixtures("dev_mode")
def test_missing_env_file_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(LayoutError, match="does not exist"):
        load_layout({LAYOUT_FILE_ENV: str(tmp_path / "missing.yaml")})


@pytest.mark.usefixtures("dev_mode")
def test_symlinked_layout_file_is_rejected(tmp_path: Path) -> None:
    link = tmp_path / "link.yaml"
    link.symlink_to(custom_file(tmp_path))

    with pytest.raises(LayoutError, match="symlink"):
        load_layout({LAYOUT_FILE_ENV: str(link)})


def test_module_main_prints_the_effective_layout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(LAYOUT_FILE_ENV, str(custom_file(tmp_path)))
    monkeypatch.delenv("SUDO_USER", raising=False)

    result = subprocess.run(
        [sys.executable, "-m", "agentkit.syslayout"], capture_output=True, text=True, check=False
    )

    assert result.returncode == 0, result.stderr
    assert "bin_dir: /srv/kit/bin" in result.stdout
