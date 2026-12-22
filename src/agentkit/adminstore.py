"""Where agent-kit's own files live: the backlog, design material and the per-task spec files.

In-repo mode (`InRepoStore`) they are in the code repository itself: the backlog and design on its default
branch, a task's specs on the task branch. Every reader goes through `Ctx.admin` so that a separate admin
repository can take their place without touching the flows.
"""

from __future__ import annotations

import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from agentkit.gitops import Git, Identity
from agentkit.procs import Runner

SPECS_DIR = "specs"


class AdminStoreError(RuntimeError):
    pass


class AdminStore(Protocol):
    @property
    def git(self) -> Git:
        """The repository holding the backlog, design material and profile."""
        ...

    @property
    def default_ref(self) -> str:
        """The remote-tracking ref of its default branch (the human-owned truth)."""
        ...

    def spec_ref(self, branch: str | None) -> str | None:
        """The ref a task's spec files are read from (None: the task has none yet)."""
        ...

    def spec(self, task_id: str, name: str, branch: str | None) -> str | None:
        """specs/<task_id>/<name>, or None when it does not exist."""
        ...

    def spec_names(self, task_id: str, directory: str, branch: str | None) -> list[str]:
        """File names in specs/<task_id>/<directory>."""
        ...

    def write_spec(
        self, task_id: str, branch: str, name: str, content: str, message: str, identity: Identity
    ) -> None:
        """Commit specs/<task_id>/<name> as the agent."""
        ...

    def commit_human(self, files: Mapping[str, str], message: str, *, agent_email: str, dry_run: bool) -> str:
        """One commit on the default branch as the human (own identity and credentials), pushed."""
        ...


def spec_path(task_id: str, name: str) -> str:
    return f"{SPECS_DIR}/{task_id}/{name}"


def commit_on_default(
    git: Git, default_branch: str, files: Mapping[str, str], message: str, *, agent_email: str, dry_run: bool
) -> str:
    """Commit `files` onto origin/<default_branch> in a temporary worktree, with the caller's own git
    identity (refused when it is the agent's), and push it unless dry_run."""
    git.fetch()
    with tempfile.TemporaryDirectory(prefix="agentkit-commit-") as tmp:
        wt = Path(tmp) / "wt"
        git.worktree_add_detached(wt, git.remote_ref(default_branch))
        try:
            for rel_path, content in files.items():
                target = wt / rel_path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
            ident = git.out("config", "user.email", cwd=wt)
            if ident.lower() == agent_email.lower():
                raise AdminStoreError(
                    "your git user.email equals the agent identity; refusing to commit as the agent"
                )
            git._run("add", "--", *files, cwd=wt)
            git._run("commit", "-m", message, cwd=wt)
            sha = git.head(wt)
            if not dry_run:
                git._run("push", git.remote, f"HEAD:refs/heads/{default_branch}", cwd=wt)
        finally:
            git.worktree_remove(wt)
    return sha


@dataclass(frozen=True)
class InRepoStore:
    """agent-kit's files inside the code repository (the classic layout)."""

    code_git: Git
    runner: Runner
    default_branch: str

    @property
    def git(self) -> Git:
        return self.code_git

    @property
    def default_ref(self) -> str:
        return self.code_git.remote_ref(self.default_branch)

    def spec_ref(self, branch: str | None) -> str | None:
        if not branch:
            return None
        ref = f"refs/heads/{branch}"
        return ref if self.code_git.ref_exists(ref) else None

    def spec(self, task_id: str, name: str, branch: str | None) -> str | None:
        ref = self.spec_ref(branch)
        return self.code_git.show_file(ref, spec_path(task_id, name)) if ref else None

    def spec_names(self, task_id: str, directory: str, branch: str | None) -> list[str]:
        ref = self.spec_ref(branch)
        return self.code_git.list_dir(ref, spec_path(task_id, directory)) if ref else []

    def write_spec(
        self, task_id: str, branch: str, name: str, content: str, message: str, identity: Identity
    ) -> None:
        self.code_git.commit_file(branch, spec_path(task_id, name), content, message, identity)

    def commit_human(self, files: Mapping[str, str], message: str, *, agent_email: str, dry_run: bool) -> str:
        # The human's own identity and credentials: no agent askpass.
        human = Git(self.runner, self.code_git.repo, remote=self.code_git.remote)
        return commit_on_default(
            human, self.default_branch, files, message, agent_email=agent_email, dry_run=dry_run
        )
