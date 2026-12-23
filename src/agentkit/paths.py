"""Well-known locations inside an installed project."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from agentkit.deploystate import results_dir

PROJECT_ENV = "AGENTKIT_PROJECT"


@dataclass(frozen=True)
class ProjectPaths:
    root: Path

    @property
    def agents_dir(self) -> Path:
        return self.root / ".agents"

    @property
    def profile(self) -> Path:
        return self.agents_dir / "profile.yaml"

    @property
    def domain(self) -> Path:
        return self.agents_dir / "domain.md"

    @property
    def state(self) -> Path:
        return self.agents_dir / "state"

    @property
    def db(self) -> Path:
        return self.state / "pipeline.db"

    @property
    def usage(self) -> Path:
        return self.state / "usage.json"

    @property
    def pause_until(self) -> Path:
        return self.state / "pause_until"

    @property
    def paused(self) -> Path:
        return self.state / "paused"

    @property
    def lock(self) -> Path:
        """Internal orchestrator lock. Deliberately NOT `.agents/state/lock`, which cron's `flock -n`
        holds on a different open file description (flock locks would then conflict)."""
        return self.state / "orchestrator.lock"

    @property
    def release_lock(self) -> Path:
        return self.state / "release.lock"

    @property
    def logs(self) -> Path:
        return self.agents_dir / "logs"

    @property
    def work(self) -> Path:
        return self.agents_dir / "work"

    @property
    def reports(self) -> Path:
        return self.agents_dir / "reports"

    @property
    def artifacts(self) -> Path:
        return self.agents_dir / "artifacts"

    @property
    def deploy_results(self) -> Path:
        """Deploy records written by agentkit-deploy (its state dir from `<etc_dir>/deploy.d/<project>.yaml`
        when that file pins this project, else `.agents/deploy-results`). Read-only for the orchestrator."""
        return results_dir(self.root)

    @property
    def backlog(self) -> Path:
        return self.root / "backlog"

    @property
    def specs(self) -> Path:
        return self.root / "specs"

    @property
    def code_clone(self) -> Path:
        """Admin repo mode: the orchestrator's clone of the code repository (gitignored)."""
        return self.agents_dir / "code"

    def worktree(self, name: str) -> Path:
        return self.work / name

    def ensure_runtime_dirs(self) -> None:
        for directory in (self.state, self.logs, self.work, self.reports, self.artifacts):
            directory.mkdir(parents=True, exist_ok=True)


def find_project_root(start: Path | None = None) -> Path:
    """Locate the project root: $AGENTKIT_PROJECT, else the nearest parent containing `.agents/`."""
    env_root = os.environ.get(PROJECT_ENV)
    if env_root:
        return Path(env_root).resolve()
    current = (start or Path.cwd()).resolve()
    for candidate in (current, *current.parents):
        if (candidate / ".agents" / "profile.yaml").is_file():
            return candidate
    return current
