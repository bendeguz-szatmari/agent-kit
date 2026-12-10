"""Runner configuration: `<etc_dir>/runner.yaml` (root-owned, see agentkit.syslayout) and the from-scratch child environment.

The file's presence switches the orchestrator to the sudo transport (agents and repo code run as the
runner user). Without it everything runs as the current user (LocalRunnerTransport, no isolation).
"""

from __future__ import annotations

import os
import pwd
import re
import stat
from collections.abc import Mapping
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, PositiveInt, ValidationError, field_validator

from agentkit.agents import CLAUDE_AUTH_ENV
from agentkit.runnerproto import DEFAULT_MAX_BUNDLE_BYTES, ENV_NAME_RE, Layout
from agentkit.syslayout import LayoutError, load_layout

DEFAULT_RUNNER_USER = "agentkit-runner"
USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
# The only variables a runner child inherits from the caller. Everything else (GITLAB_TOKEN, webhooks,
# AGENTKIT_*, ...) is dropped, also in local mode where the caller is the orchestrator itself.
PASSTHROUGH_ENV = (
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TZ",
    "TERM",
    "TMPDIR",
    "GIT_CONFIG_GLOBAL",
    "GIT_CONFIG_NOSYSTEM",
    *sorted(CLAUDE_AUTH_ENV),
)
ENV_FILE_MAX_BYTES = 64_000


class RunnerConfigError(Exception):
    pass


class RunnerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    runner_user: str = DEFAULT_RUNNER_USER
    runner_root: Path = Field(default_factory=lambda: load_layout().runner_root)
    exchange_root: Path = Field(default_factory=lambda: load_layout().exchange_root)
    env_file: Path | None = None
    max_bundle_bytes: PositiveInt = DEFAULT_MAX_BUNDLE_BYTES

    @field_validator("runner_user")
    @classmethod
    def _user(cls, value: str) -> str:
        if not USER_RE.match(value) or value == "root":
            raise ValueError(f"invalid runner_user: {value!r}")
        return value

    @field_validator("runner_root", "exchange_root", "env_file")
    @classmethod
    def _absolute(cls, value: Path | None) -> Path | None:
        if value is not None and (not value.is_absolute() or ".." in value.parts):
            raise ValueError(f"must be an absolute path without '..': {value}")
        return value

    def layout(self, project: str) -> Layout:
        return Layout(self.runner_root / project, self.exchange_root / project, self.max_bundle_bytes)


def load_runner_config(path: Path | None = None, trusted_uid: int = 0) -> RunnerConfig | None:
    """None when the file does not exist; an error when it exists but is not trustworthy or invalid.
    `path` defaults to the layout's `<etc_dir>/runner.yaml`."""
    try:
        path = path or load_layout().runner_config
    except LayoutError as exc:
        raise RunnerConfigError(str(exc)) from exc
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise RunnerConfigError(f"{path} must be a regular file (not a symlink)")
    if info.st_uid != trusted_uid or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise RunnerConfigError(f"{path} must be owned by uid {trusted_uid} and not group/world-writable")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        return RunnerConfig.model_validate(data)
    except (OSError, yaml.YAMLError, ValidationError) as exc:
        raise RunnerConfigError(f"{path}: {exc}") from exc


def local_layout(project_root: Path) -> Layout:
    """Dev/test layout (no isolation): both areas live in the project's gitignored `.agents/`."""
    agents = project_root / ".agents"
    return Layout(agents / "runner", agents / "exchange")


def read_env_file(path: Path, uid: int) -> dict[str, str]:
    """KEY=VALUE lines from a file owned by `uid` and readable only by it (e.g. ANTHROPIC_API_KEY)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as exc:
        raise RunnerConfigError(f"env_file {path}: {exc.strerror}") from exc
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != uid or info.st_mode & 0o077:
            raise RunnerConfigError(f"env_file {path} must be a regular file owned by uid {uid}, mode 0600")
        text = handle.read(ENV_FILE_MAX_BYTES + 1).decode("utf-8")
    if len(text) > ENV_FILE_MAX_BYTES:
        raise RunnerConfigError(f"env_file {path} is too large")
    values: dict[str, str] = {}
    for number, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        key, sep, value = stripped.partition("=")
        if not sep or not ENV_NAME_RE.match(key.strip()):
            raise RunnerConfigError(f"env_file {path}:{number}: expected KEY=VALUE")
        values[key.strip()] = value.strip().strip("'\"")
    return values


def child_env(source: Mapping[str, str], extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """From-scratch environment for everything R runs: identity from the passwd entry, an allowlist
    from `source`, then `extra` (the env_file)."""
    entry = pwd.getpwuid(os.getuid())
    home = entry.pw_dir
    path = source.get("PATH") or load_layout().safe_path
    env = {k: source[k] for k in PASSTHROUGH_ENV if k in source}
    env.update(
        {
            "HOME": home,
            "USER": entry.pw_name,
            "LOGNAME": entry.pw_name,
            "SHELL": "/bin/bash",
            "PATH": f"{home}/.local/bin:{path}",
        }
    )
    env.update(extra or {})
    return env
