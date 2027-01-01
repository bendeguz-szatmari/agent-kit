"""Human handoff: notifications + MR comments when a task stops, and resume detection."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass

from agentkit import db
from agentkit.adminstore import spec_path
from agentkit.approvals import CommitIdentity
from agentkit.backlog import Task
from agentkit.context import Ctx
from agentkit.forge import ForgeError
from agentkit.notify import Message
from agentkit.stoppedbranch import Published, publish_branch

log = logging.getLogger(__name__)

QUESTIONS_FILE = "open-questions.md"
QUESTIONS_MAX = 60_000  # GitHub's comment limit is 65536


@dataclass(frozen=True)
class Handoff:
    event: str  # needs_human | blocked
    step: str
    reason: str
    action: str


def action_for(task_id: str, backlog_file: str, step: str, reason: str) -> str:
    if step == "blocked":
        return (
            f"Answer the questions in specs/{task_id}/{QUESTIONS_FILE} (see Links) under "
            f"`## Clarifications` in backlog/{backlog_file} on the default branch. The task resumes "
            f"automatically, or run `agentctl resume {task_id}`. If another task must be merged first, add it to "
            "`depends_on` in the same file: the task then waits for it."
        )
    return (
        f"Look at the logs (`agentctl status {task_id}`), then `agentctl resume {task_id}` to continue from "
        f"the same step, `agentctl retry {task_id}` to start over, or `agentctl drop {task_id}`."
    )


def _links(
    ctx: Ctx, row: db.TaskRow, backlog_file: str, mr_url: str, branch_url: str, *, has_questions: bool
) -> list[str]:
    """Where the human finds the task, best first. Only pages that exist: an unpushed branch has none, and
    files in the admin repo are named by path (the profile has no web address for it)."""
    info, questions = ctx.forge_info, spec_path(row.id, QUESTIONS_FILE)
    links = [mr_url]
    if has_questions and ctx.profile.admin_mode:
        links.append(f"`{questions}` in the admin repo")
    elif has_questions and branch_url:
        links.append(info.file_url(row.branch, questions))
    links.append(branch_url)
    if backlog_file and ctx.profile.admin_mode:
        links.append(f"`backlog/{backlog_file}` in the admin repo")
    elif backlog_file:
        links.append(info.file_url(ctx.profile.default_branch, f"backlog/{backlog_file}"))
    return [link for link in links if link]


def _questions_section(ctx: Ctx, row: db.TaskRow, questions: str | None) -> str:
    """The questions for the MR comment: the rework isn't pushed while the task is stopped. Left out when
    the MR already shows them (answered in an earlier round) or when they are in the admin repo."""
    if not questions or ctx.profile.admin_mode:
        return ""
    if ctx.git.show_file(ctx.git.remote_ref(row.branch), spec_path(row.id, QUESTIONS_FILE)) == questions:
        return ""
    text = questions if len(questions) <= QUESTIONS_MAX else questions[:QUESTIONS_MAX] + "\n…(truncated)"
    # Quoted, so that no line can act as a GitLab quick action.
    quoted = "\n".join(f"> {line}".rstrip() for line in text.splitlines())
    return f"\n\n**{QUESTIONS_FILE}** (not pushed yet):\n\n{quoted}"


def hand_off(ctx: Ctx, row: db.TaskRow, task: Task | None, handoff: Handoff) -> db.TaskRow:
    """Move the task to needs_human/blocked, record the backlog blob, push its branch when it has no MR yet,
    notify and comment on the MR."""
    backlog_file = task.file if task else ""
    file_sha = ctx.admin.git.blob_sha(ctx.admin.default_ref, f"backlog/{backlog_file}") if backlog_file else ""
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
    info = ctx.forge_info
    published = publish_branch(ctx, row) if row.mr_iid is None else Published()
    mr_iid, mr_url = row.mr_iid, row.mr_url
    if published.mr is not None:
        mr_iid, mr_url = published.mr.iid, published.mr.web_url
    questions = ctx.admin.spec(row.id, QUESTIONS_FILE, row.branch) if handoff.event == "blocked" else None
    links = _links(ctx, row, backlog_file, mr_url, published.branch_url, has_questions=questions is not None)
    title = f"{row.id} {task.title if task else row.title}: {handoff.event.replace('_', ' ')}"
    fields: tuple[tuple[str, str], ...] = (
        ("Stopped at", handoff.step),
        ("Reason", handoff.reason),
        ("QA round", str(row.qa_round)),
        ("Action needed", handoff.action),
        ("Links", "\n".join(links) or "-"),
    )
    if published.problem:
        note = (
            f"The agents' latest work is only in the orchestrator's clone: {published.problem}. Read it there "
            f"with `git log -p {row.branch}`."
        )
        fields += (("Not pushed", note),)
    url = next((link for link in links if link.startswith("http")), "")
    # Never dropped as a repeat: a task stops again only after a human resumed it, maybe with a new question.
    message = Message(handoff.event, row.id, title, handoff.reason, url, handoff.step, fields)
    ctx.notifier.notify(message, dedup=False)
    if mr_iid:
        body = (
            f"@{info.human_reviewer} agent-kit stopped this task at **{handoff.step}**.\n\n"
            f"**Reason:** {handoff.reason}\n\n**QA round:** {row.qa_round}\n\n**Action needed:** {handoff.action}"
            + _questions_section(ctx, row, questions)
        )
        try:
            ctx.forge.comment_mr(mr_iid, body)
        except ForgeError as exc:
            log.warning("could not comment on %s: %s", info.mr_ref(mr_iid), exc)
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
