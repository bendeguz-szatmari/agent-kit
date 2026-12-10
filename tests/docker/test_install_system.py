"""install.sh --system on fresh distribution containers: prerequisites are installed, the second run is a no-op.

Slow (a few minutes per distribution, needs network). Skipped without a working docker or with
AGENTKIT_SKIP_DOCKER=1. Select one distribution with -k, e.g. `pytest tests/docker -k ubuntu`.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

KIT_DIR = Path(__file__).resolve().parents[2]
IGNORED = shutil.ignore_patterns(".git", ".venv", "__pycache__", ".mypy_cache", ".pytest_cache", ".ruff_cache")
IMAGES = {
    "ubuntu": "ubuntu:24.04",
    "debian": "debian:12",
    "rocky": "rockylinux:9",
    "fedora": "fedora:41",
}
SAFE_PATH = "/usr/local/bin:/usr/bin:/bin"
INSTALL = (
    "cd /opt/agent-kit && ./install.sh --system --yes --orchestrator-user tester --deploy-user deploy"
    " --project /srv/proj --remote-url /srv/origin.git </dev/null"
)
# The sudo package (installed by install.sh) ships /etc/sudoers with the includedir line; an image that
# already has sudo gets it added here, as an admin would with visudo.
SETUP = r"""
set -e
useradd -m tester
mkdir -p /srv/proj /srv/origin.git
echo '# demo' > /srv/proj/README.md
chown -R tester: /srv/proj
if [ -e /etc/sudoers ] && ! grep -qE '^[@#]includedir /etc/sudoers.d' /etc/sudoers; then
  echo '@includedir /etc/sudoers.d' >> /etc/sudoers
fi
"""
# Turn /srv/proj into a real repository with its origin once git exists (install.sh installed it).
MAKE_REPOS = r"""
set -e
git init -q --bare /srv/origin.git
runuser -u tester -- git -C /srv/proj init -q
runuser -u tester -- git -C /srv/proj remote add origin /srv/origin.git
"""
INSTALL_TIMEOUT = 1200


def docker_usable() -> bool:
    if os.environ.get("AGENTKIT_SKIP_DOCKER") == "1" or shutil.which("docker") is None:
        return False
    return subprocess.run(["docker", "info"], capture_output=True, check=False).returncode == 0


pytestmark = [
    pytest.mark.docker,
    pytest.mark.skipif(not docker_usable(), reason="docker unavailable or AGENTKIT_SKIP_DOCKER=1"),
]


def sh(container: str, script: str, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", "exec", "-i", container, "bash", "-c", script],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def ok(container: str, script: str, timeout: int = 120) -> str:
    result = sh(container, script, timeout)
    assert result.returncode == 0, f"{script}\n--- stdout\n{result.stdout}\n--- stderr\n{result.stderr}"
    return result.stdout


@pytest.fixture(params=sorted(IMAGES), ids=sorted(IMAGES))
def container(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[str]:
    name = f"agentkit-install-{request.param}-{uuid.uuid4().hex[:8]}"
    subprocess.run(
        ["docker", "run", "-d", "--name", name, IMAGES[request.param], "sleep", "infinity"],
        capture_output=True,
        check=True,
        timeout=600,
    )
    try:
        shutil.copytree(KIT_DIR, tmp_path / "agent-kit", ignore=IGNORED)
        subprocess.run(["docker", "cp", str(tmp_path / "agent-kit"), f"{name}:/opt/agent-kit"], check=True)
        ok(name, SETUP)
        yield name
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, check=False)


def ansible_version(container: str) -> tuple[int, ...]:
    out = ok(container, f"PATH={SAFE_PATH} ansible-playbook --version")
    match = re.search(r"\[core (\d+)\.(\d+)\.(\d+)", out)
    assert match, out
    return tuple(int(part) for part in match.groups())


def test_system_install_installs_prerequisites_and_is_idempotent(container: str) -> None:
    check_only = sh(container, INSTALL.replace("--yes", "--no-install-deps"))
    assert check_only.returncode != 0
    assert "missing prerequisites (--no-install-deps):" in check_only.stderr
    unconfirmed = sh(container, INSTALL.replace(" --yes", ""))
    assert unconfirmed.returncode != 0
    assert "re-run with --yes" in unconfirmed.stderr
    assert sh(container, "command -v jq").returncode != 0, "nothing may be installed without confirmation"

    started = time.monotonic()
    first = sh(container, INSTALL, timeout=INSTALL_TIMEOUT)
    first_duration = time.monotonic() - started
    assert first.returncode == 0, f"--- stdout\n{first.stdout}\n--- stderr\n{first.stderr}"
    assert "will install:" in first.stdout
    print(first.stdout)

    for tool in ("uv", "uvx", "agentctl", "agentkit-deploy", "ansible-lint"):
        ok(container, f"test -x /usr/local/bin/{tool}")
    for tool in ("jq", "setfacl", "getfacl", "git", "ansible-playbook", "ansible-galaxy", "runuser"):
        ok(container, f"PATH={SAFE_PATH}:/usr/sbin:/sbin command -v {tool}")
    assert ansible_version(container) >= (2, 16, 0)
    # Root-owned, but usable by the deploy user (managed Python and tools venv readable).
    ok(container, f"runuser -u deploy -- env PATH={SAFE_PATH} ansible-lint --version", timeout=300)
    ok(container, f"runuser -u deploy -- env PATH={SAFE_PATH} ansible-playbook --version")
    assert "agentkit-deploy" in ok(container, "sudo -l -U agentkit-runner")
    assert "agentkit-runner-exec" in ok(container, "sudo -l -U tester")

    ok(container, MAKE_REPOS)
    started = time.monotonic()
    second = sh(container, INSTALL, timeout=INSTALL_TIMEOUT)
    second_duration = time.monotonic() - started
    assert second.returncode == 0, f"--- stdout\n{second.stdout}\n--- stderr\n{second.stderr}"
    assert "nothing to install" in second.stdout
    assert "will install:" not in second.stdout
    print(f"{container}: first run {first_duration:.0f}s, second run {second_duration:.0f}s")
