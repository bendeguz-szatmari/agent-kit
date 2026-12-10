"""install.sh layout options, tested through --print-layout (no root needed, changes nothing)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from agentkit.syslayout import SystemLayout

INSTALL_SH = Path(__file__).resolve().parents[2] / "install.sh"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")


def run_install(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["bash", str(INSTALL_SH), *args], capture_output=True, text=True, check=False)


def printed_layout(*args: str) -> SystemLayout:
    result = run_install(*args, "--print-layout")
    assert result.returncode == 0, result.stderr
    return SystemLayout.from_mapping(yaml.safe_load(result.stdout), "install.sh --print-layout")


def test_print_layout_defaults_match_the_python_defaults() -> None:
    assert printed_layout() == SystemLayout()


def test_print_layout_applies_every_option_and_strips_trailing_slashes() -> None:
    layout = printed_layout(
        "--prefix", "/srv/kit/venv/",
        "--bin-dir", "/srv/kit/bin",
        "--etc-dir", "/srv/kit/etc",
        "--state-dir", "/srv/kit/state",
        "--runner-root", "/srv/kit/runner",
    )  # fmt: skip

    assert layout.as_dict() == {
        "prefix": "/srv/kit/venv",
        "bin_dir": "/srv/kit/bin",
        "etc_dir": "/srv/kit/etc",
        "state_dir": "/srv/kit/state",
        "runner_root": "/srv/kit/runner",
    }


@pytest.mark.parametrize(
    ("option", "value"),
    [
        ("--prefix", "relative/dir"),
        ("--bin-dir", "/usr/local/../bin"),
        ("--etc-dir", "/etc/agent kit"),
        ("--state-dir", "/var/lib/*"),
        ("--runner-root", "/"),
        ("--deploy-home", "/home/$(id)"),
    ],
)
def test_invalid_layout_paths_are_rejected(option: str, value: str) -> None:
    result = run_install(option, value, "--print-layout")

    assert result.returncode != 0
    assert f"invalid {option}" in result.stderr
