"""Release state machine: milestone → release MR → tag (human) → build → deploy per environment."""

from __future__ import annotations

import json
import logging
from pathlib import Path

from agentkit import db
from agentkit.approvals import approval_path, check_approval
from agentkit.backlog import Task, milestone_complete, milestone_key, milestones
from agentkit.build import Builder, BuildError, tag_for
from agentkit.context import Ctx
from agentkit.forge import ForgeError
from agentkit.gate import status_text
from agentkit.mrdesc import release_mr_description
from agentkit.notify import Message
from agentkit.pm import Decision, Mode, pm_decision
from agentkit.secrets import missing_secrets, provision_fingerprint
from agentkit.syslayout import load_layout
from agentkit.taskflow import (
    RoleSpec,
    branch_changes,
    branch_head,
    build_config_paths,
    notify_runner_unavailable,
    protected_problem,
    run_role,
)

log = logging.getLogger(__name__)
DEPLOY_STEPS = ("deploying_staging", "deploying_production")


def version_for(milestone: str) -> str:
    return milestone_key(milestone)


def builder(ctx: Ctx) -> Builder:
    return Builder(
        ctx.profile, ctx.git, ctx.client, ctx.gate(), ctx.conn, ctx.clock, ctx.paths.artifacts, ctx.paths.logs
    )


def auto_envs(ctx: Ctx) -> list[str]:
    return [n for n, e in ctx.profile.deploy_section.environments.items() if e.approval == "auto"]


def human_envs(ctx: Ctx) -> list[str]:
    return [n for n, e in ctx.profile.deploy_section.environments.items() if e.approval == "human"]


def ingest_deploy_results(ctx: Ctx) -> None:
    directory = ctx.paths.deploy_results
    if not directory.is_dir():
        return
    for path in sorted(directory.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        db.add_deployment(
            ctx.conn,
            db.DeploymentRow(
                version=str(data.get("version", "")),
                environment=str(data.get("environment", "")),
                result=str(data.get("result", "")),
                at=str(data.get("at", "")),
                action=str(data.get("action", "run")),
                manifest_sha256=str(data.get("manifest_sha256", "")),
                source_file=path.name,
            ),
        )


def _notify(
    ctx: Ctx, event: str, rel: db.ReleaseRow, title: str, text: str, step: str, *, dedup: bool = True
) -> None:
    message = Message(event, f"release:{rel.version}:{step}", title, text, rel.mr_url, step)
    ctx.notifier.notify(message, dedup=dedup)


def _fail(ctx: Ctx, rel: db.ReleaseRow, step: str, event: str, reason: str) -> db.ReleaseRow:
    updated = db.update_release(ctx.conn, rel, ctx.now(), step=step, failed_reason=reason[:2000])
    action = f"Fix the cause, then run `agentctl resume release {rel.version}`."
    title = f"Release {rel.version}: {step.replace('_', ' ')}"
    # Never dropped as a repeat: it fails again only after a human resumed it.
    _notify(ctx, event, updated, title, f"{reason}\n\n{action}", step, dedup=False)
    return updated


# --- start ----------------------------------------------------------------------------------------------


def start_releases(ctx: Ctx, decision: Decision, tasks: dict[str, Task]) -> None:
    for milestone in milestones(tasks):
        version = version_for(milestone)
        if db.get_release(ctx.conn, version) or not milestone_complete(tasks, milestone):
            continue
        if ctx.git.ref_exists(f"refs/tags/{tag_for(version)}"):
            continue
        if decision.mode is not Mode.NORMAL:
            log.info("release %s waits: mode %s", version, decision.mode.value)
            continue
        open_release(ctx, decision, milestone, version, [t.id for t in tasks.values() if t.milestone == milestone])


def open_release(ctx: Ctx, decision: Decision, milestone: str, version: str, task_ids: list[str]) -> None:
    branch = f"release/{version}"
    workspace = f"release-{version}"
    ctx.git.set_branch(branch, ctx.default_ref)
    extra = f"Prepare release {version} for milestone {milestone}. Tasks: {', '.join(task_ids)}."
    spec = RoleSpec("release_manager", workspace, branch, workspace, f"chore(release): {version}", extra=extra)
    result = run_role(ctx, decision, spec).result
    if result.status != "DONE":
        log.warning("release-manager for %s: %s %s", version, result.status, result.reason)
        return
    sha = branch_head(ctx, branch)
    gate = ctx.gate().run(sha, subject=f"release:{version}", ref=branch, report=False)
    if gate.infra_error:
        notify_runner_unavailable(ctx, f"release {version}", gate)
        return
    if not gate.passed:
        log.warning("gate failed on release branch %s: %s", version, gate.summary)
        return
    changed = branch_changes(ctx, branch)
    problem = protected_problem(changed)
    if problem:
        log.warning("release branch %s not pushed: %s", version, problem)
        ctx.notifier.notify(
            Message(
                "needs_human", f"release:{version}:protected", f"Release {version} not opened", problem, "", ""
            )
        )
        return
    ctx.git.push_branch(branch)
    ctx.forge.set_status(sha, "success", ctx.profile.gate.status_name, status_text(gate.summary), ref=branch)
    notes = ctx.admin.spec(workspace, "release-notes.md", branch)
    description = release_mr_description(
        notes, version, task_ids, build_config_paths(ctx, changed), _checklist_markdown(ctx, milestone)
    )
    mr = ctx.forge.find_open_mr(branch) or ctx.forge.create_mr(
        branch,
        ctx.profile.default_branch,
        f"Release {version}",
        description,
        ctx.forge_info.human_reviewer,
    )
    now = ctx.now()
    db.save_release(
        ctx.conn,
        db.ReleaseRow(
            version=version,
            milestone=milestone,
            step="release_mr_open",
            branch=branch,
            mr_iid=mr.iid,
            mr_url=mr.web_url,
            created_at=now,
            updated_at=now,
        ),
    )


def _checklist_markdown(ctx: Ctx, milestone: str) -> str:
    from agentkit.report import staging_checklist
    from agentkit.reportcollect import milestone_report

    report = milestone_report(ctx, milestone)
    return "\n".join(staging_checklist(report)).strip() if report else ""


def _checklist_compact(ctx: Ctx, milestone: str) -> str:
    from agentkit.report import compact_checklist
    from agentkit.reportcollect import milestone_report

    report = milestone_report(ctx, milestone)
    return f"\n\nCheck on staging:\n{compact_checklist(report)}" if report and report.done else ""


# --- advance ---------------------------------------------------------------------------------------------


def advance_release(ctx: Ctx, decision: Decision, rel: db.ReleaseRow) -> db.ReleaseRow:
    current = rel
    for _ in range(10):  # bounded: each iteration is one transition
        handler = HANDLERS.get(current.step)
        if handler is None:
            return current
        nxt = handler(ctx, decision, current)
        if nxt.step == current.step:
            return nxt
        current = nxt
    return current


def on_mr_open(ctx: Ctx, d: Decision, rel: db.ReleaseRow) -> db.ReleaseRow:
    if rel.mr_iid is None:
        return rel
    mr = ctx.forge.get_mr(rel.mr_iid)
    if mr.state == "merged":
        updated = db.update_release(ctx.conn, rel, ctx.now(), step="awaiting_tag")
        ctx.git.worktree_remove(ctx.worktree(f"release-{rel.version}"))  # legacy worktree, if any
        ctx.client.cleanup(f"release-{rel.version}")
        _notify(
            ctx,
            "needs_human",
            updated,
            f"Release {rel.version}: create the tag",
            f"The release {ctx.forge_info.mr_term} is merged. Run `agentctl release tag {rel.version}`.",
            "awaiting_tag",
        )
        return updated
    if mr.state == "closed":
        with db.transaction(ctx.conn):
            ctx.conn.execute("DELETE FROM releases WHERE version = ?", (rel.version,))
        _notify(
            ctx,
            "needs_human",
            rel,
            f"Release {rel.version}: {ctx.forge_info.mr_term} closed",
            f"Release {ctx.forge_info.mr_term} closed without merge.",
            "release_mr_open",
            dedup=False,
        )
    return rel


def on_awaiting_tag(ctx: Ctx, d: Decision, rel: db.ReleaseRow) -> db.ReleaseRow:
    tag = tag_for(rel.version)
    if not ctx.git.ref_exists(f"refs/tags/{tag}"):
        return rel
    return db.update_release(ctx.conn, rel, ctx.now(), step="tagged", tag_sha=ctx.git.tag_commit(tag))


def on_tagged(ctx: Ctx, d: Decision, rel: db.ReleaseRow) -> db.ReleaseRow:
    building = db.update_release(ctx.conn, rel, ctx.now(), step="building")
    try:
        result = builder(ctx).build_release(rel.version)
    except (BuildError, Exception) as exc:  # any failure ends automation for this release
        return _fail(ctx, building, "build_failed", "build_failed", f"build of {rel.version} failed: {exc}")
    return db.update_release(
        ctx.conn,
        building,
        ctx.now(),
        step="built",
        artifact_dir=str(result.artifact_dir),
        artifact_manifest_sha256=result.manifest_sha256,
    )


def preflight_problems(ctx: Ctx, rel: db.ReleaseRow, environment: str) -> list[str]:
    ref = f"refs/tags/{tag_for(rel.version)}"
    problems = [
        f"missing secret `{n}`: run `agentctl secrets set {environment} {n}`"
        for n in missing_secrets(ctx.git, ctx.profile, ref, environment, values_ref=ctx.default_ref)
    ]
    last = db.last_provision(ctx.conn, environment)
    fingerprint = provision_fingerprint(ctx.git, ctx.profile, ref)
    if last is None or last.fingerprint != fingerprint:
        problems.append(
            f"provisioning changed: run `agentctl provision {environment} --check`, then `agentctl provision {environment}`"
        )
    return problems


def deploy_command_prefix(ctx: Ctx) -> str:
    """The only command form the deployer may run (the guard enforces the same prefix)."""
    return f"sudo -n -u {ctx.profile.deploy_section.deploy_os_user} {load_layout().deploy_bin}"


def _deploy(ctx: Ctx, d: Decision, rel: db.ReleaseRow, environment: str) -> bool:
    """The deployer agent runs as the runner user in a checkout of the default branch; agentkit-deploy
    (via sudo, as the deploy user) reads the artifacts. Its report comes back as reply data."""
    manifest = ctx.paths.artifacts / rel.version / "manifest.json"
    summary = manifest.read_text(encoding="utf-8")[:4000] if manifest.is_file() else "{}"
    extra = (
        f"Deploy version {rel.version} to environment `{environment}`. Deploy command prefix (use exactly "
        f"this, followed by the subcommand, the project and the other arguments): "
        f"`{deploy_command_prefix(ctx)}`. Project name: `{ctx.paths.root.name}`. "
        f"Artifact manifest (checksum "
        f"{rel.artifact_manifest_sha256}):\n```json\n{summary}\n```\nWrite your report to "
        f".agents/reports/deploy-{environment}-{rel.version}.md."
    )
    workspace = f"deploy-{rel.version}-{environment}"
    branch = f"agentkit/{workspace}"
    ctx.git.set_branch(branch, ctx.default_ref)
    spec = RoleSpec("deployer", f"release-{rel.version}", branch, workspace, "chore: deployer leftovers", extra)
    try:
        result = run_role(ctx, d, spec).result
    finally:
        ctx.client.cleanup(workspace)
        ctx.git.delete_branch(branch)
    ingest_deploy_results(ctx)
    runs = [r for r in db.deployments(ctx.conn, environment) if r.version == rel.version and r.action == "run"]
    succeeded = bool(runs) and runs[-1].result == "success" and result.status == "DONE"
    report = ctx.paths.reports / f"deploy-{environment}-{rel.version}.md"
    _attach_report(ctx, rel, environment, report)
    return succeeded


def _attach_report(ctx: Ctx, rel: db.ReleaseRow, environment: str, report: Path) -> None:
    if not report.is_file():
        return
    text = report.read_text(encoding="utf-8")[:20000]
    try:
        ctx.forge.update_release(tag_for(rel.version), f"## Deploy report: {environment}\n\n{text}")
    except ForgeError as exc:
        log.warning("could not attach deploy report: %s", exc)


def _limit_reached(ctx: Ctx, rel: db.ReleaseRow) -> bool:
    """A deploy never starts at the usage limit: a deployer that cannot run would look like a failed deploy."""
    decision = pm_decision(ctx)
    if decision.mode is not Mode.STOP:
        return False
    log.info("deploy of %s waits: %s", rel.version, decision.reason)
    return True


def on_built(ctx: Ctx, d: Decision, rel: db.ReleaseRow) -> db.ReleaseRow:
    for environment in auto_envs(ctx):
        problems = preflight_problems(ctx, rel, environment)
        if problems:
            _notify(
                ctx,
                "needs_human",
                rel,
                f"Release {rel.version}: {environment} deploy on hold",
                "\n".join(problems),
                "built",
            )
            return rel
    if _limit_reached(ctx, rel):
        return rel
    deploying = db.update_release(ctx.conn, rel, ctx.now(), step="deploying_staging")
    return on_deploying_staging(ctx, d, deploying)


def on_deploying_staging(ctx: Ctx, d: Decision, rel: db.ReleaseRow) -> db.ReleaseRow:
    for environment in auto_envs(ctx):
        if _limit_reached(ctx, rel):
            return rel  # still deploying: continues on the first run after the reset
        if not _deploy(ctx, d, rel, environment):
            return _fail(
                ctx,
                rel,
                "deploy_failed",
                f"deploy_failed_{environment}",
                f"deploy of {rel.version} to {environment} failed",
            )
    on_staging = db.update_release(ctx.conn, rel, ctx.now(), step="on_staging")
    if not human_envs(ctx):
        return db.update_release(ctx.conn, on_staging, ctx.now(), step="released")
    waiting = db.update_release(ctx.conn, on_staging, ctx.now(), step="awaiting_production")
    envs = ", ".join(human_envs(ctx))
    _notify(
        ctx,
        "production_approval_needed",
        waiting,
        f"Release {rel.version} is on staging",
        f"Check staging, then run `agentctl approve-production {rel.version}` to deploy to {envs}."
        + _checklist_compact(ctx, rel.milestone),
        "awaiting_production",
    )
    return waiting


def approved(ctx: Ctx, version: str, environment: str) -> bool:
    path = approval_path(version, environment)
    git, ref = ctx.admin.git, ctx.admin.default_ref  # the admin repo in admin repo mode
    exists = git.show_file(ref, path) is not None
    return check_approval(
        exists,
        git.path_identities(ref, path),
        ctx.profile.git.agent_email,
        git.first_parent_shas(ref),
    ).approved


def on_awaiting_production(ctx: Ctx, d: Decision, rel: db.ReleaseRow) -> db.ReleaseRow:
    if not all(approved(ctx, rel.version, env) for env in human_envs(ctx)):
        return rel
    for environment in human_envs(ctx):
        if preflight_problems(ctx, rel, environment):
            _notify(
                ctx,
                "needs_human",
                rel,
                f"Release {rel.version}: {environment} on hold",
                "\n".join(preflight_problems(ctx, rel, environment)),
                rel.step,
            )
            return rel
    if _limit_reached(ctx, rel):
        return rel
    deploying = db.update_release(ctx.conn, rel, ctx.now(), step="deploying_production")
    return on_deploying_production(ctx, d, deploying)


def on_deploying_production(ctx: Ctx, d: Decision, rel: db.ReleaseRow) -> db.ReleaseRow:
    for environment in human_envs(ctx):
        if _limit_reached(ctx, rel):
            return rel  # still deploying: continues on the first run after the reset
        if not _deploy(ctx, d, rel, environment):
            return _fail(
                ctx,
                rel,
                "deploy_failed",
                f"deploy_failed_{environment}",
                f"deploy of {rel.version} to {environment} failed",
            )
    released = db.update_release(ctx.conn, rel, ctx.now(), step="released")
    _notify(
        ctx,
        "mr_ready_for_review",
        released,
        f"Release {rel.version} released",
        "Deployed to every environment.",
        "released",
    )
    return released


HANDLERS = {
    "release_mr_open": on_mr_open,
    "awaiting_tag": on_awaiting_tag,
    "tagged": on_tagged,
    "building": on_tagged,  # a build interrupted by a crash restarts from scratch
    "built": on_built,
    "deploying_staging": on_deploying_staging,
    "awaiting_production": on_awaiting_production,
    "deploying_production": on_deploying_production,
}


def advance_all(ctx: Ctx, decision: Decision) -> None:
    ingest_deploy_results(ctx)
    for rel in db.list_releases(ctx.conn):
        try:
            advance_release(ctx, decision, rel)
        except Exception:
            log.exception("release %s failed to advance", rel.version)
