"""`agentctl`: the human's command-line interface (no LLM)."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path

from agentkit import EXIT_CONFIG, EXIT_FAILURE, EXIT_OK, db
from agentkit.adminstore import AdminStoreError, spec_path
from agentkit.approvals import approval_path
from agentkit.backlog import (
    FILE_RE,
    BacklogError,
    Status,
    Task,
    next_task_id,
    parse_backlog,
    read_backlog_dir,
    select_promotions,
    slugify,
    waiting_text,
    with_status,
)
from agentkit.build import tag_for
from agentkit.clock import iso
from agentkit.context import Ctx
from agentkit.forge import ForgeError, dry_run_forge
from agentkit.gitops import Git
from agentkit.locks import LockBusyError, exclusive
from agentkit.notify import render_for, route
from agentkit.orchestrator import make_ctx
from agentkit.paths import ProjectPaths, find_project_root
from agentkit.pm import Mode, pm_decision
from agentkit.procs import CommandError, SubprocessRunner, dry_run_enabled
from agentkit.profile import DeployDisabledError, ProfileError, Severity, load_profile
from agentkit.releaseflow import builder, ingest_deploy_results
from agentkit.report import chat_message, render_report
from agentkit.reportcollect import ReportError, collect
from agentkit.runnerconfig import RunnerConfigError
from agentkit.secrets import SecretStore, missing_secrets, provision_fingerprint
from agentkit.statusview import pipeline_line, task_lines, waiting_notes, waiting_rows
from agentkit.syslayout import load_layout
from agentkit.taskflow import ResumeConflictError, reset_for_retry, resume_row
from agentkit.usage import collect_usage
from agentkit.usagereport import render_usage, usage_json

TASK_TEMPLATE = """---
id: {id}
title: {title}
type: feature
status: idea
priority: 3
milestone:
depends_on: []
areas: []
design: []
---

## What and why


## Design


## Notes


## Clarifications
"""


class CliError(Exception):
    def __init__(self, message: str, code: int = EXIT_FAILURE) -> None:
        super().__init__(message)
        self.code = code


def paths_from(args: argparse.Namespace) -> ProjectPaths:
    return ProjectPaths(args.project.resolve() if args.project else find_project_root())


def ctx_from(args: argparse.Namespace, need_forge: bool = True) -> Ctx:
    paths = paths_from(args)
    try:
        profile = load_profile(paths.profile)
    except ProfileError as exc:
        raise CliError(f"profile invalid:\n{exc}", EXIT_CONFIG) from exc
    forge = None if need_forge and not args.dry_run else dry_run_forge(profile)
    return make_ctx(paths, profile, dry_run=args.dry_run, forge=forge)


def confirm(prompt: str, expected: str = "y") -> bool:
    answer = input(f"{prompt} ").strip()
    return answer == expected if expected != "y" else answer.lower() in ("y", "yes")


def human_git(ctx: Ctx) -> Git:
    """Git on the code repo as the human: own identity and credentials, no agent askpass. In admin repo mode
    that is the orchestrator's code clone, not the admin checkout."""
    return Git(ctx.runner, ctx.git.repo)


def human_commit_on_default(ctx: Ctx, rel_path: str, content: str, message: str) -> str:
    return human_commit_files_on_default(ctx, {rel_path: content}, message)


def human_commit_files_on_default(ctx: Ctx, files: Mapping[str, str], message: str) -> str:
    """One commit on the admin default branch as the human (own identity and credentials), pushed."""
    try:
        return ctx.admin.commit_human(files, message, agent_email=ctx.profile.git.agent_email, dry_run=ctx.dry_run)
    except AdminStoreError as exc:
        raise CliError(str(exc)) from exc


# --- commands ---------------------------------------------------------------------------------------------


def cmd_new(args: argparse.Namespace) -> int:
    paths = paths_from(args)
    paths.backlog.mkdir(parents=True, exist_ok=True)
    existing = [m.group(1) for name in read_backlog_dir(paths.backlog) if (m := FILE_RE.match(name))]
    task_id = next_task_id(existing)
    path = paths.backlog / f"{task_id}-{slugify(args.title)}.md"
    path.write_text(TASK_TEMPLATE.format(id=task_id, title=args.title.replace("\n", " ")), encoding="utf-8")
    print(path)
    editor = os.environ.get("EDITOR")
    if editor and not args.no_edit:
        subprocess.run([*editor.split(), str(path)], check=False)
    return EXIT_OK


def _status_context(args: argparse.Namespace) -> tuple[dict[str, Task], str, str]:
    """Backlog tasks, why the pm stops the pipeline (or ''), and a problem to show. `status` still prints the
    database part when the profile or the backlog is broken."""
    try:
        ctx = ctx_from(args, need_forge=False)
        decision = pm_decision(ctx)
        stop_reason = decision.reason if decision.mode is Mode.STOP else ""
    except (CliError, CommandError, RunnerConfigError) as exc:
        return {}, "", str(exc)
    try:
        return ctx.backlog(), stop_reason, ""
    except (BacklogError, CommandError) as exc:
        return {}, stop_reason, f"backlog on {ctx.admin.default_ref} is invalid: {exc}"


def cmd_status(args: argparse.Namespace) -> int:
    paths = paths_from(args)
    conn = db.open_db(paths.db)
    if args.id and args.id != "all":
        row = db.get_task(conn, args.id)
        if row is None:
            raise CliError(f"{args.id} is not in the pipeline")
        print(json.dumps(row.__dict__, indent=2))
        print("\nRecent runs:")
        for run in db.runs_for(conn, args.id):
            print(
                f"  {run.started_at} {run.role:<16} {run.model:<8} {run.status:<8} {'~' if run.cost_estimated else ''}${run.cost_usd:.2f} {run.reason[:80]}"
            )
        print("\nGate runs:")
        for gate in db.gate_runs_for(conn, args.id):
            print(f"  {gate.started_at} {gate.sha[:10]} {gate.result:<8} {gate.summary}")
        return EXIT_OK
    tasks, stop_reason, problem = _status_context(args)
    print(pipeline_line(paths.paused.exists(), stop_reason) + "\n")
    rows = db.list_tasks(conn)
    rows += waiting_rows(tasks, [r.id for r in rows])
    print("\n".join(task_lines(rows, args.all or args.id == "all", waiting_notes(rows, tasks))))
    if problem:
        print(f"agentctl: tasks that are not started are missing here: {problem}", file=sys.stderr)
    releases = db.list_releases(conn)
    if releases:
        print(f"\n{'VERSION':<12} {'STEP':<22} MR/PR")
        for rel in releases:
            print(f"{rel.version:<12} {rel.step:<22} {rel.mr_url}")
    for dep in db.interrupted_deployments(db.deployments(conn)):
        print(f"deploy interrupted: {dep.action} {dep.version} on {dep.environment} (started {dep.at}, no result)")
    return EXIT_OK


def cmd_resume(args: argparse.Namespace) -> int:
    ctx = ctx_from(args, need_forge=False)
    if args.target == "release":
        if not args.version:
            raise CliError("usage: agentctl resume release <version>")
        rel = db.get_release(ctx.conn, args.version)
        if rel is None or rel.step not in ("build_failed", "deploy_failed"):
            raise CliError(f"release {args.version} is not in build_failed/deploy_failed")
        step = "tagged" if rel.step == "build_failed" else "built"
        db.update_release(ctx.conn, rel, ctx.now(), step=step, failed_reason="")
        print(f"release {args.version} resumes from {step}")
        return EXIT_OK
    row = db.get_task(ctx.conn, args.target)
    if row is None:
        raise CliError(f"{args.target} is not in the pipeline")
    if row.step not in ("blocked", "needs_human"):
        raise CliError(f"{row.id} is not stopped (it is at {row.step})")
    tasks = _backlog_for_resume(ctx, args.force)
    task = tasks.get(row.id)
    waiting = waiting_text(task, tasks) if task else ""
    if waiting and not args.force:
        raise CliError(f"{row.id} is {waiting}; resume it after that, or now with --force")
    try:
        resumed = resume_row(ctx, row, task, force=args.force)
    except ResumeConflictError as exc:
        raise CliError(
            f"{exc}\n`agentctl resume {row.id} --force` continues without it, `agentctl retry {row.id}` starts over"
        ) from exc
    # Back at planning it is selected like a new task, which --force doesn't change.
    note = f", {waiting}" if waiting and resumed.step == "planning" else ""
    print(f"{row.id} resumes from {resumed.step}{note}")
    return EXIT_OK


def _backlog_for_resume(ctx: Ctx, force: bool) -> dict[str, Task]:
    """The current backlog, to check dependencies. With --force a backlog that can't be read is no obstacle."""
    try:
        ctx.admin.git.fetch()
        return ctx.backlog()
    except (BacklogError, CommandError) as exc:
        if force:
            print(f"agentctl: dependencies not checked: {exc}", file=sys.stderr)
            return {}
        raise CliError(f"cannot check the dependencies (--force skips this): {exc}") from exc


def cmd_retry(args: argparse.Namespace) -> int:
    ctx = ctx_from(args, need_forge=False)
    row = db.get_task(ctx.conn, args.id)
    if row is None:
        raise CliError(f"{args.id} is not in the pipeline")
    if not args.yes and not confirm(f"Discard branch {row.branch} and restart {row.id} from planning? [y/N]"):
        return EXIT_FAILURE
    reset_for_retry(ctx, row)
    print(f"{row.id} will restart from planning on the next run")
    return EXIT_OK


def cmd_drop(args: argparse.Namespace) -> int:
    ctx = ctx_from(args, need_forge=False)
    files = ctx.admin.git.read_dir(ctx.admin.default_ref, "backlog")
    name = next((n for n in files if n.startswith(args.id + "-")), None)
    if name is None:
        raise CliError(f"no backlog file for {args.id} on {ctx.default_ref}")
    sha = human_commit_on_default(
        ctx, f"backlog/{name}", with_status(files[name], Status.DROPPED), f"chore(backlog): drop {args.id}"
    )
    print(f"{args.id} set to dropped in {sha[:10]}; the orchestrator stops working on it")
    return EXIT_OK


def cmd_promote(args: argparse.Namespace) -> int:
    ctx = ctx_from(args, need_forge=False)
    ctx.admin.git.fetch()
    files = ctx.admin.git.read_dir(ctx.admin.default_ref, "backlog")
    try:
        tasks = parse_backlog(files)
    except BacklogError as exc:
        raise CliError("backlog invalid on the default branch:\n" + "\n".join(exc.problems), EXIT_CONFIG) from exc
    promote, refused, unknown = select_promotions(tasks, args.targets)
    for target in unknown:
        print(f"unknown task or milestone: {target}", file=sys.stderr)
    for task in refused:
        print(f"skipped {task.id} ({task.status.value}, not idea): {task.title}", file=sys.stderr)
    if not promote:
        raise CliError("nothing to promote (only `idea` tasks can be promoted)")
    print("Promote to todo:")
    for task in promote:
        print(f"  {task.id} [{task.milestone or '-'}] p{task.priority} {task.title}")
    if not args.yes and not confirm(f"Set {len(promote)} task(s) to todo, commit and push as you? [y/N]"):
        return EXIT_FAILURE
    changes = {f"backlog/{t.file}": with_status(files[t.file], Status.TODO) for t in promote}
    ids = ", ".join(t.id for t in promote)
    sha = human_commit_files_on_default(ctx, changes, f"chore(backlog): promote {ids} to todo")
    print(f"promoted {ids} in {sha[:10]}; the pipeline may pick them up on the next run")
    return EXIT_OK


def cmd_report(args: argparse.Namespace) -> int:
    ctx = ctx_from(args, need_forge=False)
    ingest_deploy_results(ctx)
    try:
        reports = collect(ctx, args.milestone)
    except (ReportError, BacklogError) as exc:
        raise CliError(str(exc)) from exc
    text = render_report(reports, ctx.profile.project.name, ctx.now())
    if args.out:
        args.out.write_text(text, encoding="utf-8")
        print(f"report written to {args.out}")
    else:
        print(text, end="")
    if not args.post:
        return EXIT_OK
    message = chat_message(reports, ctx.profile.project.name)
    delivery = route(message, Severity.LOW, ctx.profile.project.name, ctx.clock.now())
    if ctx.dry_run:
        print(json.dumps(render_for(ctx.profile.notifications, delivery), indent=2))
        return EXIT_OK
    if not ctx.notifier.send_raw(delivery):
        raise CliError("could not post the report to the log channel (webhook configured?)")
    return EXIT_OK


def cmd_usage(args: argparse.Namespace) -> int:
    paths = paths_from(args)
    if not paths.db.is_file():
        raise CliError(f"no pipeline database at {paths.db}")
    now = datetime.now(UTC)
    since = iso(now - timedelta(days=args.days))
    conn = db.open_db(paths.db)
    try:
        report = collect_usage(conn, paths.logs, since, now, iso(now), args.id or "")
    finally:
        conn.close()
    text = usage_json(report) if args.json else render_usage(report, paths.root.name)
    if args.out:
        args.out.write_text(text, encoding="utf-8")
        print(f"usage written to {args.out}")
    else:
        print(text, end="")
    return EXIT_OK


def cmd_pause(args: argparse.Namespace) -> int:
    paths = paths_from(args)
    paths.state.mkdir(parents=True, exist_ok=True)
    if args.command == "pause":
        paths.paused.write_text("paused by agentctl\n", encoding="utf-8")
        print("paused")
    else:
        paths.paused.unlink(missing_ok=True)
        print("unpaused")
    return EXIT_OK


def cmd_release_tag(args: argparse.Namespace) -> int:
    ctx = ctx_from(args)
    rel = db.get_release(ctx.conn, args.version)
    if rel is None or rel.step != "awaiting_tag" or rel.mr_iid is None:
        raise CliError(f"release {args.version} is not awaiting a tag")
    mr = ctx.forge.get_mr(rel.mr_iid)
    if mr.state != "merged" or not mr.merge_commit_sha:
        raise CliError(f"the release {ctx.forge_info.mr_term} is not merged yet")
    tag = tag_for(args.version)
    git = human_git(ctx)
    git.fetch()
    print(git.out("log", "-1", "--format=%H %an <%ae>%n%s", mr.merge_commit_sha))
    if not args.yes and not confirm(f"Create annotated tag {tag} on this commit and push it? [y/N]"):
        return EXIT_FAILURE
    git.create_annotated_tag(tag, mr.merge_commit_sha, f"Release {args.version}", None)
    git.push_ref(f"refs/tags/{tag}")
    workspace = f"release-{args.version}"
    in_tag = None if ctx.profile.admin_mode else ctx.git.show_file(tag, spec_path(workspace, "release-notes.md"))
    notes = in_tag or ctx.admin.spec(workspace, "release-notes.md", None) or f"Release {args.version}"
    ctx.forge.create_release(tag, f"Release {args.version}", notes)
    db.update_release(ctx.conn, rel, ctx.now(), step="tagged", tag_sha=mr.merge_commit_sha)
    print(f"tagged {tag}; the orchestrator builds it on the next run")
    return EXIT_OK


def cmd_approve(args: argparse.Namespace) -> int:
    ctx = ctx_from(args, need_forge=False)
    ingest_deploy_results(ctx)
    staging = [d for d in db.deployments(ctx.conn) if d.version == args.version and d.result == "success"]
    print(
        f"Successful deployments of {args.version}: "
        + (", ".join(f"{d.environment} at {d.at}" for d in staging) or "none")
    )
    if not args.yes and not confirm(f"Approve {args.version} for production? [y/N]"):
        return EXIT_FAILURE
    sha = human_commit_on_default(
        ctx,
        approval_path(args.version),
        f"approved {args.version}\n",
        f"chore(release): approve {args.version} for production",
    )
    print(f"approval committed ({sha[:10]}); production deploys on the next run")
    return EXIT_OK


def cmd_gate(args: argparse.Namespace) -> int:
    ctx = ctx_from(args, need_forge=not args.local)
    sha = ctx.git.rev_parse(args.ref)
    result = ctx.gate().run(sha, subject=f"manual:{args.ref}", ref=args.ref, report=not args.local)
    print(result.summary)
    print(f"log: {result.log_path}")
    return EXIT_OK if result.passed else EXIT_FAILURE


def cmd_build(args: argparse.Namespace) -> int:
    ctx = ctx_from(args, need_forge=False)
    if not args.trial:
        raise CliError("only --trial builds are run manually; release builds run from the orchestrator")
    out, listing = builder(ctx).trial(args.ref)
    print(f"trial artifacts in {out}:")
    for line in listing:
        print(f"  {line}")
    return EXIT_OK


def cmd_artifacts(args: argparse.Namespace) -> int:
    ctx = ctx_from(args, need_forge=False)
    ingest_deploy_results(ctx)
    root = ctx.paths.artifacts
    rows = db.deployments(ctx.conn)
    interrupted = db.interrupted_deployments(rows)
    for path in sorted(p for p in root.iterdir() if p.is_dir()) if root.is_dir() else []:
        rel = db.get_release(ctx.conn, path.name)
        envs = sorted({d.environment for d in rows if d.version == path.name and d.result == "success"})
        broken = sorted({d.environment for d in interrupted if d.version == path.name})
        print(
            f"{path.name:<12} manifest {rel.artifact_manifest_sha256[:16] if rel else '?':<16} deployed: {', '.join(envs) or '-'}"
            + (f" interrupted: {', '.join(broken)}" if broken else "")
        )
    return EXIT_OK


def cmd_secrets(args: argparse.Namespace) -> int:
    ctx = ctx_from(args, need_forge=False)
    if args.action in ("list", "check"):
        ref = ctx.default_ref
        missing = missing_secrets(ctx.git, ctx.profile, ref, args.env)
        if args.action == "list":
            store = SecretStore(ctx.profile, ctx.runner, ctx.git.repo)
            print("set: " + (", ".join(sorted(store.names(args.env))) or "-"))
        print("missing: " + (", ".join(missing) or "none"))
        return EXIT_OK if not missing else EXIT_FAILURE
    if not args.name:
        raise CliError("usage: agentctl secrets set <env> <name>")
    git = human_git(ctx)
    git.fetch()
    with tempfile.TemporaryDirectory(prefix="agentctl-secrets-") as tmp:
        wt = Path(tmp) / "wt"
        git.worktree_add_detached(wt, ctx.default_ref)
        try:
            SecretStore(ctx.profile, ctx.runner, wt).store(args.env, args.name)
            base = f"{ctx.profile.deploy_section.playbook_dir}/group_vars/{args.env}"
            git._run("add", "--", f"{base}/vault.yml", f"{base}/vault.index", cwd=wt)
            git._run("commit", "-m", f"chore(secrets): set {args.name} for {args.env}", cwd=wt)
            git._run("push", git.remote, f"HEAD:refs/heads/{ctx.profile.default_branch}", cwd=wt)
        finally:
            git.worktree_remove(wt)
    print(f"{args.name} stored for {args.env} (value not shown)")
    return EXIT_OK


def cmd_provision(args: argparse.Namespace) -> int:
    ctx = ctx_from(args, need_forge=False)
    ref = args.ref or ctx.git.out("describe", "--tags", "--abbrev=0", ctx.default_ref)
    sha = ctx.git.rev_parse(ref)
    deploy_argv = _deploy_argv(ctx)
    check = ctx.runner.run(
        [*deploy_argv, "provision", ctx.paths.root.name, args.env, sha, "--check"],
        cwd=ctx.paths.root,
        timeout=3600,
    )
    print(check.output[-8000:])
    if args.check or not check.ok:
        return EXIT_OK if check.ok else EXIT_FAILURE
    prompt = (
        f"Type '{args.env}' to provision it:"
        if ctx.profile.deploy_section.environments.get(args.env)
        and ctx.profile.deploy_section.environments[args.env].approval == "human"
        else "Apply? [y/N]"
    )
    expected = args.env if prompt.startswith("Type") else "y"
    if not args.yes and not confirm(prompt, expected):
        return EXIT_FAILURE
    result = subprocess.run(
        [*deploy_argv, "provision", ctx.paths.root.name, args.env, sha], cwd=ctx.paths.root, check=False
    )
    if result.returncode != 0:
        return EXIT_FAILURE
    db.add_provision(
        ctx.conn,
        db.ProvisionRow(args.env, ref, sha, provision_fingerprint(ctx.git, ctx.profile, sha), ctx.now()),
    )
    print(f"provisioned {args.env} from {ref}")
    return EXIT_OK


def _deploy_argv(ctx: Ctx) -> list[str]:
    binary = shutil.which("agentkit-deploy") or "agentkit-deploy"
    user = ctx.profile.deploy_section.deploy_os_user
    import pwd

    if pwd.getpwuid(os.getuid()).pw_name == user:
        return [binary]
    return ["sudo", "-u", user, load_layout().deploy_bin]


def cmd_logs(args: argparse.Namespace) -> int:
    paths = paths_from(args)
    files = sorted(paths.logs.glob(f"*-{args.id}-*.jsonl")) + sorted(paths.logs.glob(f"gate-*{args.id}*.log"))
    for path in files[-20:]:
        print(path)
    return EXIT_OK


def cmd_pm(args: argparse.Namespace) -> int:
    ctx = ctx_from(args, need_forge=False)
    print(pm_decision(ctx).to_json())
    return EXIT_OK


def cmd_db(args: argparse.Namespace) -> int:
    paths = paths_from(args)
    paths.ensure_runtime_dirs()
    version = db.migrate(db.connect(paths.db))
    print(f"database {paths.db} at schema version {version}")
    return EXIT_OK


def cmd_infra_bootstrap(args: argparse.Namespace) -> int:
    from agentkit.taskflow import RoleSpec, infra_check, run_role

    ctx = ctx_from(args)
    decision = pm_decision(ctx)
    branch, workspace = "infra/bootstrap", "infra-bootstrap"
    ctx.git.fetch()
    ctx.git.set_branch(branch, ctx.default_ref)
    feedback = ""
    for _ in range(ctx.profile.budget.max_qa_retries):
        extra = "BOOTSTRAP MODE: generate the full deployment set from .agents/kit/ansible/ into the profile's playbook_dir."
        if feedback:
            extra += f"\nPrevious agentkit-infra-check output:\n```\n{feedback}\n```"
        spec = RoleSpec("infra", workspace, branch, workspace, "feat(infra): bootstrap deployment code", extra)
        result = run_role(ctx, decision, spec).result
        if result.status != "DONE":
            raise CliError(f"infra agent: {result.status} {result.reason}")
        ok, feedback = infra_check(ctx, branch, workspace)
        if ok:
            ctx.git.push_branch(branch)
            notes = ctx.admin.spec(workspace, "infra-notes.md", branch)
            mr = ctx.forge.create_mr(
                branch,
                ctx.profile.default_branch,
                "[infra] Bootstrap deployment code",
                notes or "Bootstrap",
                ctx.forge_info.human_reviewer,
            )
            ctx.client.cleanup(workspace)
            print(f"{ctx.forge_info.mr_term} opened: {mr.web_url}")
            return EXIT_OK
    raise CliError(f"agentkit-infra-check still failing:\n{feedback[-2000:]}")


# --- parser ----------------------------------------------------------------------------------------------


AddCommand = Callable[[str, Callable[[argparse.Namespace], int], str], argparse.ArgumentParser]


def _add_planning_commands(add: AddCommand) -> None:
    p = add("promote", cmd_promote, "set idea tasks (IDs or whole milestones) to todo, commit and push as you")
    p.add_argument("targets", nargs="+", metavar="milestone-or-task-id")
    p.add_argument("--yes", action="store_true")
    p = add("report", cmd_report, "milestone progress and staging checklist (Markdown)")
    p.add_argument("milestone", nargs="?")
    p.add_argument(
        "--post", action="store_true", help="also post a compact summary to the log channel (Discord or Slack)"
    )
    p.add_argument("--out", type=Path, default=None, help="write the Markdown to this file")


def _positive_days(value: str) -> float:
    days = float(value)
    if not 0 < days <= 3650:
        raise argparse.ArgumentTypeError("must be between 0 and 3650")
    return days


def _add_usage_command(add: AddCommand) -> None:
    p = add("usage", cmd_usage, "cost, time and waste of the agent runs (Markdown)")
    p.add_argument("id", nargs="?", help="only this task")
    p.add_argument("--days", type=_positive_days, default=7, help="period up to now (default: 7)")
    p.add_argument("--json", action="store_true", help="all numbers as JSON")
    p.add_argument("--out", type=Path, default=None, help="write to this file")


def _add_stopped_task_commands(add: Callable[..., argparse.ArgumentParser]) -> None:
    p = add("resume", cmd_resume, "resume a task or `release <version>`")
    p.add_argument("target")
    p.add_argument("version", nargs="?")
    p.add_argument("--force", action="store_true", help="resume although dependencies are open or conflict")
    for name, func in (("retry", cmd_retry), ("drop", cmd_drop)):
        p = add(name, func, f"{name} a task")
        p.add_argument("id")
        p.add_argument("--yes", action="store_true")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agentctl", description=__doc__)
    parser.add_argument("--project", type=Path, default=None)
    parser.add_argument("--dry-run", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    def add(name: str, func: Callable[[argparse.Namespace], int], help_text: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help_text)
        p.set_defaults(func=func)
        return p

    p = add("new", cmd_new, "create a backlog task (status idea)")
    p.add_argument("title")
    p.add_argument("--no-edit", action="store_true")
    p = add("status", cmd_status, "pipeline overview or one task")
    p.add_argument("id", nargs="?", help="a task ID, or `all` (same as --all)")
    p.add_argument("--all", action="store_true", help="also list merged, dropped and idea tasks")
    _add_stopped_task_commands(add)
    _add_planning_commands(add)
    _add_usage_command(add)
    add("pause", cmd_pause, "stop the orchestrator")
    add("unpause", cmd_pause, "let the orchestrator run again")
    p = add("release", cmd_release_tag, "release tag <version>")
    p.add_argument("action", choices=["tag"])
    p.add_argument("version")
    p.add_argument("--yes", action="store_true")
    p = add("approve-production", cmd_approve, "approve a staged version for production")
    p.add_argument("version")
    p.add_argument("--yes", action="store_true")
    p = add("gate", cmd_gate, "run the test gate")
    p.add_argument("--local", action="store_true")
    p.add_argument("ref", nargs="?", default="HEAD")
    p = add("build", cmd_build, "trial build")
    p.add_argument("--trial", action="store_true")
    p.add_argument("ref", nargs="?", default="HEAD")
    add("artifacts", cmd_artifacts, "list stored artifacts")
    p = add("secrets", cmd_secrets, "list|check|set <env> [<name>]")
    p.add_argument("action", choices=["list", "check", "set"])
    p.add_argument("env")
    p.add_argument("name", nargs="?")
    p = add("provision", cmd_provision, "provision an environment (human only)")
    p.add_argument("env")
    p.add_argument("--check", action="store_true")
    p.add_argument("--ref", default=None)
    p.add_argument("--yes", action="store_true")
    add("logs", cmd_logs, "list log files of a task").add_argument("id")
    add("pm", cmd_pm, "print the pm decision as JSON")
    add("db", cmd_db, "db init|migrate").add_argument("action", choices=["init", "migrate"])
    add("infra-bootstrap", cmd_infra_bootstrap, "run the infra agent in bootstrap mode and open an MR/PR")
    return parser


DEPLOY_COMMANDS = (
    "release",
    "approve-production",
    "provision",
    "secrets",
    "build",
    "artifacts",
    "infra-bootstrap",
)


def require_deploy_enabled(args: argparse.Namespace) -> None:
    """Deploy-only commands stop early when the profile has no build and deploy sections."""
    try:
        profile = load_profile(paths_from(args).profile)
    except ProfileError:
        return  # the command reports the invalid profile itself
    if not profile.deploy_enabled:
        raise CliError(
            f"deploy is off in the profile (no build and deploy sections): `agentctl {args.command}` is not available",
            EXIT_CONFIG,
        )


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    args.dry_run = dry_run_enabled(args.dry_run)
    try:
        if args.command in DEPLOY_COMMANDS:
            require_deploy_enabled(args)
        if args.command in ("release", "approve-production", "provision", "secrets"):
            with exclusive(paths_from(args).release_lock):
                return int(args.func(args))
        return int(args.func(args))
    except CliError as exc:
        print(f"agentctl: {exc}", file=sys.stderr)
        return exc.code
    except DeployDisabledError as exc:
        print(f"agentctl: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    except LockBusyError:
        print("agentctl: a build or deploy is running; try again shortly", file=sys.stderr)
        return EXIT_FAILURE
    except ForgeError as exc:
        print(f"agentctl: {exc}", file=sys.stderr)
        return EXIT_FAILURE


__all__ = ["SubprocessRunner", "main"]

if __name__ == "__main__":
    sys.exit(main())
