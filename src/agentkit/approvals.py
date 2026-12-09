"""Production approval check: a file on the default branch, committed only by non-agent identities."""

from __future__ import annotations

from collections.abc import Sequence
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


def check_approval(
    file_exists: bool, commits_touching_file: Sequence[CommitIdentity], agent_email: str
) -> ApprovalResult:
    """Approve only if the file exists and no commit that ever touched it carries the agent identity."""
    if not file_exists:
        return ApprovalResult(False, "approval file not present on the default branch")
    if not commits_touching_file:
        return ApprovalResult(False, "approval file has no commit history")
    agent = agent_email.strip().lower()
    for commit in commits_touching_file:
        if agent in (commit.author_email.strip().lower(), commit.committer_email.strip().lower()):
            return ApprovalResult(False, f"commit {commit.sha[:10]} touching the approval is agent-authored")
    return ApprovalResult(True, f"approved by {commits_touching_file[0].author_email}")
