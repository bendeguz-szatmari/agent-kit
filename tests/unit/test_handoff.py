"""Tests for agentkit.handoff.should_resume."""

from __future__ import annotations

from agentkit.approvals import CommitIdentity
from agentkit.handoff import should_resume

AGENT = "agent@example.com"
HUMAN = CommitIdentity("h1", "alice@example.com", "alice@example.com")
BOT = CommitIdentity("a1", AGENT, AGENT)


def test_resumes_on_non_agent_commit_with_changed_blob() -> None:
    assert should_resume("old", "new", [HUMAN], AGENT) is True


def test_does_not_resume_on_agent_authored_commit() -> None:
    assert should_resume("old", "new", [BOT], AGENT) is False


def test_does_not_resume_when_blob_unchanged() -> None:
    assert should_resume("same", "same", [HUMAN], AGENT) is False


def test_does_not_resume_when_file_is_gone() -> None:
    assert should_resume("old", "", [HUMAN], AGENT) is False
