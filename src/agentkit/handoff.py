"""Human handoff: notifications + MR comments when a task stops, and resume detection."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass

from agentkit import db
from agentkit.approvals import CommitIdentity
from agentkit.backlog import Task
from agentkit.context import Ctx
from agentkit.gitlab import GitLabError, branch_web_url, file_web_url
from agentkit.notify import Message

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Handoff:
    event: str  # needs_human | blocked
    step: str
    reason: str
    action: str


def action_for(task_id: str, backlog_file: str, step: str, reason: str) -> str:
    if step == "blocked":
        return (
            f"Answer the questions in specs/{task_id}/open-questions.md (on branch feat/{task_id}) under "
            f"`## Clarifications` in backlog/{backlog_file} on the default branch. The task resumes "
            f"automatically, or run `agentctl resume {task_id}`."
        )
    return (
        f"Look at the logs (`agentctl status {task_id}`), then `agentctl resume {task_id}` to continue from "
        f"the same step, `agentctl retry {task_id}` to start over, or `agentctl drop {task_id}`."
    )


def hand_off(ctx: Ctx, row: db.TaskRow, task: Task | None, handoff: Handoff) -> db.TaskRow:
    """Move the task to needs_human/blocked, record the backlog blob, notify and comment on the MR."""
    backlog_file = task.file if task else ""
    file_sha = ctx.git.blob_sha(ctx.default_ref, f"backlog/{backlog_file}") if backlog_file else ""
    updated = db.update_task(
        ctx.conn,
        row,
        ctx.now(),
        step=handoff.event,
        blocked_reason=handoff.reason[:2000],
        blocked_at=ctx.now(),
        blocked_file_sha=file_sha,
        blocked_from_step=row.step if row.step not in ("needs_human", "blocked") else row.blocked_from_step,
    )
    section = ctx.profile.gitlab
    link = row.mr_url or (branch_web_url(section, row.branch) if row.branch else "")
    backlog_link = (
        file_web_url(section, ctx.profile.default_branch, f"backlog/{backlog_file}") if backlog_file else ""
    )
    title = f"{row.id} {task.title if task else row.title}: {handoff.event.replace('_', ' ')}"
    fields = (
        ("Stopped at", handoff.step),
        ("Reason", handoff.reason),
        ("QA round", str(row.qa_round)),
        ("Action needed", handoff.action),
        ("Links", "\n".join(x for x in (link, backlog_link) if x) or "-"),
    )
    ctx.notifier.notify(
        Message(handoff.event, row.id, title, handoff.reason, link or backlog_link, handoff.step, fields)
    )
    if row.mr_iid:
        body = (
            f"@{section.human_reviewer} agent-kit stopped this task at **{handoff.step}**.\n\n"
            f"**Reason:** {handoff.reason}\n\n**QA round:** {row.qa_round}\n\n**Action needed:** {handoff.action}"
        )
        try:
            ctx.gitlab.comment_mr(row.mr_iid, body)
        except GitLabError as exc:
            log.warning("could not comment on MR !%s: %s", row.mr_iid, exc)
    return updated


def should_resume(
    blocked_file_sha: str,
    current_file_sha: str,
    commits_since_block: Sequence[CommitIdentity],
    agent_email: str,
) -> bool:
    """Resume when the backlog file changed after blocking in a commit not authored by the agent identity."""
    if not current_file_sha or current_file_sha == blocked_file_sha:
        return False
    agent = agent_email.strip().lower()
    return any(c.author_email.strip().lower() != agent for c in commits_since_block)
