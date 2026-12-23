"""Where `agentkit-deploy` keeps its own state, and how it finds its configuration.

Under sudo everything comes from the root-owned `<etc_dir>/deploy.d/<project>.yaml` (see agentkit.syslayout),
one file per project, named after the project root's directory. The state directory (deploy records, logs, the
git mirror and the staged artifact copies) is owned by the deploy user, outside the project the agent OS user
controls. Layout of `state_dir`:

    *.json              deploy records (read by the orchestrator, written only by agentkit-deploy)
    logs/               masked ansible logs
    mirror.git          bare mirror of the remote, created by agentkit-deploy (its config is trusted)
    artifacts/<ver>/    verified copies of the artifacts that were deployed
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from agentkit.syslayout import LayoutError, load_layout

CONFIG_ENV = "AGENTKIT_DEPLOY_CONFIG"
DEV_RESULTS = Path(".agents") / "deploy-results"
# A project's name: its root directory's name. Same rule as runnerproto.NAME_RE and install.sh.
PROJECT_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")


def sanitized_git_env() -> dict[str, str]:
    return {
        "PATH": load_layout().safe_path,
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
    # Admin repo mode: the admin repo's remote; the profile and approvals come from its mirror.
    admin_remote_url: str = ""

    @property
    def mirror(self) -> Path:
        return self.state_dir / "mirror.git"

    @property
    def admin_mirror(self) -> Path:
        return self.state_dir / "admin-mirror.git"

    @property
    def artifacts(self) -> Path:
        return self.state_dir / "artifacts"

    @property
    def logs(self) -> Path:
        return self.state_dir / "logs"


def under_sudo() -> bool:
    return "SUDO_USER" in os.environ


def config_path(project: str) -> Path:
    """Under sudo only the project's root-owned system file counts; otherwise $AGENTKIT_DEPLOY_CONFIG may
    override. The name comes from the caller, so it must not reach any other file."""
    if not PROJECT_NAME_RE.fullmatch(project):
        raise DeployConfigError(f"invalid project name: {project!r}")
    system = load_layout().deploy_config(project)
    return system if under_sudo() else Path(os.environ.get(CONFIG_ENV, str(system)))


def read_config_file(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict) or not data.get("project_root"):
        raise DeployConfigError(f"{path}: project_root is required")
    return data


def system_state_dir(project_root: Path) -> Path:
    return load_layout().state_dir / project_root.name


def origin_url(project_root: Path) -> str:
    """remote.origin.url read from the project's .git/config file only (no includes, no system/global)."""
    result = subprocess.run(
        ["git", "config", "--file", str(project_root / ".git" / "config"), "--get", "remote.origin.url"],
        cwd="/",
        env=sanitized_git_env(),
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
        admin_remote_url=str(data.get("admin_remote_url") or ""),
    )


def dev_config(project_root: Path) -> DeployConfig:
    """No config file and not under sudo (tests, development): everything derived from the project."""
    root = project_root.resolve()
    code = root / ".agents" / "code"
    if (code / ".git").is_dir():  # admin repo mode: the root is the admin checkout
        return DeployConfig(root, origin_url(code), root / DEV_RESULTS, admin_remote_url=origin_url(root))
    return DeployConfig(root, origin_url(root), root / DEV_RESULTS)


def results_dir(project_root: Path) -> Path:
    """Directory holding deploy records for this project, as the orchestrator and agentctl see it."""
    root = project_root.resolve()
    try:
        data = read_config_file(config_path(root.name))
    except (OSError, yaml.YAMLError, DeployConfigError, LayoutError):
        data = None
    if data and Path(str(data["project_root"])).resolve() == root:
        return Path(str(data.get("state_dir") or system_state_dir(root)))
    return root / DEV_RESULTS
