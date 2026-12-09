"""Where `agentkit-deploy` keeps its own state, and how it finds its configuration.

Under sudo everything comes from the root-owned /etc/agentkit/deploy.yaml; the state directory (deploy
records, logs, the git mirror and the staged artifact copies) is owned by the deploy user, outside the
project the agent OS user controls. Layout of `state_dir`:

    *.json              deploy records (read by the orchestrator, written only by agentkit-deploy)
    logs/               masked ansible logs
    mirror.git          bare mirror of the remote, created by agentkit-deploy (its config is trusted)
    artifacts/<ver>/    verified copies of the artifacts that were deployed
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

SYSTEM_CONFIG = Path("/etc/agentkit/deploy.yaml")
CONFIG_ENV = "AGENTKIT_DEPLOY_CONFIG"
SYSTEM_STATE_ROOT = Path("/var/lib/agentkit")
DEV_RESULTS = Path(".agents") / "deploy-results"
SANITIZED_GIT_ENV = {
    "PATH": "/usr/local/bin:/usr/bin:/bin",
    "LANG": "C.UTF-8",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_TERMINAL_PROMPT": "0",
}


class DeployConfigError(Exception):
    pass


@dataclass(frozen=True)
class DeployConfig:
    project_root: Path
    remote_url: str
    state_dir: Path
    token_file: Path | None = None

    @property
    def mirror(self) -> Path:
        return self.state_dir / "mirror.git"

    @property
    def artifacts(self) -> Path:
        return self.state_dir / "artifacts"

    @property
    def logs(self) -> Path:
        return self.state_dir / "logs"


def under_sudo() -> bool:
    return "SUDO_USER" in os.environ


def config_path() -> Path:
    """Under sudo only the root-owned system file counts; otherwise $AGENTKIT_DEPLOY_CONFIG may override."""
    return SYSTEM_CONFIG if under_sudo() else Path(os.environ.get(CONFIG_ENV, str(SYSTEM_CONFIG)))


def read_config_file(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict) or not data.get("project_root"):
        raise DeployConfigError(f"{path}: project_root is required")
    return data


def system_state_dir(project_root: Path) -> Path:
    return SYSTEM_STATE_ROOT / project_root.name


def origin_url(project_root: Path) -> str:
    """remote.origin.url read from the project's .git/config file only (no includes, no system/global)."""
    result = subprocess.run(
        ["git", "config", "--file", str(project_root / ".git" / "config"), "--get", "remote.origin.url"],
        cwd="/",
        env=SANITIZED_GIT_ENV,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    return result.stdout.strip()


def config_from_data(data: dict[str, Any], sudo: bool) -> DeployConfig:
    root = Path(str(data["project_root"])).resolve()
    remote_url = str(data.get("remote_url") or "")
    if not remote_url and sudo:
        raise DeployConfigError("remote_url is required in the deploy config when running through sudo")
    token_file = data.get("token_file")
    return DeployConfig(
        project_root=root,
        remote_url=remote_url or origin_url(root),
        state_dir=Path(str(data.get("state_dir") or system_state_dir(root))),
        token_file=Path(str(token_file)) if token_file else None,
    )


def dev_config(project_root: Path) -> DeployConfig:
    """No config file and not under sudo (tests, development): everything derived from the project."""
    root = project_root.resolve()
    return DeployConfig(root, origin_url(root), root / DEV_RESULTS)


def results_dir(project_root: Path) -> Path:
    """Directory holding deploy records for this project, as the orchestrator and agentctl see it."""
    root = project_root.resolve()
    try:
        data = read_config_file(config_path())
    except (OSError, yaml.YAMLError, DeployConfigError):
        data = None
    if data and Path(str(data["project_root"])).resolve() == root:
        return Path(str(data.get("state_dir") or system_state_dir(root)))
    return root / DEV_RESULTS
