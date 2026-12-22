"""Runtime context shared by the orchestrator, flows and agentctl (all side effects injectable)."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path

from agentkit.adminstore import AdminStore
from agentkit.backlog import BacklogError, Task, design_problems, infra_task_problems, parse_backlog
from agentkit.clock import Clock, iso
from agentkit.forge import ForgeApi, ForgeInfo, forge_info
from agentkit.gate import Gate
from agentkit.gitops import Git, Identity
from agentkit.notify import Notifier
from agentkit.paths import ProjectPaths
from agentkit.procs import Runner
from agentkit.profile import Profile
from agentkit.runner import RunnerTransport
from agentkit.runnerclient import RunnerClient


@dataclass(frozen=True)
class Ctx:
    profile: Profile
    paths: ProjectPaths
    conn: sqlite3.Connection
    git: Git
    forge: ForgeApi
    runner: Runner
    clock: Clock
    notifier: Notifier
    transport: RunnerTransport
    admin: AdminStore
    dry_run: bool = False
    infra_check_bin: str = "agentkit-infra-check"

    @property
    def identity(self) -> Identity:
        return Identity(self.profile.git.agent_name, self.profile.git.agent_email)

    @property
    def forge_info(self) -> ForgeInfo:
        return forge_info(self.profile)

    @property
    def default_ref(self) -> str:
        return self.git.remote_ref(self.profile.default_branch)

    @property
    def client(self) -> RunnerClient:
        """Everything that runs repo code or an agent goes through here (as the runner user)."""
        return RunnerClient(self.transport, self.git, self.paths.root.name, self.clock)

    def now(self) -> str:
        return iso(self.clock.now())

    def gate(self) -> Gate:
        return Gate(
            profile=self.profile,
            git=self.git,
            client=self.client,
            conn=self.conn,
            clock=self.clock,
            log_dir=self.paths.logs,
            forge=None if self.dry_run else self.forge,
            infra_check_bin=self.infra_check_bin,
        )

    def backlog(self, ref: str | None = None) -> dict[str, Task]:
        """Backlog as it is on the admin default branch (the human-owned source of truth), with every task's
        design paths present on the same ref."""
        git = self.admin.git
        ref = ref or self.admin.default_ref
        tasks = parse_backlog(git.read_dir(ref, "backlog"))
        problems = design_problems(tasks, lambda path: bool(git.blob_sha(ref, path)))
        if not self.profile.deploy_enabled:
            problems += infra_task_problems(tasks)
        if problems:
            raise BacklogError(problems)
        return tasks

    def worktree(self, name: str) -> Path:
        return self.paths.worktree(name)
