"""System layout: where a `install.sh --system` install keeps its venv, entry points, config and state.

One source of truth for every system location (`SystemLayout`). Defaults are today's locations
(/opt/agentkit, /usr/local/bin, /etc/agentkit, /var/lib/agentkit, /var/lib/agentkit-runner).

How the layout is found (`load_layout`), first match wins:

1. **Generated module.** `install.sh --system` writes `agentkit/_layout.py` into the installed package
   (inside the venv, then `chown -R root:root` + `go-w`). Every process running from that install (the
   orchestrator, `agentkit-runner-exec` and `agentkit-deploy` through sudo, the guard hook) reads its layout
   from root-owned code. Nothing else is consulted: no environment variable, no cwd, no file. The module is
   resolved inside the `agentkit` package directory only, so in a root-owned install only root can create it.
2. **Trusted context without a generated module** (running under sudo — `SUDO_USER` set —, as root, or
   from a root-owned package): only the compile-time anchor `/etc/agentkit/layout.yaml`, and only when it
   is a regular root-owned file that is not group/world-writable. `AGENTKIT_LAYOUT_FILE` is ignored.
3. **Development and tests** (none of the above): `$AGENTKIT_LAYOUT_FILE` if set, else the anchor if it
   exists, else the defaults. There is no privilege boundary here: the code, the environment and the
   caller all belong to the same user.

Every value must be an absolute path without '..', whitespace or glob/shell characters.
"""

from __future__ import annotations

import importlib
import os
import re
import stat
import sys
from collections.abc import Mapping
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from types import ModuleType
from typing import Any

import yaml

LAYOUT_FILE_ENV = "AGENTKIT_LAYOUT_FILE"
ANCHOR_FILE = Path("/etc/agentkit/layout.yaml")
GENERATED_MODULE = "agentkit._layout"
SYSTEM_PATH_TAIL = ("/usr/bin", "/bin")
SAFE_PATH_VALUE_RE = re.compile(r"^/[A-Za-z0-9._/+@:-]*$")
TRUSTED_UID = 0


class LayoutError(Exception):
    pass


def _validated(name: str, value: object) -> Path:
    text = str(value)
    path = Path(text)
    if not SAFE_PATH_VALUE_RE.match(text) or ".." in path.parts:
        raise LayoutError(f"layout {name} must be an absolute path without '..', spaces or glob chars: {text!r}")
    return path


@dataclass(frozen=True)
class SystemLayout:
    prefix: Path = Path("/opt/agentkit")
    bin_dir: Path = Path("/usr/local/bin")
    etc_dir: Path = Path("/etc/agentkit")
    state_dir: Path = Path("/var/lib/agentkit")
    runner_root: Path = Path("/var/lib/agentkit-runner")

    def __post_init__(self) -> None:
        for item in fields(self):
            object.__setattr__(self, item.name, _validated(item.name, getattr(self, item.name)))

    @classmethod
    def from_mapping(cls, data: dict[str, Any], source: str) -> SystemLayout:
        known = {item.name for item in fields(cls)}
        unknown = sorted(set(data) - known)
        if unknown:
            raise LayoutError(f"{source}: unknown layout keys: {', '.join(unknown)}")
        return cls(**{key: Path(str(value)) for key, value in data.items() if value is not None})

    @property
    def layout_file(self) -> Path:
        return self.etc_dir / "layout.yaml"

    def deploy_config(self, project: str) -> Path:
        """The deploy config of one project (named after its root directory)."""
        return self.etc_dir / "deploy.d" / f"{project}.yaml"

    @property
    def runner_config(self) -> Path:
        return self.etc_dir / "runner.yaml"

    @property
    def agent_env(self) -> Path:
        return self.etc_dir / "agent.env"

    @property
    def exchange_root(self) -> Path:
        return self.state_dir / "exchange"

    @property
    def deploy_bin(self) -> str:
        return str(self.bin_dir / "agentkit-deploy")

    @property
    def runner_exec_bin(self) -> str:
        return str(self.bin_dir / "agentkit-runner-exec")

    @property
    def safe_path(self) -> str:
        """PATH for sudo'ed/isolated children: the kit's bin dir, then the system's."""
        entries = [str(self.bin_dir), *(p for p in SYSTEM_PATH_TAIL if p != str(self.bin_dir))]
        return ":".join(entries)

    def as_dict(self) -> dict[str, str]:
        return {key: str(value) for key, value in asdict(self).items()}


def _generated_module() -> ModuleType | None:
    try:
        return importlib.import_module(GENERATED_MODULE)
    except ModuleNotFoundError as exc:
        if exc.name != GENERATED_MODULE:
            raise
        return None


def _from_generated(module: ModuleType) -> SystemLayout:
    data = getattr(module, "LAYOUT", None)
    if not isinstance(data, dict):
        raise LayoutError(f"{GENERATED_MODULE} has no LAYOUT dict")
    return SystemLayout.from_mapping(data, GENERATED_MODULE)


def _package_root_owned() -> bool:
    return Path(__file__).parent.stat().st_uid == TRUSTED_UID


def trusted_context(environ: Mapping[str, str]) -> bool:
    """Under sudo, as root, or running from a root-owned install: environment overrides are ignored."""
    return "SUDO_USER" in environ or os.geteuid() == TRUSTED_UID or _package_root_owned()


def read_layout_file(path: Path, require_root_owned: bool) -> SystemLayout | None:
    """The layout from a YAML file; None if it does not exist."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise LayoutError(f"{path} must be a regular file (not a symlink)")
    if require_root_owned and (info.st_uid != TRUSTED_UID or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)):
        raise LayoutError(f"{path} must be owned by root and not group/world-writable")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise LayoutError(f"{path}: {exc}") from exc
    if not isinstance(data, dict):
        raise LayoutError(f"{path}: expected a mapping")
    return SystemLayout.from_mapping(data, str(path))


def load_layout(environ: Mapping[str, str] | None = None) -> SystemLayout:
    """The effective layout (see the module docstring for the order and the trust rules)."""
    module = _generated_module()
    if module is not None:
        return _from_generated(module)
    env = os.environ if environ is None else environ
    if trusted_context(env):
        return read_layout_file(ANCHOR_FILE, require_root_owned=True) or SystemLayout()
    override = env.get(LAYOUT_FILE_ENV)
    if override:
        layout = read_layout_file(Path(override), require_root_owned=False)
        if layout is None:
            raise LayoutError(f"{LAYOUT_FILE_ENV}={override} does not exist")
        return layout
    return read_layout_file(ANCHOR_FILE, require_root_owned=False) or SystemLayout()


def main(argv: list[str] | None = None) -> int:
    """`python -m agentkit.syslayout`: print the effective layout as YAML."""
    del argv
    try:
        layout = load_layout()
    except LayoutError as exc:
        print(f"agentkit layout: {exc}", file=sys.stderr)
        return 1
    sys.stdout.write(yaml.safe_dump(layout.as_dict(), sort_keys=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
