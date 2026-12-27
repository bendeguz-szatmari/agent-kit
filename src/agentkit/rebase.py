"""Keep open agent MRs (merge or pull requests) rebased on the default branch (the only force-push in the system)."""

from __future__ import annotations

import logging
from dataclasses import replace

from agentkit import db
from agentkit.agents import LIMITED
from agentkit.backlog import Task
from agentkit.context import Ctx
from agentkit.forge import ForgeError
from agentkit.gate import status_text
from agentkit.handoff import Handoff, action_for, hand_off
from agentkit.pm import Decision
from agentkit.runnerclient import RunnerError
from agentkit.specparse import read_verdict
from agentkit.taskflow import (
    branch_changes,
    branch_file,
    branch_head,
    notify_runner_unavailable,
    protected_problem,
    qa_role,
    run_role,
    task_role,
)

log = logging.getLogger(__name__)


def has_human_commits(ctx: Ctx, row: db.TaskRow) -> bool:
    agent = ctx.profile.git.agent_email.lower()
    commits = ctx.git.branch_identities(ctx.default_ref, ctx.git.remote_ref(row.branch))
    return any(c.author_email.lower() != agent for c in commits)


def _comment_once(ctx: Ctx, row: db.TaskRow, key: str, body: str) -> None:
    since = ctx.now()[:10]
    if row.mr_iid is None or db.notification_sent_since(ctx.conn, key, row.id, since):
        return
    try:
        ctx.forge.comment_mr(row.mr_iid, body)
        db.record_notification(ctx.conn, key, row.id, ctx.now())
    except ForgeError as exc:
        log.warning("comment on %s failed: %s", ctx.forge_info.mr_ref(row.mr_iid), exc)


def rebase_all(ctx: Ctx, decision: Decision, tasks: dict[str, Task], allow_agents: bool) -> None:
    if not ctx.profile.workflow.auto_rebase_open_mrs:
        return
    for row in db.list_tasks(ctx.conn, ("review",)):
        try:
            rebase_one(ctx, decision, row, tasks.get(row.id), allow_agents)
        except Exception:
            log.exception("rebase maintenance failed for %s", row.id)


def rebase_one(ctx: Ctx, decision: Decision, row: db.TaskRow, task: Task | None, allow_agents: bool) -> None:
    remote = ctx.git.remote_ref(row.branch)
    if not ctx.git.ref_exists(remote) or ctx.git.is_ancestor(ctx.default_ref, remote):
        return
    if has_human_commits(ctx, row):
        _comment_once(
            ctx,
            row,
            "rebase_skipped_human",
            f"@{ctx.forge_info.human_reviewer} the default branch moved, but this {ctx.forge_info.mr_term} contains commits not "
            "made by agent-kit, so it will not be rebased automatically. Please rebase it yourself.",
        )
        return
    remote_sha = ctx.git.rev_parse(remote)
    ctx.git.set_branch(row.branch, remote_sha)
    onto = f"refs/remotes/{ctx.default_ref}"
    try:
        outcome = ctx.client.rebase(row.id, row.branch, onto, ctx.identity)
    except RunnerError as exc:
        log.warning("rebase of %s could not run: %s", row.id, exc)
        ctx.git.set_branch(row.branch, remote_sha)
        return
    problem = ""
    if outcome.clean:
        gate = ctx.gate().run(branch_head(ctx, row.branch), subject=row.id, ref=row.branch, report=False)
        if gate.passed:
            _push(ctx, row, task, remote_sha, gate.summary)
            return
        if gate.infra_error:
            notify_runner_unavailable(ctx, row.id, gate)
            _restore(ctx, row, remote_sha)
            return
        problem = f"gate failed after rebase: {gate.summary}\n\n{gate.report_markdown()}"
    else:
        problem = f"rebase conflict:\n{outcome.output[-4000:]}"
    if not allow_agents:
        _restore(ctx, row, remote_sha)
        log.info("rebase of %s needs agents but mode forbids it; retry later", row.id)
        return
    _resolve_with_agents(ctx, decision, row, task, remote_sha, problem, continue_rebase=not outcome.clean)


def _restore(ctx: Ctx, row: db.TaskRow, remote_sha: str) -> None:
    """Back to the pushed head: the local branch, and the runner's clone is discarded."""
    ctx.git.set_branch(row.branch, remote_sha)
    ctx.client.cleanup(row.id)


def _resolve_with_agents(
    ctx: Ctx,
    decision: Decision,
    row: db.TaskRow,
    task: Task | None,
    remote_sha: str,
    problem: str,
    continue_rebase: bool,
) -> None:
    extra = (
        "REBASE MAINTENANCE. The default branch moved and this branch must be rebased onto "
        f"{ctx.default_ref}. Problem:\n```\n{problem[-6000:]}\n```\nIf a rebase is in progress, resolve the "
        "conflicts, `git add` the files and run `git rebase --continue` until it finishes. If the gate failed, "
        "fix the code and commit. Do not push."
    )
    developer = task_role(row, "developer", f"fix({row.id}): resolve rebase", extra)
    spec = replace(developer, sync=not continue_rebase, purpose=db.REBASE)
    run = run_role(ctx, decision, spec)
    limited = run.result.status == LIMITED
    ok = run.result.status == "DONE" and not run.rebase_in_progress
    ok = ok and ctx.git.is_ancestor(ctx.default_ref, f"refs/heads/{row.branch}")
    if ok:
        qa_spec = replace(qa_role(row, f"test({row.id}): QA after rebase"), purpose=db.REBASE)
        qa = run_role(ctx, decision, qa_spec).result
        limited = qa.status == LIMITED
        ok = qa.status == "DONE" and read_verdict(branch_file(ctx, row, "qa-report.md")) == "PASS"
    if limited:
        _restore(ctx, row, remote_sha)
        log.info("rebase of %s waits for the usage limit to reset", row.id)
        return
    gate_summary = ""
    if ok:
        gate = ctx.gate().run(branch_head(ctx, row.branch), subject=row.id, ref=row.branch, report=False)
        if gate.infra_error:
            notify_runner_unavailable(ctx, row.id, gate)
            _restore(ctx, row, remote_sha)
            return
        ok, gate_summary = gate.passed, gate.summary
    if ok:
        _push(ctx, row, task, remote_sha, gate_summary)
        return
    _restore(ctx, row, remote_sha)
    _needs_human(ctx, row, task, f"automatic rebase failed: {problem[:600]}")


def _needs_human(ctx: Ctx, row: db.TaskRow, task: Task | None, reason: str) -> None:
    file = task.file if task else ""
    hand_off(
        ctx, row, task, Handoff("needs_human", "rebase", reason, action_for(row.id, file, "needs_human", reason))
    )


def _push(ctx: Ctx, row: db.TaskRow, task: Task | None, remote_sha: str, summary: str) -> None:
    """Force-push the rebased branch, unless it now touches human-owned paths (then hand off)."""
    problem = protected_problem(branch_changes(ctx, row.branch))
    if problem:
        _restore(ctx, row, remote_sha)
        _needs_human(ctx, row, task, problem)
        return
    sha = branch_head(ctx, row.branch)
    ctx.git.push_branch(row.branch, force_with_lease_sha=remote_sha)
    ctx.forge.set_status(sha, "success", ctx.profile.gate.status_name, status_text(summary), ref=row.branch)
    db.update_task(ctx.conn, row, ctx.now(), head_sha=sha, gate_result="success")
    log.info("rebased %s onto %s", row.id, ctx.default_ref)
