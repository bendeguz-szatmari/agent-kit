"""Review feedback on open agent MRs: collect the reviewer's comments, send the task back to work, reply.

Only `human_reviewer`'s comments count: their text goes into an agent's input. The feedback becomes a spec
file, the task returns to its working step, and the normal developer/QA/gate loop pushes to the same MR.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import timedelta

from agentkit import db
from agentkit.backlog import TaskType
from agentkit.clock import parse_iso
from agentkit.context import Ctx
from agentkit.forge import ForgeError, ReviewFeedback, is_agent_comment

log = logging.getLogger(__name__)

FEEDBACK_FILE = "review-feedback.md"
RESPONSE_FILE = "review-response.md"
ITEM_MAX = 20_000
RESPONSE_MAX = 60_000  # GitHub's comment limit is 65536


def from_reviewer(items: Sequence[ReviewFeedback], reviewer: str) -> list[ReviewFeedback]:
    """The reviewer's own comments, oldest first; never the agent's, even when both share one account."""
    wanted = reviewer.lower()
    own = [i for i in items if i.author.lower() == wanted and i.body.strip() and not is_agent_comment(i.body)]
    return sorted(own, key=lambda i: parse_iso(i.created_at))


def feedback_markdown(task_id: str, mr_ref: str, items: Sequence[ReviewFeedback]) -> str:
    lines = [
        f"# Review feedback: {task_id}",
        "",
        f"The human reviewer's comments on {mr_ref}, collected by the orchestrator. Where they differ from "
        "acceptance.md or design.md, the comments win.",
        "",
    ]
    for number, item in enumerate(items, start=1):
        place = f"`{item.path}`" + (f", line {item.line}" if item.line else "") if item.path else "general"
        text = item.body.strip()
        text = text if len(text) <= ITEM_MAX else text[:ITEM_MAX] + "\n…(truncated)"
        lines += [f"## R-{number}: {place}", "", *(f"> {line}".rstrip() for line in text.splitlines()), ""]
    return "\n".join(lines)


def collect_feedback(ctx: Ctx) -> None:
    """Send every task in review with new feedback back to work; one failing MR never stops the others."""
    if not ctx.profile.workflow.address_review_feedback:
        return
    for row in db.list_tasks(ctx.conn, ("review",)):
        if row.mr_iid is None:
            continue
        try:
            post_response(ctx, row)  # a reply that failed earlier
            _collect_one(ctx, row, row.mr_iid)
        except ForgeError as exc:
            log.warning("review feedback of %s: %s", ctx.forge_info.mr_ref(row.mr_iid), exc)
        except Exception:
            log.exception("collecting review feedback failed for %s", row.id)


def _collect_one(ctx: Ctx, row: db.TaskRow, iid: int) -> None:
    handled = db.handled_feedback(ctx.conn, row.id)
    items = from_reviewer(ctx.forge.review_feedback(iid), ctx.forge_info.human_reviewer)
    items = [i for i in items if i.id not in handled]
    if not items:
        return
    settle = timedelta(minutes=ctx.profile.workflow.review_settle_minutes)
    if ctx.clock.now() - parse_iso(items[-1].created_at) < settle:
        log.info("%s has new review comments; waiting until the review settles", row.id)
        return
    remote = ctx.git.remote_ref(row.branch)
    if not ctx.git.ref_exists(remote):
        log.warning("%s has review feedback but its branch %s is gone", row.id, row.branch)
        return
    ctx.git.set_branch(row.branch, ctx.git.rev_parse(remote))  # keeps commits the reviewer pushed
    ctx.admin.write_spec(
        row.id,
        row.branch,
        FEEDBACK_FILE,
        feedback_markdown(row.id, ctx.forge_info.mr_ref(iid), items),
        f"docs({row.id}): review feedback",
        ctx.identity,
    )
    step = "infra" if row.type == TaskType.INFRA.value else "developing"
    db.start_review_round(ctx.conn, row.id, [i.id for i in items], step, ctx.now())
    log.info("%s goes back to %s for %d review comment(s)", row.id, step, len(items))


def post_response(ctx: Ctx, row: db.TaskRow) -> None:
    """Answer the reviewer once the rework is pushed. On failure the next run tries again."""
    if row.mr_iid is None or not db.feedback_awaits_reply(ctx.conn, row.id):
        return
    answer = (ctx.admin.spec(row.id, RESPONSE_FILE, row.branch) or "").strip()
    if len(answer) > RESPONSE_MAX:
        answer = answer[:RESPONSE_MAX] + "\n\n…(truncated)"
    body = (
        f"@{ctx.forge_info.human_reviewer} your review comments were worked on; the branch is at "
        f"{row.head_sha[:12]} and passed QA and the gate.\n\n"
        + (answer or f"The agent wrote no {RESPONSE_FILE}; please check the new commits.")
    )
    try:
        ctx.forge.comment_mr(row.mr_iid, body)
    except ForgeError as exc:
        log.warning("reply on %s failed, will retry: %s", ctx.forge_info.mr_ref(row.mr_iid), exc)
        return
    db.mark_feedback_replied(ctx.conn, row.id, ctx.now())
