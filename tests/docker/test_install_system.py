"""install.sh --system on fresh distribution containers: prerequisites are installed, the second run is a no-op.

Slow (a few minutes per distribution, needs network). Skipped without a working docker or with
AGENTKIT_SKIP_DOCKER=1. Select one distribution with -k, e.g. `pytest tests/docker -k ubuntu`.
"""

from __future__ import annotations

import os
import pty
import re
import select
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
# No --orchestrator-user: install.sh creates the default user "orchestrator" itself.
INSTALL = (
    "cd /opt/agent-kit && ./install.sh --system --yes --deploy-user deploy"
    " --project /srv/proj --remote-url /srv/origin.git </dev/null"
)
# The server is not prepared by hand: no orchestrator user, no sudoers edits.
SETUP = r"""
set -e
mkdir -p /srv/proj /srv/origin.git
echo '# demo' > /srv/proj/README.md
"""
# Turn /srv/proj into a real repository with its origin once git exists (install.sh installed it), owned by
# the orchestrator user that install.sh created.
MAKE_REPOS = r"""
set -e
chown -R orchestrator: /srv/proj
git init -q --bare /srv/origin.git
runuser -u orchestrator -- git -C /srv/proj init -q
runuser -u orchestrator -- git -C /srv/proj remote add origin /srv/origin.git
"""
# An existing admin user is refused as orchestrator.
ADMIN_USER = "groupadd -f docker && useradd -m -G docker admin1"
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
        [
            "docker",
            "run",
            "-d",
            "--name",
            name,
            "--tmpfs",
            "/mnt/big:exec",
            IMAGES[request.param],
            "sleep",
            "infinity",
        ],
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
    # Docker comes from Docker's repository; without systemd (a plain container) the daemon is skipped.
    ok(container, "command -v dockerd-rootless-setuptool.sh && command -v newuidmap")
    assert "rootless Docker skipped: systemd is not running here" in first.stderr
    assert "env_file" not in ok(container, "cat /etc/agentkit/runner.yaml")

    for tool in ("uv", "uvx", "agentctl", "agentkit-deploy", "ansible-lint"):
        ok(container, f"test -x /usr/local/bin/{tool}")
    for tool in ("jq", "setfacl", "getfacl", "git", "ansible-playbook", "ansible-galaxy", "runuser"):
        ok(container, f"PATH={SAFE_PATH}:/usr/sbin:/sbin command -v {tool}")
    assert ansible_version(container) >= (2, 16, 0)
    # Root-owned, but usable by the deploy user (managed Python and tools venv readable).
    ok(container, f"runuser -u deploy -- env PATH={SAFE_PATH} ansible-lint --version", timeout=300)
    ok(container, f"runuser -u deploy -- env PATH={SAFE_PATH} ansible-playbook --version")
    assert "agentkit-deploy" in ok(container, "sudo -l -U agentkit-runner")
    assert "agentkit-runner-exec" in ok(container, "sudo -l -U orchestrator")
    # Server preparation done by install.sh: the user, its closed home and the sudoers includedir line.
    assert "created orchestrator user: orchestrator" in first.stdout
    assert ok(container, "stat -c %a ~orchestrator").strip() in ("700", "750")  # by distribution
    assert sh(container, "id -nG orchestrator | grep -qwE 'sudo|wheel|adm|docker'").returncode != 0
    ok(container, "grep -qE '^[@#]includedir /etc/sudoers.d' /etc/sudoers && visudo -c")

    ok(container, MAKE_REPOS)
    started = time.monotonic()
    second = sh(container, INSTALL, timeout=INSTALL_TIMEOUT)
    second_duration = time.monotonic() - started
    assert second.returncode == 0, f"--- stdout\n{second.stdout}\n--- stderr\n{second.stderr}"
    assert "nothing to install" in second.stdout
    assert "will install:" not in second.stdout
    assert "orchestrator user exists: orchestrator" in second.stdout
    print(f"{container}: first run {first_duration:.0f}s, second run {second_duration:.0f}s")
    without_docker = ok(container, INSTALL.replace("--system", "--system --no-docker"), timeout=INSTALL_TIMEOUT)
    assert "rootless Docker: skipped (--no-docker)" in without_docker
    check_update(container)
    check_admin_repo(container)
    check_several_projects(container)
    check_migration(container)
    check_runner_move(container)

    ok(container, ADMIN_USER)
    as_admin = INSTALL.replace("--system", "--system --orchestrator-user admin1")
    refused = sh(container, as_admin, timeout=INSTALL_TIMEOUT)
    assert refused.returncode != 0
    assert "is in an admin group" in refused.stderr


UPDATE = "cd /opt/agent-kit && ./install.sh --update {} </dev/null"


def check_update(container: str) -> None:
    """--update after an install: saved options reused, one overridden, project files backed up and refreshed."""
    ok(container, f"runuser -u orchestrator -- env PATH={SAFE_PATH} bash /opt/agent-kit/install.sh /srv/proj")
    deploy_before = ok(container, "cat /etc/agentkit/deploy.d/proj.yaml")

    dry = ok(container, UPDATE.format("--dry-run"))
    assert re.search(r"project\s+/srv/proj\s+\(saved\)", dry), dry
    assert re.search(r"docker\s+0\s+\(saved\)", dry), dry
    assert "dry run: nothing was changed" in dry
    assert sh(container, "test -e /srv/proj/.agents/state/paused").returncode != 0

    unconfirmed = sh(container, UPDATE.format(""))
    assert unconfirmed.returncode != 0
    assert "re-run with --yes" in unconfirmed.stderr

    update = ok(container, UPDATE.format("--yes --runner-memory 50%"), timeout=INSTALL_TIMEOUT)
    print(update)
    assert re.search(r"runner_memory\s+50%\s+\(override\)", update), update
    assert "rootless Docker: skipped (--no-docker)" in update
    assert "changed: 0 files" in update.splitlines()
    # The template profile is still full of TODOs: validation fails, so the pipeline stays paused.
    assert "the pipeline stays paused" in update
    assert "agentkit-validate failed" in update
    assert ok(container, "cat /srv/proj/.agents/state/paused").strip() == "paused by install.sh --update"
    conf = ok(container, "cat /etc/agentkit/install.conf")
    for line in ("orchestrator_user=orchestrator", "docker=0", "runner_memory=50%"):
        assert line in conf.splitlines(), conf
    assert "project=/srv/proj" in ok(container, "cat /etc/agentkit/projects/proj.conf").splitlines()
    assert ok(container, "cat /etc/agentkit/deploy.d/proj.yaml") == deploy_before
    backup = ok(container, "ls -d ~orchestrator/agentkit-backups/proj-*").strip()
    for name in ("state/pipeline.db", "project-files.tar.gz", "kit.txt", "install.conf"):
        ok(container, f"runuser -u orchestrator -- test -s {backup}/{name}")
    assert ok(container, f"stat -c '%U %a' {backup}").strip() == "orchestrator 700"
    # --no-deploy on a server that had deploy: no deploy rule any more, leftovers named, nothing deleted.
    no_deploy = sh(container, UPDATE.format("--yes --no-deploy"), timeout=INSTALL_TIMEOUT)
    assert no_deploy.returncode == 0, f"{no_deploy.stdout}\n{no_deploy.stderr}"
    assert "deploy is off (--no-deploy), but these are left from an earlier install" in no_deploy.stderr
    assert "agentkit-deploy" not in ok(container, "cat /etc/sudoers.d/agentkit")
    assert "deploy=0" in ok(container, "cat /etc/agentkit/projects/proj.conf").splitlines()
    ok(container, "id deploy && test -f /etc/agentkit/deploy.d/proj.yaml.disabled")


ORCH = f"runuser -u orchestrator -- env PATH={SAFE_PATH} HOME=/home/orchestrator"


def check_admin_repo(container: str) -> None:
    """Admin repo mode: a local hub next to the checkout, the system part without and with deploy, the hub
    backed up."""
    ok(
        container,
        f"{ORCH} git config --global user.name Alice && {ORCH} git config --global user.email a@example.com",
    )
    admin = "/home/orchestrator/projects/app-admin"
    created = ok(
        container, f"{ORCH} bash /opt/agent-kit/install.sh --admin-repo --code-url /srv/origin.git {admin}"
    )
    assert "admin repo: new local hub" in created, created
    assert ok(container, f"{ORCH} git -C {admin}.git rev-list --count main").strip() == "1"
    assert "code_remote_url: /srv/origin.git" in ok(container, f"cat {admin}/.agents/profile.yaml")

    system = ok(
        container,
        f"cd /opt/agent-kit && ./install.sh --system --yes --no-docker --no-deploy --project {admin}",
        timeout=INSTALL_TIMEOUT,
    )
    assert "deploy is off" in system or "no deploy rule" in system, system
    update = ok(container, UPDATE.format("--yes"), timeout=INSTALL_TIMEOUT)
    assert "backup: admin hub" in update, update
    backup = ok(container, "ls -d ~orchestrator/agentkit-backups/app-admin-*").strip()
    ok(container, f"runuser -u orchestrator -- git bundle list-heads {backup}/admin-hub.bundle")

    # Deploy on: the deploy user mirrors the admin repo too, so its URL (here the local hub) is required
    with_deploy = f"cd /opt/agent-kit && ./install.sh --system --yes --no-docker --deploy --project {admin}"
    refused = sh(container, f"{with_deploy} --remote-url /srv/origin.git", timeout=INSTALL_TIMEOUT)
    assert refused.returncode != 0
    assert "--admin-remote-url" in refused.stderr, refused.stderr
    deployed = ok(
        container,
        f"{with_deploy} --remote-url /srv/origin.git --admin-remote-url {admin}.git",
        timeout=INSTALL_TIMEOUT,
    )
    assert f"read access to the admin repo hub {admin}.git" in deployed, deployed
    assert f"admin_remote_url: {admin}.git" in ok(container, "cat /etc/agentkit/deploy.d/app-admin.yaml")
    ok(container, f"runuser -u deploy -- git -c safe.directory='*' -C {admin}.git rev-parse main")
    plan = ok(container, UPDATE.format("--dry-run"), timeout=INSTALL_TIMEOUT)
    assert f"{admin}.git" in plan, plan


KIT = "cd /opt/agent-kit && ./install.sh {} </dev/null"
AS_RUNNER = "runuser -u agentkit-runner -- sudo -n -u deploy /usr/local/bin/agentkit-deploy"


def fingerprint(container: str) -> str:
    """Everything in /etc that belongs to the install itself and to the project `proj`."""
    files = "/etc/agentkit/install.conf /etc/agentkit/*/proj.* /etc/sudoers.d/agentkit"
    return ok(container, f"sha256sum {files}")


def check_several_projects(container: str) -> None:
    """A second project is added, updated, given deploy and removed; `proj` and its deploy never change."""
    ok(container, UPDATE.format("--yes --project /srv/proj --deploy"), timeout=INSTALL_TIMEOUT)
    before = fingerprint(container)
    ok(container, "cp -a /srv/proj /srv/two && rm -rf /srv/two/.agents /srv/two/.claude")
    created = ok(container, f"{ORCH} bash /opt/agent-kit/install.sh /srv/two")
    assert "--add-project /srv/two" in created, created

    ok(container, KIT.format("--add-project /srv/two --no-deploy"), timeout=INSTALL_TIMEOUT)
    assert fingerprint(container) == before
    assert "deploy=0" in ok(container, "cat /etc/agentkit/projects/two.conf").splitlines()
    assert sh(container, "runuser -u agentkit-runner -- test -x /srv/two").returncode != 0
    again = sh(container, KIT.format("--add-project /srv/two --no-deploy"))
    assert again.returncode != 0 and "already registered" in again.stderr
    refused = sh(container, f"{AS_RUNNER} smoke two staging")
    assert "deploy is not set up for project 'two'" in refused.stderr, refused.stderr
    allowed = sh(container, f"{AS_RUNNER} smoke proj staging")  # the empty origin has no profile: fails later
    assert allowed.returncode != 0 and "is not set up" not in allowed.stderr, allowed.stderr

    ok(container, "rm -rf ~orchestrator/agentkit-backups && echo old > /srv/two/.claude/agents/qa.md")
    ok(container, UPDATE.format("--yes"), timeout=INSTALL_TIMEOUT)
    backups = ok(container, "ls ~orchestrator/agentkit-backups")
    assert all(re.search(rf"^{name}-2", backups, re.MULTILINE) for name in ("proj", "two", "app-admin")), backups
    ok(container, "cmp /srv/two/.claude/agents/qa.md /opt/agent-kit/agents/qa.md")
    assert fingerprint(container) == before

    ambiguous = sh(container, UPDATE.format("--yes --deploy"))
    assert ambiguous.returncode != 0 and "need --project <path>" in ambiguous.stderr
    to_two = "--yes --project /srv/two {}"
    ok(container, UPDATE.format(to_two.format("--deploy --remote-url /srv/origin.git")), timeout=INSTALL_TIMEOUT)
    assert "project_root: /srv/two" in ok(container, "cat /etc/agentkit/deploy.d/two.yaml")
    ok(container, UPDATE.format(to_two.format("--no-deploy")), timeout=INSTALL_TIMEOUT)
    ok(container, "test ! -e /etc/agentkit/deploy.d/two.yaml && test -f /etc/agentkit/deploy.d/two.yaml.disabled")

    removed = ok(container, KIT.format("--remove-project two"))
    assert "Project two removed" in removed
    ok(container, "test ! -e /etc/agentkit/projects/two.conf && test -d /srv/two/.agents")
    assert fingerprint(container) == before


def check_migration(container: str) -> None:
    """An install from before projects/ (one project in install.conf, one deploy.yaml) is updated."""
    ok(
        container,
        "cd /etc/agentkit && cat projects/proj.conf >> install.conf && mv deploy.d/proj.yaml deploy.yaml"
        " && echo 'token_file: /home/deploy/.token' >> deploy.yaml && rm -r projects deploy.d",
    )

    dry = ok(container, UPDATE.format("--dry-run"))
    assert re.search(r"project\s+/srv/proj\s+\(saved\)", dry), dry
    ok(container, "test -f /etc/agentkit/deploy.yaml && test ! -e /etc/agentkit/projects")

    ok(container, UPDATE.format("--yes"), timeout=INSTALL_TIMEOUT)
    assert "token_file: /home/deploy/.token" in ok(container, "cat /etc/agentkit/deploy.d/proj.yaml")
    assert ok(container, "ls /etc/agentkit/projects").split() == ["proj.conf"]
    assert "project=" not in ok(container, "cat /etc/agentkit/install.conf")
    ok(container, "test -f /etc/agentkit/deploy.yaml.migrated && test ! -e /etc/agentkit/deploy.yaml")
    assert "agentkit-deploy check *" in ok(container, "cat /etc/sudoers.d/agentkit")


RUNNER_FILES = r"""
set -e
cd /var/lib/agentkit-runner
runuser -u agentkit-runner -- mkdir -p .local/bin proj/work/T-1
runuser -u agentkit-runner -- sh -c 'echo login >.credentials && chmod 600 .credentials'
runuser -u agentkit-runner -- ln -s /var/lib/agentkit-runner/.credentials .local/bin/tool
"""


def check_runner_move(container: str) -> None:
    """--update --runner-root moves the runner's home to another file system and back."""
    old, new = "/var/lib/agentkit-runner", "/mnt/big/agentkit/runner"
    ok(container, RUNNER_FILES)
    # The disk and the directory on it belong to a user, who has other files on the disk.
    asked = "/mnt/big/agentkit"
    ok(container, f"touch /mnt/big/other && install -d -m 0700 {asked} && chown 4242:4242 /mnt/big {asked}")
    move = f"--yes --runner-root {asked}"

    refused = sh(container, INSTALL.replace("--system", f"--system --runner-root {new}"))
    assert refused.returncode != 0 and "install.sh --update --runner-root" in refused.stderr, refused.stderr
    dry = ok(container, UPDATE.format(f"--dry-run --runner-root {asked}"))
    assert f"move:     runner root {old} (" in dry and f"-> {new}" in dry, dry
    assert ok(container, f"stat -c '%u %a' {asked}").strip() == "4242 700"
    ok(container, f"test ! -e {new} && test ! -L {old}")

    subprocess.run(
        ["docker", "exec", "-d", container, "runuser", "-u", "agentkit-runner", "--", "sleep", "3000"], check=True
    )
    busy = sh(container, UPDATE.format(move), timeout=INSTALL_TIMEOUT)
    assert busy.returncode != 0 and "still runs processes" in busy.stderr, busy.stderr
    ok(container, f"test -d {old} && test ! -L {old}")
    # no pkill or pidof in some images
    ok(container, "kill $(find /proc -maxdepth 1 -name '[0-9]*' -user agentkit-runner -printf '%f ')")

    moved = ok(container, UPDATE.format(move), timeout=INSTALL_TIMEOUT)
    assert f"runner root: now {new}" in moved, moved
    check_runner_root(container, new)
    assert ok(container, f"stat -c '%u %a' {asked}").strip() == "0 755"
    assert ok(container, "stat -c %u /mnt/big").strip() == "4242"
    assert ok(container, f"readlink {old}").strip() == new
    ok(container, f"test ! -e {old}.agentkit-old && test ! -e {new}.agentkit-move")
    again = ok(container, UPDATE.format("--yes"), timeout=INSTALL_TIMEOUT)
    assert "move:" not in again
    same = ok(container, UPDATE.format(f"--dry-run --runner-root {asked}"))
    assert "move:" not in same

    ok(container, UPDATE.format(f"--yes --runner-root {old}"), timeout=INSTALL_TIMEOUT)
    check_runner_root(container, old)
    assert ok(container, f"readlink {new}").strip() == old


def check_runner_root(container: str, root: str) -> None:
    ok(container, f"test -d {root} && test ! -L {root}")
    assert ok(container, "getent passwd agentkit-runner").split(":")[5] == root
    for file in ("runner.yaml", "layout.yaml"):
        assert f"runner_root: {root}" in ok(container, f"cat /etc/agentkit/{file}").splitlines()
    assert ok(container, f"stat -c '%U %a' {root}/.credentials").strip() == "agentkit-runner 600"
    assert ok(container, f"runuser -u agentkit-runner -- cat {root}/.local/bin/tool").strip() == "login"
    ok(container, f"runuser -u orchestrator -- test -x {root}")
    assert sh(container, f"runuser -u orchestrator -- ls {root}").returncode != 0


# A project origin the orchestrator may read and push to, and the kit as a checkout with a remote.
WIZARD_SETUP = f"""
set -e
apt-get update -q >/dev/null && apt-get install -y -q --no-install-recommends git >/dev/null
useradd --create-home --shell /bin/bash orchestrator
git config --global user.name Alice && git config --global user.email a@example.com
{ORCH} git config --global user.name Alice && {ORCH} git config --global user.email a@example.com
git config --global init.defaultBranch main
rm -rf /srv/origin.git /srv/proj && git init -q --bare /srv/origin.git
git clone -q /srv/origin.git /tmp/seed 2>/dev/null && cd /tmp/seed
echo '# demo' >README.md && git add -A && git commit -q -m init && git push -q origin HEAD:main
chown -R orchestrator: /srv/origin.git
chown -R root: /opt/agent-kit && cd /opt/agent-kit
git init -q && git add -A && git commit -q -m kit
git clone -q --bare /opt/agent-kit /opt/kit.git
git remote add origin /opt/kit.git && git fetch -q && git branch -q -u origin/main
"""


def wizard(container: str, *answers: tuple[str, str]) -> str:
    """Run install.sh on a pseudo-terminal; type each answer once its prompt is on the screen."""
    master, slave = pty.openpty()
    command = ["docker", "exec", "-it", container, "/opt/agent-kit/install.sh"]
    process = subprocess.Popen(command, stdin=slave, stdout=slave, stderr=slave, close_fds=True)
    os.close(slave)
    out, seen, waiting = "", 0, list(answers)
    deadline = time.monotonic() + INSTALL_TIMEOUT
    try:
        while True:
            assert time.monotonic() < deadline, f"timed out waiting for {waiting[:1]}:\n{out}"
            if select.select([master], [], [], 1)[0]:
                try:
                    chunk = os.read(master, 65536)
                except OSError:  # the other end is closed
                    break
                out += chunk.decode(errors="replace").replace("\r", "")
            elif process.poll() is not None:
                break
            if waiting and (found := out.find(waiting[0][0], seen)) >= 0:
                seen = found + len(waiting[0][0])
                os.write(master, f"{waiting.pop(0)[1]}\n".encode())
        assert process.wait(timeout=60) == 0, out
    finally:
        process.kill()
        os.close(master)
    assert not waiting, f"never asked: {waiting}\n{out}"
    print(out)
    return out


@pytest.mark.parametrize("container", ["ubuntu"], indirect=True)
def test_wizard_installs_and_upgrades(container: str) -> None:
    ok(container, WIZARD_SETUP, timeout=300)

    out = wizard(
        container,
        ("User [orchestrator]:", ""),
        ("Choice [1]:", "1"),
        ("Git URL:", "/srv/origin.git"),
        ("Choice [1]:", "1"),
        ("Directory [", ""),
        ("Set up deploy? [Y/n]", ""),
        ("Deploy user (created if missing) [deploy]:", ""),
        ("Git URL for the deploy user [/srv/origin.git]:", ""),
        ("Set up rootless Docker? [y/N]", ""),
        ("Install Claude Code for agentkit-runner? [Y/n]", "n"),
        ("Packages, separated by spaces [none]:", ""),
        ("Change them? [y/N]", ""),
        ("Start? [y/N]", "y"),
    )
    assert "It cannot be set up right now: systemd is not running here." in out
    assert "[10/10] Save the options" in out
    assert "Configure the project" in out
    project = "/home/orchestrator/projects/origin"
    ok(container, f"{ORCH} test -f {project}/.claude/agents/qa.md")
    conf = ok(container, "cat /etc/agentkit/install.conf /etc/agentkit/projects/origin.conf").splitlines()
    assert {f"project={project}", "remote_url=/srv/origin.git", "deploy=1", "docker=0"} <= set(conf)

    ok(container, f"cd {project} && {ORCH} git add -A && {ORCH} git commit -q -m kit && {ORCH} git push -q")
    ok(
        container,
        "git clone -q /opt/kit.git /tmp/kit && cd /tmp/kit && echo 'New rule.' >>agents/qa.md"
        " && git commit -q -a -m 'Better QA' && git push -q",
    )

    out = wizard(
        container,
        ("Choice [1]:", "1"),
        ("Get them? [Y/n]", ""),
        ("Change number [go on]:", "6"),
        ("New value", "50%"),
        ("Change number [go on]:", ""),
        ("Update now? [y/N]", "y"),
        ("Show the full diff? [y/N]", "n"),
        ("Commit these files and push them to origin/main? [y/N]", "y"),
    )
    assert "Better QA" in out
    assert "Starting the new version of the installer." in out
    assert "Pushed to origin/main." in out
    assert "agentkit-validate failed" in out  # the profile is still the template, so it stays paused
    assert "project files changed" not in out
    assert "runner_memory=50%" in ok(container, "cat /etc/agentkit/install.conf").splitlines()
    pushed = ok(container, f"{ORCH} git -C /srv/origin.git show --name-only --format=%s main")
    assert pushed.split() == ["Update", "agent-kit", "to", pushed.split()[3], ".claude/agents/qa.md"]
    ok(container, f"test -e {project}/.agents/state/paused")
    wizard_adds_a_project(container)


def wizard_adds_a_project(container: str) -> None:
    """The install questions add a second project; the first keeps its files in /etc. Then both are upgraded."""
    first = (
        "sha256sum /etc/agentkit/projects/origin.conf /etc/agentkit/deploy.d/origin.yaml /etc/sudoers.d/agentkit"
    )
    before = ok(container, first)
    ok(container, "git clone -q --bare /tmp/seed /srv/second.git && chown -R orchestrator: /srv/second.git")
    out = wizard(
        container,
        ("Choice [1]:", "2"),
        ("User [orchestrator]:", ""),
        ("Choice [2]:", "1"),
        ("Git URL:", "/srv/second.git"),
        ("Choice [1]:", "1"),
        ("Directory [", ""),
        ("Set up deploy? [Y/n]", "n"),
        ("Set up rootless Docker? [y/N]", ""),
        ("Install Claude Code for agentkit-runner? [y/N]", ""),
        ("Packages, separated by spaces [none]:", ""),
        ("Change them? [y/N]", ""),
        ("Start? [y/N]", "y"),
    )
    assert "Already set up: origin" in out
    second = "/home/orchestrator/projects/second"
    assert {f"project={second}", "deploy=0"} <= set(
        ok(container, "cat /etc/agentkit/projects/second.conf").split()
    )
    assert "runner_memory=50%" in ok(container, "cat /etc/agentkit/install.conf").splitlines()
    assert ok(container, first) == before
    ok(container, f"cd {second} && {ORCH} git add -A && {ORCH} git commit -q -m kit && {ORCH} git push -q")

    ok(
        container,
        "cd /tmp/kit && echo 'Another rule.' >>agents/qa.md && git commit -q -a -m 'Even better QA' && git push -q",
    )
    push = "Commit these files and push them to origin/main? [y/N]"
    out = wizard(
        container,
        ("Choice [1]:", "1"),
        ("Get them? [Y/n]", ""),
        ("Change number [go on]:", ""),
        ("Update now? [y/N]", "y"),
        ("Show the full diff? [y/N]", "n"),
        (push, "n"),
        ("Show the full diff? [y/N]", "n"),
        (push, "y"),
    )
    assert out.count("Pushed to origin/main.") == 1
    assert "Update agent-kit" in ok(container, f"{ORCH} git -C /srv/second.git log -1 --format=%s main")
    assert ok(container, first) == before
