"""Tests for agentkit.approvals."""

from __future__ import annotations

from agentkit.approvals import CommitIdentity, approval_path, check_approval

AGENT = "agent@example.com"
HUMAN = "alice@example.com"


def test_approval_path_layout() -> None:
    assert approval_path("1.2.3") == "releases/approvals/1.2.3-production"


def test_accepted_after_human_commit() -> None:
    result = check_approval(True, [CommitIdentity("a" * 40, HUMAN, HUMAN)], AGENT)

    assert result.approved is True
    assert HUMAN in result.reason


def test_rejected_for_agent_authored_commit() -> None:
    result = check_approval(True, [CommitIdentity("b" * 40, AGENT, AGENT)], AGENT)

    assert result.approved is False


def test_rejected_if_any_commit_has_agent_author() -> None:
    commits = [CommitIdentity("c1", HUMAN, HUMAN), CommitIdentity("c2", " Agent@Example.com ", HUMAN)]

    assert check_approval(True, commits, AGENT).approved is False


def test_rejected_if_any_commit_has_agent_committer() -> None:
    commits = [CommitIdentity("c1", HUMAN, HUMAN), CommitIdentity("c2", HUMAN, AGENT)]

    assert check_approval(True, commits, AGENT).approved is False


def test_rejected_if_file_missing() -> None:
    result = check_approval(False, [CommitIdentity("a", HUMAN, HUMAN)], AGENT)

    assert result.approved is False
    assert "not present" in result.reason


def test_rejected_without_commit_history() -> None:
    assert check_approval(True, [], AGENT).approved is False
