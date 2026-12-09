"""`agentkit-orchestrate`: the cron entry point. One run = maintenance first, then at most N new tasks.

Order: fetch → validate → pm → sync review MRs → resume blocked → rebase → releases → continue tasks →
start new tasks (normal mode and below the WIP limit).
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from agentkit import EXIT_CONFIG, EXIT_FAILURE, EXIT_OK, db
from agentkit.agents import AgentRunner, ClaudeCliRunner
from agentkit.backlog import BacklogError, Status, Task, select_candidates
from agentkit.clock import Clock, SystemClock, iso
from agentkit.context import Ctx
from agentkit.gitlab import DryRunGitLab, GitLabApi, GitLabError, HttpGitLab
from agentkit.gitops import Git, askpass_env
from agentkit.handoff import should_resume
from agentkit.locks import LockBusyError, exclusive
from agentkit.logs import setup_logging
from agentkit.notify import Channel, Message, Notifier, channel_from_profile
from agentkit.paths import ProjectPaths, find_project_root
from agentkit.pm import Decision, Mode, decide, read_pause_until, read_usage
from agentkit.procs import Runner, SubprocessRunner, dry_run_enabled
from agentkit.profile import Profile, validate_project
from agentkit.rebase import rebase_all
from agentkit.releaseflow import advance_all, start_releases
from agentkit.taskflow import advance, cleanup_stale_selections, drop_task, resume_row, start_task

log = logging.getLogger("agentkit.orchestrator")


def make_ctx(
    paths: ProjectPaths,
    profile: Profile,
    *,
    dry_run: bool = False,
    runner: Runner | None = None,
    gitlab: GitLabApi | None = None,
    agents: AgentRunner | None = None,
    clock: Clock | None = None,
    infra_check_bin: str = "agentkit-infra-check",
    channel: Channel | None = None,
) -> Ctx:
    clock = clock or SystemClock()
    runner = runner or SubprocessRunner()
    conn = db.open_db(paths.db if (not dry_run or paths.db.exists()) else Path(":memory:"))
    push_env = tuple(askpass_env(profile.gitlab.token_env).items())
    git = Git(runner, paths.root, push_env=push_env)
    if gitlab is None:
        gitlab = DryRunGitLab(profile.gitlab) if dry_run else HttpGitLab.from_env(profile.gitlab)
    notifier = Notifier(
        profile.notifications,
        profile.project.name,
        channel or channel_from_profile(profile.notifications),
        conn,
        clock,
    )
    return Ctx(
        profile=profile,
        paths=paths,
        conn=conn,
        git=git,
        gitlab=gitlab,
        runner=runner,
        clock=clock,
        notifier=notifier,
        agents=agents or ClaudeCliRunner(clock, paths.pause_until),
        dry_run=dry_run,
        infra_check_bin=infra_check_bin,
    )


def pm_decision(ctx: Ctx) -> Decision:
    return decide(
        ctx.profile.budget,
        ctx.profile.models,
        read_usage(ctx.paths.usage),
        read_pause_until(ctx.paths.pause_until),
        ctx.clock.now(),
    )


# --- maintenance -----------------------------------------------------------------------------------------


def sync_reviews(ctx: Ctx, tasks: dict[str, Task]) -> None:
    for row in db.list_tasks(ctx.conn, ("review",)):
        task = tasks.get(row.id)
        if task is not None and task.status in (Status.DROPPED, Status.IDEA):
            drop_task(ctx, row)
            continue
        if row.mr_iid is None:
            continue
        try:
            mr = ctx.gitlab.get_mr(row.mr_iid)
        except GitLabError as exc:
            log.warning("MR !%s lookup failed: %s", row.mr_iid, exc)
            continue
        if mr.state == "merged":
            ctx.git.worktree_remove(Path(row.worktree) if row.worktree else ctx.worktree(row.id))
            db.update_task(ctx.conn, row, ctx.now(), step="merged")
            log.info("%s merged", row.id)
        elif mr.state == "closed":
            ctx.git.worktree_remove(Path(row.worktree) if row.worktree else ctx.worktree(row.id))
            db.delete_task(ctx.conn, row.id)
            ctx.notifier.notify(
                Message(
                    "needs_human",
                    row.id,
                    f"{row.id}: MR closed without merge",
                    "MR closed without merge.",
                    row.mr_url,
                    "review",
                    (("Action needed", "Nothing; the task is back to todo unless you drop it."),),
                )
            )


def resume_blocked(ctx: Ctx, tasks: dict[str, Task]) -> None:
    for row in db.list_tasks(ctx.conn, ("blocked", "needs_human")):
        task = tasks.get(row.id)
        if task is not None and task.status in (Status.DROPPED, Status.IDEA):
            drop_task(ctx, row)
            continue
        if not ctx.profile.workflow.auto_resume_on_backlog_edit or task is None or not row.blocked_at:
            continue
        path = f"backlog/{task.file}"
        current = ctx.git.blob_sha(ctx.default_ref, path)
        commits = (
            ctx.git.commits_touching_after_blob(ctx.default_ref, path, row.blocked_file_sha)
            if row.blocked_file_sha
            else ctx.git.commits_touching_since(ctx.default_ref, path, row.blocked_at)
        )
        if should_resume(row.blocked_file_sha, current, commits, ctx.profile.git.agent_email):
            log.info("resuming %s after a human edit of %s", row.id, path)
            resume_row(ctx, row)


def continue_tasks(ctx: Ctx, decision: Decision, tasks: dict[str, Task]) -> None:
    for row in db.list_tasks(ctx.conn, db.ACTIVE_TASK_STEPS):
        try:
            advance(ctx, decision, row, tasks, qa_only=decision.mode is Mode.QA_ONLY)
        except Exception:
            log.exception("task %s failed at %s", row.id, row.step)


def open_agent_mrs(ctx: Ctx) -> int:
    return len(db.list_tasks(ctx.conn, ("review",)))


def start_new(ctx: Ctx, decision: Decision, tasks: dict[str, Task]) -> None:
    for _ in range(ctx.profile.budget.max_tasks_per_run):
        if open_agent_mrs(ctx) >= ctx.profile.workflow.max_open_mrs:
            ctx.notifier.notify(
                Message(
                    "wip_limit_reached",
                    f"wip:{ctx.now()[:10]}",
                    "WIP limit reached",
                    f"{open_agent_mrs(ctx)} agent MRs await review; no new task starts until one is merged or closed.",
                ),
                dedup=True,
            )
            return
        in_pipeline = [r.id for r in db.list_tasks(ctx.conn) if r.step != "merged"]
        candidates = select_candidates(tasks, in_pipeline)
        if not candidates:
            return
        row = start_task(ctx, decision, candidates)
        if row is None:
            return
        advance(ctx, decision, row, tasks, qa_only=False)


# --- entry ---------------------------------------------------------------------------------------------


def run_once(ctx: Ctx) -> int:
    paths = ctx.paths
    if paths.paused.exists():
        log.info("paused (%s exists)", paths.paused)
        return EXIT_OK
    ctx.git.fetch()
    decision = pm_decision(ctx)
    log.info("pm: mode=%s (%s)", decision.mode.value, decision.reason)
    if decision.mode is Mode.STOP:
        return EXIT_OK
    try:
        tasks = ctx.backlog()
    except BacklogError as exc:
        log.error("backlog on the default branch is invalid: %s", exc)
        return EXIT_CONFIG
    cleanup_stale_selections(ctx)
    sync_reviews(ctx, tasks)
    resume_blocked(ctx, tasks)
    rebase_all(ctx, decision, tasks, allow_agents=True)
    try:
        with exclusive(paths.release_lock):
            start_releases(ctx, decision, tasks)
            advance_all(ctx, decision)
    except LockBusyError:
        log.info("release lock busy; skipping release steps")
    continue_tasks(ctx, decision, tasks)
    if decision.mode is Mode.NORMAL:
        start_new(ctx, decision, tasks)
    return EXIT_OK


def dry_run_report(ctx: Ctx) -> int:
    decision = pm_decision(ctx)
    print(f"dry-run: project {ctx.paths.root}")
    print(
        f"dry-run: GitLab API {ctx.gitlab.__class__.__name__} -> {getattr(ctx.gitlab, 'section', None) and _api(ctx)}"
    )
    print(
        f"dry-run: agent identity {ctx.profile.gitlab.auth_mode.value}"
        + (f" ({ctx.profile.gitlab.bot_username})" if ctx.profile.gitlab.bot_username else "")
        + f", commits as {ctx.profile.git.agent_name} <{ctx.profile.git.agent_email}>"
    )
    print(f"dry-run: pm mode={decision.mode.value} ({decision.reason}); models={decision.models}")
    try:
        tasks = ctx.backlog(ctx.default_ref if ctx.git.ref_exists(ctx.default_ref) else "HEAD")
    except BacklogError as exc:
        print(f"dry-run: backlog invalid: {exc}")
        return EXIT_CONFIG
    for row in db.list_tasks(ctx.conn):
        print(
            f"dry-run: task {row.id} at {row.step} -> would continue"
            if row.step in db.ACTIVE_TASK_STEPS
            else f"dry-run: task {row.id} at {row.step}"
        )
    for rel in db.list_releases(ctx.conn):
        print(f"dry-run: release {rel.version} at {rel.step}")
    in_pipeline = [r.id for r in db.list_tasks(ctx.conn) if r.step != "merged"]
    candidates = select_candidates(tasks, in_pipeline)
    print(f"dry-run: {len(candidates)} eligible candidate(s): {', '.join(t.id for t in candidates) or '-'}")
    print(f"dry-run: open agent MRs {open_agent_mrs(ctx)}/{ctx.profile.workflow.max_open_mrs}")
    return EXIT_OK


def _api(ctx: Ctx) -> str:
    from agentkit.gitlab import api_base

    return api_base(ctx.profile.gitlab) + f" project={ctx.profile.gitlab.project_path}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agentkit-orchestrate", description=__doc__)
    parser.add_argument("--project", type=Path, default=None)
    parser.add_argument("--dry-run", action="store_true", help="print what would run, change nothing")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    paths = ProjectPaths(args.project.resolve() if args.project else find_project_root())
    dry_run = dry_run_enabled(args.dry_run)
    setup_logging(None if dry_run else paths.logs, args.verbose)
    profile, problems = validate_project(paths)
    if profile is None:
        for problem in problems:
            log.error("validation: %s", problem)
        return EXIT_CONFIG
    try:
        if dry_run:
            ctx = make_ctx(paths, profile, dry_run=True, runner=SubprocessRunner())
            return dry_run_report(ctx)
        paths.ensure_runtime_dirs()
        with exclusive(paths.lock):
            return run_once(make_ctx(paths, profile))
    except LockBusyError:
        log.info("another orchestrator run holds the lock")
        return EXIT_OK
    except GitLabError as exc:
        log.error("GitLab: %s", exc)
        return EXIT_FAILURE
    except Exception:
        log.exception("orchestrator run failed at %s", iso(SystemClock().now()))
        return EXIT_FAILURE


if __name__ == "__main__":
    sys.exit(main())
