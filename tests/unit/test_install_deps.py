"""install.sh --print-deps: the prerequisite plan, computed without root and without changing anything."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

INSTALL_SH = Path(__file__).resolve().parents[2] / "install.sh"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
not_root = pytest.mark.skipif(os.geteuid() == 0, reason="root always reads the real /etc/os-release")


def run_install(
    *args: str, os_release: Path | None = None, docker: str = "rootless"
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.pop("AGENTKIT_OS_RELEASE", None)
    env["AGENTKIT_DOCKER_STATE"] = docker
    if os_release is not None:
        env["AGENTKIT_OS_RELEASE"] = str(os_release)
    return subprocess.run(
        ["bash", str(INSTALL_SH), *args], capture_output=True, text=True, env=env, check=False, timeout=120
    )


def fake_os_release(tmp_path: Path, content: str) -> Path:
    path = tmp_path / "os-release"
    path.write_text(content, encoding="utf-8")
    return path


def test_print_deps_reports_a_plan_without_root() -> None:
    result = run_install("--print-deps")

    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("dependencies (distribution: ")
    assert ("nothing to install" in result.stdout) != ("will install:" in result.stdout)


@not_root
def test_print_deps_lists_missing_extra_packages_for_the_detected_manager(tmp_path: Path) -> None:
    os_release = fake_os_release(tmp_path, 'ID=linuxmint\nID_LIKE="ubuntu debian"\n')

    result = run_install("--extra-packages", "agentkit-no-such-package-1", "--print-deps", os_release=os_release)

    assert result.returncode == 0, result.stderr
    assert "distribution: linuxmint apt" in result.stdout
    assert "distro packages (apt):" in result.stdout
    assert "agentkit-no-such-package-1" in result.stdout


@pytest.mark.parametrize(
    ("os_id", "manager"),
    [("rocky", "dnf"), ('"opensuse-leap"', "zypper"), ("arch", "pacman"), ("almalinux", "dnf")],
)
@not_root
def test_print_deps_detects_the_package_manager(tmp_path: Path, os_id: str, manager: str) -> None:
    os_release = fake_os_release(tmp_path, f"ID={os_id}\n")

    result = run_install("--extra-packages", "agentkit-no-such-package-1", "--print-deps", os_release=os_release)

    assert result.returncode == 0, result.stderr
    assert f"distro packages ({manager}): " in result.stdout


@not_root
def test_print_deps_on_an_unknown_distribution_lists_what_to_install_by_hand(tmp_path: Path) -> None:
    os_release = fake_os_release(tmp_path, "ID=gentoo\n")

    result = run_install("--extra-packages", "agentkit-no-such-package-1", "--print-deps", os_release=os_release)

    assert result.returncode == 0, result.stderr
    assert "distribution: gentoo unsupported" in result.stdout
    assert "unsupported distribution: install these yourself:" in result.stdout
    assert "agentkit-no-such-package-1 (--extra-packages)" in result.stdout


@not_root
@pytest.mark.parametrize(("os_id", "manager"), [("ubuntu\nVERSION_CODENAME=noble", "apt"), ("fedora", "dnf")])
def test_print_deps_plans_docker_from_its_repository_when_missing(
    tmp_path: Path, os_id: str, manager: str
) -> None:
    os_release = fake_os_release(tmp_path, f"ID={os_id}\n")

    result = run_install("--print-deps", os_release=os_release, docker="absent")

    assert result.returncode == 0, result.stderr
    assert f"Docker's package repository (https://download.docker.com/linux, {manager})" in result.stdout
    assert "docker-ce docker-ce-cli containerd.io docker-ce-rootless-extras" in result.stdout


@not_root
def test_print_deps_adds_only_the_rootless_extras_to_docker_from_its_repository(tmp_path: Path) -> None:
    os_release = fake_os_release(tmp_path, "ID=debian\nVERSION_CODENAME=bookworm\n")

    result = run_install("--print-deps", os_release=os_release, docker="repo")

    assert result.returncode == 0, result.stderr
    assert "Docker's package repository" not in result.stdout
    assert "(apt): docker-ce-rootless-extras" in result.stdout


@not_root
@pytest.mark.parametrize(("os_id", "docker", "reason"), [
    ("arch", "absent", "no Docker repository for this distribution"),
    ("ubuntu", "foreign", "Docker is installed, but not from Docker's repository"),
])  # fmt: skip
def test_print_deps_explains_when_rootless_docker_cannot_be_installed(
    tmp_path: Path, os_id: str, docker: str, reason: str
) -> None:
    os_release = fake_os_release(tmp_path, f"ID={os_id}\n")

    result = run_install("--print-deps", os_release=os_release, docker=docker)

    assert result.returncode == 0, result.stderr
    assert f"rootless Docker: {reason}" in result.stdout
    assert "--no-docker" in result.stdout


@not_root
def test_no_docker_plans_no_docker(tmp_path: Path) -> None:
    os_release = fake_os_release(tmp_path, "ID=ubuntu\nVERSION_CODENAME=noble\n")

    result = run_install("--no-docker", "--print-deps", os_release=os_release, docker="absent")

    assert result.returncode == 0, result.stderr
    assert "docker" not in result.stdout.lower()


def test_deps_script_pins_the_docker_repository_key() -> None:
    text = (INSTALL_SH.parent / "scripts" / "deps.sh").read_text(encoding="utf-8")

    assert 'readonly DOCKER_APT_KEY_FPR="9DC858229FC7DD38854AE2D88D81803C0EBFCD88"' in text


def test_deps_script_pins_versions_and_uv_checksums() -> None:
    script = INSTALL_SH.parent / "scripts" / "deps.sh"
    text = script.read_text(encoding="utf-8")

    for constant in ("UV_VERSION=", "ANSIBLE_CORE_VERSION=", "ANSIBLE_LINT_VERSION="):
        assert f"readonly {constant}" in text
    assert text.count("-unknown-linux-") >= 4, "one pinned SHA-256 per uv target"


@pytest.mark.parametrize("names", ["bad;name", "-oDebug::pkg", "a b$(id)", "x|y"])
def test_invalid_extra_package_names_are_rejected(names: str) -> None:
    result = run_install("--extra-packages", names, "--print-deps")

    assert result.returncode != 0
    assert "invalid package name in --extra-packages" in result.stderr
