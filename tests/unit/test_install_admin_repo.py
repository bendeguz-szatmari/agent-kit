"""install.sh --admin-repo: a local hub, the admin checkout with the kit files, the profile, the first commit."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

INSTALL_SH = Path(__file__).resolve().parents[2] / "install.sh"

pytestmark = pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("jq") is None or shutil.which("git") is None,
    reason="bash, jq and git are needed for the project part",
)


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    gitconfig = tmp_path / "gitconfig"
    gitconfig.write_text("[user]\n\tname = Alice\n\temail = alice@example.com\n", encoding="utf-8")
    return {**os.environ, "GIT_CONFIG_GLOBAL": str(gitconfig), "GIT_CONFIG_NOSYSTEM": "1"}


def install(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["bash", str(INSTALL_SH), *args], capture_output=True, text=True, check=False, env=env)


def git(env: dict[str, str], *args: str) -> str:
    return subprocess.run(["git", *args], capture_output=True, text=True, check=True, env=env).stdout.strip()


def test_admin_repo_is_created_with_a_local_hub(tmp_path: Path, env: dict[str, str]) -> None:
    admin = tmp_path / "myapp-admin"

    result = install(env, "--admin-repo", "--code-url", "git@gitlab.example.com:me/app.git", str(admin))

    assert result.returncode == 0, result.stderr
    hub = tmp_path / "myapp-admin.git"
    assert git(env, "-C", str(hub), "rev-parse", "--is-bare-repository") == "true"
    files = git(env, "-C", str(hub), "ls-tree", "-r", "--name-only", "main").splitlines()
    assert ".agents/profile.yaml" in files
    assert ".claude/agents/developer.md" in files
    assert "backlog/README.md" in files
    assert not any(f.startswith(".agents/state") for f in files)
    profile = yaml.safe_load((admin / ".agents" / "profile.yaml").read_text(encoding="utf-8"))
    assert profile["admin_repo"] == {
        "code_remote_url": "git@gitlab.example.com:me/app.git",
        "default_branch": "main",
    }
    template = yaml.safe_load((INSTALL_SH.parent / "templates" / "profile.yaml").read_text(encoding="utf-8"))
    assert (profile.get("build"), profile.get("deploy")) == (template.get("build"), template.get("deploy"))
    assert ".agents/code/" in (admin / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert git(env, "-C", str(hub), "log", "--format=%an %s", "main") == "Alice agent-kit admin repo"


def test_admin_repo_rerun_keeps_the_checkout_and_its_history(tmp_path: Path, env: dict[str, str]) -> None:
    admin = tmp_path / "admin"
    url = "https://gitlab.example.com/me/app.git"
    assert install(env, "--admin-repo", "--code-url", url, str(admin)).returncode == 0

    again = install(env, "--admin-repo", "--code-url", url, str(admin))

    assert again.returncode == 0, again.stderr
    assert "admin repo: has commits already" in again.stdout
    assert git(env, "-C", str(tmp_path / "admin.git"), "rev-list", "--count", "main") == "1"


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ((), "--admin-repo needs --code-url"),
        (("--code-url", "--upload-pack=x"), "invalid --code-url"),
    ],
)
def test_admin_repo_option_errors(
    tmp_path: Path, env: dict[str, str], args: tuple[str, ...], message: str
) -> None:
    result = install(env, "--admin-repo", *args, str(tmp_path / "admin"))

    assert result.returncode != 0
    assert message in result.stderr


def test_admin_repo_refuses_a_non_empty_folder(tmp_path: Path, env: dict[str, str]) -> None:
    admin = tmp_path / "admin"
    admin.mkdir()
    (admin / "notes.txt").write_text("mine\n", encoding="utf-8")

    result = install(env, "--admin-repo", "--code-url", "/srv/git/app.git", str(admin))

    assert result.returncode != 0
    assert "exists and is not empty" in result.stderr
