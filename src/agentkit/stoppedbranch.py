"""The branch of a task that stops before it has an MR: pushed, so the human can read the questions and notes.

`refs/agentkit/pushed/<branch>` records the head this module pushed. It tells commits a human added to the
branch since (kept: they are adopted or merged with the agents' work) from a leftover branch of an earlier
attempt (overwritten, see `taskflow._push_lease`).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from agentkit import db
from agentkit.branchpaths import protected_changes
from agentkit.context import Ctx
from agentkit.forge import ForgeError, MergeRequest
from agentkit.procs import CommandError

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Published:
    branch_url: str = ""  # set only when the branch is on the git server
    problem: str = ""  # why the agents' latest work is not there
    mr: MergeRequest | None = None  # an open MR of an earlier attempt that uses the branch


def _pushed_ref(branch: str) -> str:
    return f"refs/agentkit/pushed/{branch}"


def was_pushed(ctx: Ctx, branch: str) -> bool:
    return ctx.git.ref_exists(_pushed_ref(branch))


def forget_pushed(ctx: Ctx, branch: str) -> None:
    ctx.git.delete_ref(_pushed_ref(branch))


def publish_branch(ctx: Ctx, row: db.TaskRow) -> Published:
    """Push the branch of a stopped task without an MR. Never raises: the human is notified either way."""
    git, local = ctx.git, f"refs/heads/{row.branch}"
    if not row.branch or not git.ref_exists(local) or git.is_ancestor(local, ctx.default_ref):
        return Published()  # nothing was committed on it
    try:
        hits = protected_changes(git.changed_paths(ctx.default_ref, local))
        if hits:
            return Published(problem=f"it changes files only you may change ({', '.join(hits[:10])})")
        mr = ctx.forge.find_open_mr(row.branch)
        if mr is not None:
            return Published(mr=mr)  # unchecked work never lands in an open MR
        git.fetch()
        remote = git.remote_ref(row.branch)
        lease = git.rev_parse(remote) if git.ref_exists(remote) else None
        url = ctx.forge_info.branch_url(row.branch)
        if lease and was_pushed(ctx, row.branch) and not git.is_ancestor(remote, local):
            return Published(url, "the branch has new commits that the agents' latest work is not based on")
        git.push_branch(row.branch, force_with_lease_sha=lease)
        git.update_ref(_pushed_ref(row.branch), git.rev_parse(local))
    except (CommandError, ForgeError) as exc:
        log.warning("could not push %s of the stopped task: %s", row.branch, exc)
        return Published(problem="pushing it failed (see the orchestrator log)")
    return Published(url)


def adopt_human_commits(ctx: Ctx, row: db.TaskRow) -> bool:
    """Continue from what a human did to the pushed branch while the task was stopped.

    Only when the agents have no newer work; otherwise `open_review` combines the two.
    """
    git, remote = ctx.git, ctx.git.remote_ref(row.branch)
    if row.mr_iid is not None or not was_pushed(ctx, row.branch) or not git.ref_exists(remote):
        return False
    remote_sha, pushed_sha = git.rev_parse(remote), git.rev_parse(_pushed_ref(row.branch))
    local = f"refs/heads/{row.branch}"
    if remote_sha == pushed_sha:
        return False
    if git.rev_parse(local) != pushed_sha and not git.is_ancestor(local, remote):
        return False
    git.set_branch(row.branch, remote_sha)
    git.update_ref(_pushed_ref(row.branch), remote_sha)
    log.info("%s continues from the commits pushed to %s", row.id, row.branch)
    return True
