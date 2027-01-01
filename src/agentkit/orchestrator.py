"""`agentkit-orchestrate`: the cron entry point. One run = maintenance first, then at most N new tasks.

Order: disk check → fetch → validate → pm → sync review MRs → resume blocked → collect review feedback → rebase →
releases → continue tasks → start new tasks (normal mode and below the WIP limit).
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from agentkit import EXIT_CONFIG, EXIT_FAILURE, EXIT_OK, db
from agentkit.adminstore import AdminRepoStore, AdminStore, AdminStoreError, InRepoStore
from agentkit.backlog import BacklogError, Status, Task, select_candidates, waiting_text
from agentkit.clock import Clock, SystemClock, iso
from agentkit.context import Ctx
from agentkit.diskcheck import warn_low_disk
from agentkit.forge import ForgeApi, ForgeError, dry_run_forge, forge_info, http_forge
from agentkit.gitops import Git, askpass_env
from agentkit.handoff import Handoff, hand_off, should_resume
from agentkit.locks import LockBusyError, exclusive
from agentkit.logs import setup_logging
from agentkit.notify import Channel, Message, Notifier, channel_from_profile
from agentkit.paths import ProjectPaths, find_project_root
from agentkit.pm import Decision, Mode, pm_decision
from agentkit.procs import Runner, SubprocessRunner, dry_run_enabled
from agentkit.profile import Profile, validate_project
from agentkit.rebase import rebase_all
from agentkit.releaseflow import advance_all, start_releases
from agentkit.reviewfeedback import collect_feedback
from agentkit.runner import RunnerTransport, select_transport
from agentkit.taskflow import (
    ResumeConflictError,
    advance,
    cleanup_stale_selections,
    drop_task,
    forget_workspace,
    resume_row,
    start_task,
)

log = logging.getLogger("agentkit.orchestrator")

GIT_CLONE_TIMEOUT = 1800


def ensure_code_clone(
    paths: ProjectPaths, runner: Runner, url: str, push_env: tuple[tuple[str, str], ...]
) -> None:
    """Admin repo mode: clone the code repository into .agents/code on first use, and keep that folder out
    of the admin checkout's git status even without a .gitignore entry."""
    clone = paths.code_clone
    if (clone / ".git").is_dir():
        return
    log.info("cloning the code repository %s into %s", url, clone)
    clone.parent.mkdir(parents=True, exist_ok=True)
    env = {"GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C", **dict(push_env)}
    runner.run(["git", "clone", "-q", "--", url, str(clone)], cwd=paths.root, env=env, timeout=GIT_CLONE_TIMEOUT)
    exclude = paths.root / ".git" / "info" / "exclude"
    if exclude.parent.is_dir():
        text = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
        if "/.agents/code/" not in text.splitlines():
            exclude.write_text(text + ("" if text.endswith("\n") or not text else "\n") + "/.agents/code/\n")


def make_ctx(
    paths: ProjectPaths,
    profile: Profile,
    *,
    dry_run: bool = False,
    runner: Runner | None = None,
    forge: ForgeApi | None = None,
    transport: RunnerTransport | None = None,
    clock: Clock | None = None,
    infra_check_bin: str = "agentkit-infra-check",
    channel: Channel | None = None,
) -> Ctx:
    clock = clock or SystemClock()
    runner = runner or SubprocessRunner()
    conn = db.open_db(paths.db if (not dry_run or paths.db.exists()) else Path(":memory:"))
    info = forge_info(profile)
    push_env = tuple(askpass_env(info.token_env, info.git_username).items())
    if profile.admin_repo is not None:
        ensure_code_clone(paths, runner, profile.admin_repo.code_remote_url, push_env)
        git = Git(runner, paths.code_clone, push_env=push_env)
        admin: AdminStore = AdminRepoStore(Git(runner, paths.root), runner, profile.admin_default_branch)
    else:
        git = Git(runner, paths.root, push_env=push_env)
        admin = InRepoStore(git, runner, profile.default_branch)
    if forge is None:
        forge = dry_run_forge(profile) if dry_run else http_forge(profile)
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
        forge=forge,
        runner=runner,
        clock=clock,
        notifier=notifier,
        admin=admin,
        transport=transport or select_transport(paths.root),
        dry_run=dry_run,
        infra_check_bin=infra_check_bin,
    )


# --- maintenance -----------------------------------------------------------------------------------------


def sweep_workspaces(ctx: Ctx) -> None:
    """Remove runner workspaces that no task or release needs any more (failed cleanups, killed runs)."""
    keep = [t.id for t in db.list_tasks(ctx.conn) if t.step not in ("merged", "dropped")]
    keep += [f"release-{r.version}" for r in db.list_releases(ctx.conn) if r.step == "release_mr_open"]
    ctx.client.sweep(keep)


def sync_reviews(ctx: Ctx, tasks: dict[str, Task]) -> None:
    for row in db.list_open_mrs(ctx.conn):
        task = tasks.get(row.id)
        if task is not None and task.status in (Status.DROPPED, Status.IDEA):
            drop_task(ctx, row)
            continue
        if row.mr_iid is None:
            continue
        try:
            mr = ctx.forge.get_mr(row.mr_iid)
        except ForgeError as exc:
            log.warning("%s lookup failed: %s", ctx.forge_info.mr_ref(row.mr_iid), exc)
            continue
        if mr.state == "merged":
            if task is not None:
                try:
                    ctx.admin.mark_done(row.id, task.file, ctx.identity)
                except AdminStoreError as exc:  # keeps its step: retried on the next run
                    log.warning("%s merged, but status: done could not be set: %s", row.id, exc)
                    continue
            forget_workspace(ctx, row)
            db.update_task(ctx.conn, row, ctx.now(), step="merged", worktree="")
            log.info("%s merged", row.id)
        elif mr.state == "closed":
            forget_workspace(ctx, row)
            db.delete_task(ctx.conn, row.id)
            ctx.notifier.notify(
                Message(
                    "needs_human",
                    row.id,
                    f"{row.id}: {ctx.forge_info.mr_term} closed without merge",
                    f"{ctx.forge_info.mr_term} closed without merge.",
                    row.mr_url,
                    "review",
                    (("Action needed", "Nothing; the task is back to todo unless you drop it."),),
                ),
                dedup=False,  # the row is gone: sent once per closed MR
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
        git, ref = ctx.admin.git, ctx.admin.default_ref
        current = git.blob_sha(ref, path)
        commits = (
            git.commits_touching_after_blob(ref, path, row.blocked_file_sha)
            if row.blocked_file_sha
            else git.commits_touching_since(ref, path, row.blocked_at)
        )
        if should_resume(row.blocked_file_sha, current, commits, ctx.profile.git.agent_email):
            waiting = waiting_text(task, tasks)
            if waiting:  # the edit still counts once they are done
                log.info("%s is answered, but %s", row.id, waiting)
                continue
            log.info("resuming %s after a human edit of %s", row.id, path)
            try:
                resume_row(ctx, row, task)
            except ResumeConflictError as exc:
                _stop_conflict(ctx, db.get_task(ctx.conn, row.id) or row, task, str(exc))


def _stop_conflict(ctx: Ctx, row: db.TaskRow, task: Task, reason: str) -> None:
    action = (
        f"`agentctl resume {row.id} --force` continues without the new code of {ctx.profile.default_branch}; "
        f"`agentctl retry {row.id}` starts over from it and discards the branch."
    )
    hand_off(ctx, row, task, Handoff("needs_human", row.blocked_from_step, reason, action))


def continue_tasks(ctx: Ctx, decision: Decision, tasks: dict[str, Task]) -> None:
    for row in db.list_tasks(ctx.conn, db.ACTIVE_TASK_STEPS):
        try:
            advance(ctx, decision, row, tasks, qa_only=decision.mode is Mode.QA_ONLY)
        except Exception:
            log.exception("task %s failed at %s", row.id, row.step)


def open_agent_mrs(ctx: Ctx) -> int:
    return len(db.list_open_mrs(ctx.conn))


def start_new(ctx: Ctx, decision: Decision, tasks: dict[str, Task]) -> None:
    for _ in range(ctx.profile.budget.max_tasks_per_run):
        if open_agent_mrs(ctx) >= ctx.profile.workflow.max_open_mrs:
            ctx.notifier.notify(
                Message(
                    "wip_limit_reached",
                    f"wip:{ctx.now()[:10]}",
                    "WIP limit reached",
                    f"{open_agent_mrs(ctx)} agent {ctx.forge_info.mr_term}s are open; no new task starts until one is merged or closed.",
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
    warn_low_disk(ctx)  # first: a full disk makes the steps below fail
    ctx.git.fetch()
    if ctx.admin.git is not ctx.git:
        ctx.admin.git.fetch()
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
    sweep_workspaces(ctx)
    if ctx.profile.admin_mode:
        tasks = ctx.backlog()  # merged tasks were just set to done in the admin repo
    resume_blocked(ctx, tasks)
    collect_feedback(ctx)
    rebase_all(ctx, decision, tasks, allow_agents=True)
    if ctx.profile.deploy_enabled:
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
    print(f"dry-run: {ctx.forge_info.describe()} ({ctx.forge.__class__.__name__})")
    print(f"dry-run: agent commits as {ctx.profile.git.agent_name} <{ctx.profile.git.agent_email}>")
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
    if not ctx.profile.deploy_enabled:
        print("dry-run: deploy is off: tasks end at the merged MR, no releases")
    for rel in db.list_releases(ctx.conn):
        print(f"dry-run: release {rel.version} at {rel.step}")
    in_pipeline = [r.id for r in db.list_tasks(ctx.conn) if r.step != "merged"]
    candidates = select_candidates(tasks, in_pipeline)
    print(f"dry-run: {len(candidates)} eligible candidate(s): {', '.join(t.id for t in candidates) or '-'}")
    print(
        f"dry-run: open agent {ctx.forge_info.mr_term}s {open_agent_mrs(ctx)}/{ctx.profile.workflow.max_open_mrs}"
    )
    return EXIT_OK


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
    except ForgeError as exc:
        log.error("%s", exc)
        return EXIT_FAILURE
    except Exception:
        log.exception("orchestrator run failed at %s", iso(SystemClock().now()))
        return EXIT_FAILURE


if __name__ == "__main__":
    sys.exit(main())
