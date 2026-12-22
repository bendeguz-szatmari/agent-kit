"""Where agent-kit's own files live: the backlog, design material and the per-task spec files.

In-repo mode (`InRepoStore`) they are in the code repository itself: the backlog and design on its default
branch, a task's specs on the task branch. Every reader goes through `Ctx.admin` so that a separate admin
repository can take their place without touching the flows.
"""

from __future__ import annotations

import logging
import re
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from agentkit.backlog import Status, with_status
from agentkit.gitops import Git, Identity
from agentkit.procs import CommandError, Runner

log = logging.getLogger(__name__)

SPECS_DIR = "specs"
# specs/<folder>/<file>: a task ID, or a run's own folder (release-1.2.0, infra-bootstrap, ...).
SPEC_FILE_RE = re.compile(r"^specs/([A-Za-z0-9][A-Za-z0-9._-]{0,99})/([^/].*)$")
PUSH_ATTEMPTS = 3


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

    def write_specs(
        self, task_id: str, files: Mapping[str, bytes | None], message: str, identity: Identity
    ) -> str | None:
        """Admin repo mode: commit an agent's spec changes (None deletes) to the admin default branch."""
        ...

    def mark_done(self, task_id: str, task_file: str, identity: Identity) -> None:
        """Set backlog/<task_file> to status: done once the task's MR is merged (in-repo the developer's
        commit already did, so the merge itself does it)."""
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

    def write_specs(
        self, task_id: str, files: Mapping[str, bytes | None], message: str, identity: Identity
    ) -> str | None:
        raise AdminStoreError("in-repo, spec files are committed on the task branch by the agent")

    def mark_done(self, task_id: str, task_file: str, identity: Identity) -> None:
        return None  # the developer's last commit set status: done on the task branch


@dataclass(frozen=True)
class AdminRepoStore:
    """agent-kit's files in a separate admin repository (the orchestrator's checkout of it is the project
    root). Specs go straight to its default branch: the code repository never sees them."""

    admin_git: Git
    runner: Runner
    default_branch: str

    @property
    def git(self) -> Git:
        return self.admin_git

    @property
    def default_ref(self) -> str:
        return self.admin_git.remote_ref(self.default_branch)

    def spec_ref(self, branch: str | None) -> str | None:
        return self.default_ref

    def spec(self, task_id: str, name: str, branch: str | None) -> str | None:
        return self.admin_git.show_file(self.default_ref, spec_path(task_id, name))

    def spec_names(self, task_id: str, directory: str, branch: str | None) -> list[str]:
        return self.admin_git.list_dir(self.default_ref, spec_path(task_id, directory))

    def write_spec(
        self, task_id: str, branch: str, name: str, content: str, message: str, identity: Identity
    ) -> None:
        self.commit_files({spec_path(task_id, name): content}, message, identity)

    def write_specs(
        self, task_id: str, files: Mapping[str, bytes | None], message: str, identity: Identity
    ) -> str | None:
        """Commit an agent's spec changes (None deletes); returns the commit, or None when nothing changed."""
        return self.commit_files({spec_path(task_id, n): c for n, c in files.items()}, message, identity)

    def commit_human(self, files: Mapping[str, str], message: str, *, agent_email: str, dry_run: bool) -> str:
        return commit_on_default(
            self.admin_git, self.default_branch, files, message, agent_email=agent_email, dry_run=dry_run
        )

    def mark_done(self, task_id: str, task_file: str, identity: Identity) -> None:
        path = f"backlog/{task_file}"
        self.admin_git.fetch()
        text = self.admin_git.show_file(self.default_ref, path)
        if text is None:
            log.warning("cannot mark %s done: it is not on %s", path, self.default_ref)
            return
        self.commit_files({path: with_status(text, Status.DONE)}, f"chore(backlog): {task_id} done", identity)

    def commit_files(
        self, files: Mapping[str, str | bytes | None], message: str, identity: Identity
    ) -> str | None:
        """One commit on the default branch built without a checkout, pushed; on a rejected push (someone
        pushed first) it is rebuilt on the new tip. None when the files are already as given."""
        git = self.admin_git
        for attempt in range(1, PUSH_ATTEMPTS + 1):
            git.fetch()
            parent = git.rev_parse(self.default_ref)
            sha = git.commit_tree_with(parent, files, message, identity)
            if sha is None:
                return None
            try:
                git.push_ref(f"{sha}:refs/heads/{self.default_branch}")  # fast-forward only
            except CommandError as exc:
                if attempt == PUSH_ATTEMPTS:
                    raise AdminStoreError(f"could not push to the admin repo: {exc}") from exc
                log.info("admin repo push rejected (attempt %d); retrying on the new tip", attempt)
                continue
            git.fetch()
            return sha
        return None
