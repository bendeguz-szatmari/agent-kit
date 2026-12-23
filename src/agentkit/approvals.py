"""Production approval check: a file on the default branch, committed only by non-agent identities, and
only by commits on the default branch's first-parent chain (direct commits, merge or squash commits; never
a commit that arrived from a merged or fast-forwarded agent branch)."""

from __future__ import annotations

from collections.abc import Sequence, Set
from dataclasses import dataclass

APPROVAL_DIR = "releases/approvals"


@dataclass(frozen=True)
class CommitIdentity:
    sha: str
    author_email: str
    committer_email: str


@dataclass(frozen=True)
class ApprovalResult:
    approved: bool
    reason: str


def approval_path(version: str, environment: str = "production") -> str:
    return f"{APPROVAL_DIR}/{version}-{environment}"


def check_human_history(
    what: str, commits_touching_file: Sequence[CommitIdentity], agent_email: str, first_parent_shas: Set[str]
) -> ApprovalResult:
    """Trusted only if the file has history, no commit that touched it carries the agent identity, and every
    such commit is on the default branch's first-parent chain."""
    if not commits_touching_file:
        return ApprovalResult(False, f"{what} has no commit history")
    agent = agent_email.strip().lower()
    for commit in commits_touching_file:
        if agent in (commit.author_email.strip().lower(), commit.committer_email.strip().lower()):
            return ApprovalResult(False, f"commit {commit.sha[:10]} touching the {what} is agent-authored")
        if commit.sha not in first_parent_shas:
            return ApprovalResult(
                False,
                f"commit {commit.sha[:10]} touching the {what} is not on the default branch's first-parent "
                "history (it came from a merged branch)",
            )
    return ApprovalResult(True, f"last changed by {commits_touching_file[0].author_email}")


def check_approval(
    file_exists: bool,
    commits_touching_file: Sequence[CommitIdentity],
    agent_email: str,
    first_parent_shas: Set[str],
) -> ApprovalResult:
    """Approve only if the file exists, no commit that ever touched it carries the agent identity, and every
    such commit is on the default branch's first-parent chain (`git rev-list --first-parent <ref>`)."""
    if not file_exists:
        return ApprovalResult(False, "approval file not present on the default branch")
    if not commits_touching_file:
        return ApprovalResult(False, "approval file has no commit history")
    agent = agent_email.strip().lower()
    for commit in commits_touching_file:
        if agent in (commit.author_email.strip().lower(), commit.committer_email.strip().lower()):
            return ApprovalResult(False, f"commit {commit.sha[:10]} touching the approval is agent-authored")
        if commit.sha not in first_parent_shas:
            return ApprovalResult(
                False,
                f"commit {commit.sha[:10]} touching the approval is not on the default branch's first-parent "
                "history (it came from a merged branch); commit approvals directly with `agentctl approve-production`",
            )
    return ApprovalResult(True, f"approved by {commits_touching_file[0].author_email}")
