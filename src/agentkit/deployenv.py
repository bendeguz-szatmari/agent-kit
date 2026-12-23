"""Process isolation for `agentkit-deploy`: minimal environment, fixed cwd, and the deploy-owned git mirror.

Nothing the caller (the agent OS user) controls reaches a subprocess: the environment is built from
scratch, the cwd is a fresh temp directory, and git only ever runs against `mirror.git`, a bare mirror
that agentkit-deploy itself cloned (so its config, hooks and fsmonitor settings are trusted).
"""

from __future__ import annotations

import os
import pwd
import shutil
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from agentkit.deploystate import DeployConfig
from agentkit.gitops import Git
from agentkit.procs import DEFAULT_TIMEOUT_SECONDS, CommandError, Result, Runner
from agentkit.syslayout import load_layout

ASKPASS_BIN = "agentkit-askpass"
TOKEN_ENV = "AGENTKIT_DEPLOY_TOKEN"
GIT_TIMEOUT = 600


def base_env() -> dict[str, str]:
    return {"PATH": load_layout().safe_path, "HOME": pwd.getpwuid(os.geteuid()).pw_dir, "LANG": "C.UTF-8"}


def git_env(config: DeployConfig, mirror: Path | None = None, remote_url: str | None = None) -> dict[str, str]:
    """The git environment for one deploy-owned mirror (the code repo's by default)."""
    mirror = mirror or config.mirror
    env = {
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": global_config(mirror, config.remote_url if remote_url is None else remote_url),
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_DIR": str(mirror),
    }
    if config.token_file is None:
        return env
    token = config.token_file.read_text(encoding="utf-8").strip()
    askpass = shutil.which(ASKPASS_BIN, path=load_layout().safe_path) or ASKPASS_BIN
    return env | {"GIT_ASKPASS": askpass, "AGENTKIT_TOKEN_ENV": TOKEN_ENV, TOKEN_ENV: token}


def global_config(mirror: Path, remote_url: str) -> str:
    """/dev/null, or for a local-path remote owned by another OS user a deploy-owned file that trusts exactly
    that root-configured path. (Git's local transport drops command-line `-c` settings for upload-pack, so
    `-c safe.directory` is not enough; repository config is never trusted for this.)"""
    path = remote_url.removeprefix("file://")
    if not path.startswith("/"):
        return "/dev/null"
    name = "gitconfig" if mirror.name == "mirror.git" else f"{mirror.name.removesuffix('.git')}.gitconfig"
    target = mirror.parent / name
    target.parent.mkdir(parents=True, exist_ok=True)
    content = f"[safe]\n\tdirectory = {path}\n"
    if not target.is_file() or target.read_text(encoding="utf-8") != content:
        target.write_text(content, encoding="utf-8")
    return str(target)


@dataclass(frozen=True)
class IsolatedRunner:
    """Runner wrapper: every call gets `env` (from scratch, plus per-call extras) and `cwd` by default."""

    inner: Runner
    env: tuple[tuple[str, str], ...]
    cwd: Path

    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        stdin: str | None = None,
        log_file: Path | None = None,
        check: bool = False,
    ) -> Result:
        return self.inner.run(
            argv,
            cwd=cwd or self.cwd,
            env={**dict(self.env), **(env or {})},
            timeout=timeout,
            stdin=stdin,
            log_file=log_file,
            check=check,
        )


def isolated(inner: Runner, workdir: Path, extra: Mapping[str, str] | None = None) -> IsolatedRunner:
    return IsolatedRunner(inner, tuple({**base_env(), **(extra or {})}.items()), workdir)


def sync_mirror(
    runner: Runner, config: DeployConfig, mirror: Path | None = None, remote_url: str | None = None
) -> Git:
    """Clone (first use) or fetch a deploy-owned bare mirror (the code repo's by default); return a Git bound
    to it."""
    url = config.remote_url if remote_url is None else remote_url
    if not url:
        raise ValueError("no remote_url configured for agentkit-deploy")
    mirror = mirror or config.mirror
    if (mirror / "HEAD").is_file():
        _ensure_remote_url(runner, mirror, url)
        _git(
            runner,
            mirror.parent,
            "fetch",
            "--prune",
            "--prune-tags",
            "--tags",
            "origin",
        )
    else:
        mirror.parent.mkdir(parents=True, exist_ok=True)
        _git(
            runner,
            mirror.parent,
            "clone",
            "--mirror",
            "--quiet",
            "--",
            url,
            str(mirror),
        )
    return Git(runner, mirror)


def _ensure_remote_url(runner: Runner, mirror: Path, url: str) -> None:
    current = runner.run(["git", "config", "--get", "remote.origin.url"], cwd=mirror.parent, timeout=60)
    if current.stdout.strip() != url:
        _git(runner, mirror.parent, "config", "remote.origin.url", url)


def _git(runner: Runner, cwd: Path, *args: str) -> None:
    result = runner.run(["git", *args], cwd=cwd, timeout=GIT_TIMEOUT)
    if not result.ok:
        raise CommandError(result)
