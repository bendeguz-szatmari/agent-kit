"""Per-task state machine: planning → designing → [infra] → developing ⇄ testing → gating → review.

Every step is idempotent and checkpointed in SQLite, so a killed run resumes from the recorded step.
"""

from __future__ import annotations

import logging
import os
import shutil
from dataclasses import dataclass, replace
from pathlib import Path

from agentkit import db
from agentkit.agents import SCRUB_EXTRA_ENV, AgentRequest, AgentResult
from agentkit.backlog import TASK_ID_RE, Status, Task, TaskType
from agentkit.context import Ctx
from agentkit.gitlab import file_web_url
from agentkit.handoff import Handoff, action_for, hand_off
from agentkit.mrdesc import task_mr_description
from agentkit.notify import Message
from agentkit.pm import Decision
from agentkit.profile import Profile

log = logging.getLogger(__name__)
SELECT_PREFIX = "select-"
TASK_FILE_MAX = 20000


@dataclass(frozen=True)
class StepOutcome:
    row: db.TaskRow
    progressed: bool


# --- agent invocation -----------------------------------------------------------------------------


def current_task_file(ctx: Ctx, task_id: str) -> tuple[str, str] | None:
    """(file name, content) of the task's backlog file on the default branch, the human-owned truth."""
    name = next((n for n in ctx.git.list_dir(ctx.default_ref, "backlog") if n.startswith(f"{task_id}-")), None)
    if name is None:
        return None
    content = ctx.git.show_file(ctx.default_ref, f"backlog/{name}")
    return (name, content) if content is not None else None


def base_prompt(ctx: Ctx, role: str, task_id: str, worktree: Path) -> str:
    prompt = (
        f"You are the {role} agent of agent-kit. Task: {task_id}. Your working directory is the task "
        f"worktree {worktree} (a git checkout of the task branch). The project profile is "
        f".agents/profile.yaml and the domain notes are .agents/domain.md, both relative to this worktree. "
        f"Spec files for this task live in specs/{task_id}/. Follow your agent instructions exactly and end "
        f"with the single STATUS line."
    )
    current = current_task_file(ctx, task_id) if TASK_ID_RE.match(task_id) else None
    if current is None:
        return prompt
    # The branch may predate the human's latest edit (e.g. answers under ## Clarifications after a block).
    return (
        f"{prompt}\n\nCurrent task file backlog/{current[0]} on the default branch (authoritative; it may be "
        f"newer than the copy in your worktree):\n```markdown\n{current[1][:TASK_FILE_MAX]}\n```"
    )


def scrub_names(profile: Profile, existing: str = "") -> str:
    """Env var names the profile points at for credentials, merged with an existing scrub list."""
    discord = profile.notifications.discord
    names = [*existing.split(","), profile.gitlab.token_env, discord.alerts_webhook_env, discord.log_webhook_env]
    return ",".join(dict.fromkeys(n.strip() for n in names if n.strip()))


def run_role(
    ctx: Ctx, decision: Decision, role: str, task_id: str, worktree: Path, extra: str = ""
) -> AgentResult:
    stamp = ctx.clock.now().strftime("%Y%m%dT%H%M%S")
    log_path = ctx.paths.logs / f"{stamp}-{task_id}-{role}.jsonl"
    model = decision.model_for(role)
    env = {
        "AGENTKIT_ROLE": role,
        "AGENTKIT_TASK": task_id,
        "AGENTKIT_PROJECT": str(ctx.paths.root),
        "AGENTKIT_WORKTREE": str(worktree),
        "CLAUDE_CODE_DISABLE_UNCHECKED_ACTIONS_ERROR": "1",
        SCRUB_EXTRA_ENV: scrub_names(ctx.profile, os.environ.get(SCRUB_EXTRA_ENV, "")),
        **ctx.identity.env(),
    }
    request = AgentRequest(
        role=role,
        task=task_id,
        prompt=base_prompt(ctx, role, task_id, worktree) + ("\n\n" + extra if extra else ""),
        model=model,
        cwd=worktree,
        log_path=log_path,
        timeout_s=ctx.profile.budget.agent_timeout_minutes * 60,
        max_turns=ctx.profile.budget.max_turns.get(role),
        env=tuple(env.items()),
    )
    log.info("running %s for %s (model %s)", role, task_id, model)
    result = ctx.agents.run(request)
    db.add_run(
        ctx.conn,
        db.RunRow(
            started_at=ctx.now(),
            task=task_id,
            role=role,
            model=model,
            status=result.status,
            reason=result.reason[:500],
            cost_usd=result.cost_usd,
            duration_s=round(result.duration_s, 1),
            log_path=str(log_path),
        ),
    )
    return result


def commit(ctx: Ctx, worktree: Path, message: str) -> bool:
    return ctx.git.commit_all(worktree, message, ctx.identity)


# --- worktrees ----------------------------------------------------------------------------------------


def ensure_worktree(ctx: Ctx, row: db.TaskRow) -> Path:
    path = Path(row.worktree) if row.worktree else ctx.worktree(row.id)
    if path.exists() and (path / ".git").exists():
        return path
    if path.exists():
        shutil.rmtree(path)
    if ctx.git.ref_exists(f"refs/heads/{row.branch}"):
        ctx.git.worktree_add_existing(path, row.branch)
    else:
        ctx.git.worktree_add(path, row.branch, ctx.default_ref)
    return path


def cleanup_stale_selections(ctx: Ctx) -> None:
    if not ctx.paths.work.is_dir():
        return
    for path in ctx.paths.work.glob(f"{SELECT_PREFIX}*"):
        ctx.git.worktree_remove(path)
        ctx.git.delete_branch(f"agent/{path.name}")


# --- starting a task -------------------------------------------------------------------------------


def candidate_prompt(candidates: list[Task], open_rows: list[db.TaskRow], ctx: Ctx) -> str:
    lines = ["Candidate tasks (eligible: status todo, dependencies done), in priority order:"]
    lines += [
        f"- {t.id} (priority {t.priority}, type {t.type.value}) backlog/{t.file}: {t.title}" for t in candidates
    ]
    if open_rows:
        lines.append("\nOpen agent merge requests (prefer tasks unlikely to touch the same areas):")
        for row in open_rows:
            story = ctx.git.show_file(f"refs/heads/{row.branch}", f"specs/{row.id}/story.md") or ""
            areas = next((line for line in story.splitlines() if line.startswith("areas:")), "areas: unknown")
            lines.append(f"- {row.id} {row.title}: {areas}")
    lines.append("\nPick exactly one, write specs/<id>/story.md, print `SELECTED: <id>` and then the STATUS line.")
    return "\n".join(lines)


def start_task(ctx: Ctx, decision: Decision, candidates: list[Task]) -> db.TaskRow | None:
    stamp = ctx.clock.now().strftime("%Y%m%d%H%M%S")
    name = f"{SELECT_PREFIX}{stamp}"
    worktree = ctx.worktree(name)
    ctx.git.worktree_add(worktree, f"agent/{name}", ctx.default_ref)
    open_rows = db.list_tasks(ctx.conn, ("review",))
    result = run_role(ctx, decision, "po", "selection", worktree, candidate_prompt(candidates, open_rows, ctx))
    by_id = {t.id: t for t in candidates}
    if result.status != "DONE" or result.selected not in by_id:
        ctx.git.worktree_remove(worktree)
        ctx.git.delete_branch(f"agent/{name}")
        log.info("po selected nothing workable: %s %s", result.status, result.reason)
        return None
    task = by_id[result.selected]
    branch = f"feat/{task.id}"
    commit(ctx, worktree, f"docs({task.id}): story")
    ctx.git.rename_branch(worktree, branch)
    final = ctx.worktree(task.id)
    ctx.git.worktree_remove(final)
    ctx.git.worktree_remove(worktree)
    ctx.git.worktree_add_existing(final, branch)
    now = ctx.now()
    row = db.TaskRow(
        id=task.id,
        title=task.title,
        type=task.type.value,
        step="designing",
        branch=branch,
        worktree=str(final),
        created_at=now,
        updated_at=now,
    )
    return db.save_task(ctx.conn, row)


# --- continuing a task -----------------------------------------------------------------------------


def _stop(
    ctx: Ctx, row: db.TaskRow, task: Task | None, result: AgentResult | None, reason: str = ""
) -> db.TaskRow:
    blocked = result is not None and result.status == "BLOCKED"
    event = "blocked" if blocked else "needs_human"
    text = reason or (f"{result.status}: {result.reason}" if result else "stopped")
    file = task.file if task else ""
    return hand_off(ctx, row, task, Handoff(event, row.step, text, action_for(row.id, file, event, text)))


def spec_file(worktree: Path, task_id: str, name: str) -> Path:
    return worktree / "specs" / task_id / name


def read_verdict(path: Path) -> str:
    try:
        first = path.read_text(encoding="utf-8").lstrip().splitlines()[0].strip().upper()
    except (OSError, IndexError):
        return "MISSING"
    return "PASS" if first.startswith("PASS") else "FAIL" if first.startswith("FAIL") else "MISSING"


def step_designing(ctx: Ctx, d: Decision, row: db.TaskRow, task: Task | None, wt: Path) -> db.TaskRow:
    result = run_role(ctx, d, "architect", row.id, wt)
    if result.status != "DONE":
        return _stop(ctx, row, task, result)
    commit(ctx, wt, f"docs({row.id}): design and acceptance criteria")
    needs_infra = row.type == TaskType.INFRA.value or spec_file(wt, row.id, "infra-request.md").exists()
    return db.update_task(ctx.conn, row, ctx.now(), step="infra" if needs_infra else "developing")


def infra_check(ctx: Ctx, wt: Path) -> tuple[bool, str]:
    target = wt / ctx.profile.deploy.playbook_dir
    result = ctx.runner.run([ctx.infra_check_bin, "--dir", str(target)], cwd=wt, timeout=1800)
    return result.ok, result.output[-8000:]


def step_infra(ctx: Ctx, d: Decision, row: db.TaskRow, task: Task | None, wt: Path) -> db.TaskRow:
    feedback = ""
    for attempt in range(1, ctx.profile.budget.max_qa_retries + 1):
        extra = (
            f"Previous agentkit-infra-check output (fix every finding):\n```\n{feedback}\n```" if feedback else ""
        )
        result = run_role(ctx, d, "infra", row.id, wt, extra)
        if result.status != "DONE":
            return _stop(ctx, row, task, result)
        ok, feedback = infra_check(ctx, wt)
        if ok:
            commit(ctx, wt, f"feat({row.id}): deployment changes")
            nxt = "gating" if row.type == TaskType.INFRA.value else "developing"
            return db.update_task(ctx.conn, row, ctx.now(), step=nxt)
        log.info("infra-check red for %s (attempt %d)", row.id, attempt)
    return _stop(ctx, row, task, None, f"agentkit-infra-check still failing after retries:\n{feedback[-1500:]}")


def step_developing(ctx: Ctx, d: Decision, row: db.TaskRow, task: Task | None, wt: Path) -> db.TaskRow:
    hints = [f"This is QA round {row.qa_round + 1}."]
    for name in ("qa-report.md", "gate-report.md"):
        if spec_file(wt, row.id, name).exists():
            hints.append(f"Read specs/{row.id}/{name} from the previous round and fix every failure.")
    if task is not None:
        hints.append(f"Your backlog file is backlog/{task.file}; set `status: done` in your final commit.")
    result = run_role(ctx, d, "developer", row.id, wt, "\n".join(hints))
    if result.status != "DONE":
        return _stop(ctx, row, task, result)
    commit(ctx, wt, f"feat({row.id}): implementation")
    return db.update_task(ctx.conn, row, ctx.now(), step="testing")


def _next_round(ctx: Ctx, row: db.TaskRow, task: Task | None, reason: str) -> db.TaskRow:
    qa_round = row.qa_round + 1
    if qa_round >= ctx.profile.budget.max_qa_retries:
        bumped = db.update_task(ctx.conn, row, ctx.now(), qa_round=qa_round)
        return _stop(ctx, bumped, task, None, f"out of QA rounds ({qa_round}): {reason}")
    return db.update_task(ctx.conn, row, ctx.now(), step="developing", qa_round=qa_round)


def step_testing(ctx: Ctx, d: Decision, row: db.TaskRow, task: Task | None, wt: Path) -> db.TaskRow:
    report = spec_file(wt, row.id, "qa-report.md")
    report.unlink(missing_ok=True)
    result = run_role(ctx, d, "qa", row.id, wt)
    if result.status == "BLOCKED":
        return _stop(ctx, row, task, result)
    commit(ctx, wt, f"test({row.id}): QA round {row.qa_round + 1}")
    verdict = read_verdict(report)
    if verdict == "PASS":
        return db.update_task(ctx.conn, row, ctx.now(), step="gating")
    return _next_round(ctx, row, task, f"QA verdict {verdict}")


def step_gating(ctx: Ctx, d: Decision, row: db.TaskRow, task: Task | None, wt: Path) -> db.TaskRow:
    sha = ctx.git.head(wt)
    gate = ctx.gate().run(sha, subject=row.id, ref=row.branch, report=False)
    if not gate.passed:
        spec_file(wt, row.id, "gate-report.md").parent.mkdir(parents=True, exist_ok=True)
        spec_file(wt, row.id, "gate-report.md").write_text(gate.report_markdown(), encoding="utf-8")
        commit(ctx, wt, f"test({row.id}): gate report")
        ctx.notifier.notify(
            Message(
                "gate_failed_after_qa_pass",
                f"{row.id}:{sha[:12]}",
                f"{row.id}: gate failed after QA PASS",
                gate.summary,
                row.mr_url,
                "gating",
            )
        )
        failed = db.update_task(ctx.conn, row, ctx.now(), gate_result="failed", head_sha=sha)
        return _next_round(ctx, failed, task, f"gate failed: {gate.summary}")
    passed = db.update_task(ctx.conn, row, ctx.now(), gate_result="success", head_sha=sha)
    return open_review(ctx, passed, task, wt, gate.summary)


def _push_lease(ctx: Ctx, row: db.TaskRow) -> str | None:
    """Expected remote head for --force-with-lease; None for a first push of a new branch.

    After `agentctl retry` the row is new but the old remote branch may still exist: the human confirmed
    discarding it, so it is overwritten (with a lease on the state fetched at the start of this run).
    """
    if row.mr_iid and row.head_sha:
        return row.head_sha
    remote = ctx.git.remote_ref(row.branch)
    return ctx.git.rev_parse(remote) if ctx.git.ref_exists(remote) else None


def open_review(ctx: Ctx, row: db.TaskRow, task: Task | None, wt: Path, gate_summary: str) -> db.TaskRow:
    sha = ctx.git.head(wt)
    ctx.git.push(wt, row.branch, force_with_lease_sha=_push_lease(ctx, row))
    ctx.gitlab.set_status(sha, "success", ctx.profile.gate.status_name, gate_summary, ref=row.branch)
    existing = ctx.gitlab.find_open_mr(row.branch)
    section = ctx.profile.gitlab
    backlog_url = file_web_url(section, ctx.profile.default_branch, f"backlog/{task.file}") if task else ""
    if existing is None:
        prefix = "[infra] " if row.type == TaskType.INFRA.value else ""
        title = f"{prefix}{row.id}: {task.title if task else row.title}"
        description = task_mr_description(
            wt / "specs" / row.id, row.id, gate_summary, backlog_url, section.human_reviewer
        )
        existing = ctx.gitlab.create_mr(
            row.branch, ctx.profile.default_branch, title, description, section.human_reviewer
        )
    updated = db.update_task(
        ctx.conn, row, ctx.now(), step="review", mr_iid=existing.iid, mr_url=existing.web_url, head_sha=sha
    )
    ctx.notifier.notify(
        Message(
            "mr_ready_for_review",
            row.id,
            f"{row.id} ready for review: {updated.title}",
            gate_summary,
            existing.web_url,
            "review",
        )
    )
    return updated


STEP_HANDLERS = {
    "designing": step_designing,
    "infra": step_infra,
    "developing": step_developing,
    "testing": step_testing,
    "gating": step_gating,
}


def advance(ctx: Ctx, d: Decision, row: db.TaskRow, tasks: dict[str, Task], qa_only: bool) -> db.TaskRow:
    """Run steps for one task until it leaves the active steps (review, needs_human, blocked)."""
    task = tasks.get(row.id)
    if task is not None and task.status in (Status.DROPPED, Status.IDEA):
        return drop_task(ctx, row)
    current = row
    while current.step in STEP_HANDLERS:
        if qa_only and current.step == "designing":
            log.info("qa_only mode: %s waits at designing", current.id)
            return current
        wt = ensure_worktree(ctx, current)
        if current.worktree != str(wt):
            current = db.update_task(ctx.conn, current, ctx.now(), worktree=str(wt))
        current = STEP_HANDLERS[current.step](ctx, d, current, task, wt)
    return current


def drop_task(ctx: Ctx, row: db.TaskRow) -> db.TaskRow:
    if row.mr_iid:
        try:
            ctx.gitlab.close_mr(row.mr_iid)
        except Exception as exc:
            log.warning("could not close MR !%s: %s", row.mr_iid, exc)
    ctx.git.worktree_remove(Path(row.worktree) if row.worktree else ctx.worktree(row.id))
    return db.update_task(ctx.conn, row, ctx.now(), step="dropped")


def reset_for_retry(ctx: Ctx, row: db.TaskRow) -> None:
    """`agentctl retry`: discard the branch/worktree and forget the row; the task restarts at planning."""
    ctx.git.worktree_remove(Path(row.worktree) if row.worktree else ctx.worktree(row.id))
    if row.branch:
        ctx.git.delete_branch(row.branch)
    db.delete_task(ctx.conn, row.id)


def resume_row(ctx: Ctx, row: db.TaskRow) -> db.TaskRow:
    step = row.blocked_from_step or "designing"
    step = step if step in STEP_HANDLERS or step == "review" else "developing"
    return db.update_task(
        ctx.conn, row, ctx.now(), step=step, blocked_reason="", blocked_at="", blocked_file_sha=""
    )


__all__ = ["StepOutcome", "advance", "drop_task", "replace", "reset_for_retry", "resume_row", "start_task"]
