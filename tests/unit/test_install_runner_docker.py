"""scripts/runner-docker.sh helpers and the install.sh Docker options (no root needed, changes nothing)."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

KIT_DIR = Path(__file__).resolve().parents[2]
INSTALL_SH = KIT_DIR / "install.sh"
RUNNER_DOCKER_SH = KIT_DIR / "scripts" / "runner-docker.sh"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")


def call(function: str, *args: str) -> subprocess.CompletedProcess[str]:
    script = f'source "{RUNNER_DOCKER_SH}"; {function} "$@"'
    return subprocess.run(["bash", "-c", script, "bash", *args], capture_output=True, text=True, check=False)


def test_next_subid_start_is_above_every_range(tmp_path: Path) -> None:
    subuid = tmp_path / "subuid"
    subgid = tmp_path / "subgid"
    subuid.write_text("alice:100000:65536\n# comment\nbob:165536:65536\n", encoding="utf-8")
    subgid.write_text("alice:100000:65536\ncarol:300000:1000\n", encoding="utf-8")

    result = call("next_subid_start", str(subuid), str(subgid))

    assert result.returncode == 0, result.stderr
    assert result.stdout == "301000"


def test_next_subid_start_without_ranges_uses_the_usual_base(tmp_path: Path) -> None:
    result = call("next_subid_start", str(tmp_path / "missing"))

    assert result.stdout == "100000"


@pytest.mark.parametrize("value", ["8G", "512M", "75%", "100%", "infinity", "1073741824"])
def test_valid_memory_limits(value: str) -> None:
    assert call("valid_memory_limit", value).returncode == 0


@pytest.mark.parametrize("value", ["", "0", "8g", "101%", "0%", "lots", "8G;id", "-1"])
def test_invalid_memory_limits(value: str) -> None:
    assert call("valid_memory_limit", value).returncode != 0


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (("--runner-memory", "lots"), "invalid --runner-memory: 'lots'"),
        (("--docker-data-dir", "relative/dir"), "invalid --docker-data-dir: 'relative/dir'"),
        (("--docker-data-dir", "/srv/a b"), "invalid --docker-data-dir"),
    ],
)
def test_install_rejects_invalid_docker_options(args: tuple[str, ...], message: str) -> None:
    result = subprocess.run(
        ["bash", str(INSTALL_SH), *args, "--print-layout"], capture_output=True, text=True, check=False
    )

    assert result.returncode != 0
    assert message in result.stderr


def test_install_accepts_docker_options() -> None:
    result = subprocess.run(
        ["bash", str(INSTALL_SH), "--docker-data-dir", "/srv/docker/", "--runner-memory", "8G", "--print-layout"],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr


def test_runner_docker_never_joins_the_docker_group() -> None:
    text = (KIT_DIR / "install.sh").read_text(encoding="utf-8")

    assert "readonly ADMIN_GROUPS_RE='sudo|wheel|adm|admin|docker'" in text
    assert "usermod -aG docker" not in RUNNER_DOCKER_SH.read_text(encoding="utf-8")


CHECK_SH = KIT_DIR / "scripts" / "runner-docker-check.sh"


def test_check_script_is_executable_and_documents_itself() -> None:
    result = subprocess.run([str(CHECK_SH), "--help"], capture_output=True, text=True, check=False)

    assert result.returncode == 0, result.stderr
    assert "sudo scripts/runner-docker-check.sh" in result.stdout


@pytest.mark.skipif(os.geteuid() == 0, reason="checks the non-root refusal")
def test_check_script_needs_root() -> None:
    result = subprocess.run([str(CHECK_SH)], capture_output=True, text=True, check=False)

    assert result.returncode == 2
    assert "run as root" in result.stderr


def test_install_runs_the_check_after_writing_the_runner_config() -> None:
    text = INSTALL_SH.read_text(encoding="utf-8")

    assert text.index("  setup_runner_docker\n") < text.index("  write_runner_config\n")
    assert text.index("  write_runner_config\n") < text.index("  check_runner_docker\n")
