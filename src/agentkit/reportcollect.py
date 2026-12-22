"""Gathers the milestone report's data: backlog and MILESTONES.md from the default branch, pipeline rows,
releases and deployments from SQLite, spec files via `git show` (default branch for merged tasks, the task
branch for in-flight ones)."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass

from agentkit import db
from agentkit.backlog import MILESTONES_FILE, Milestone, Task, milestone_key, parse_milestones
from agentkit.context import Ctx
from agentkit.releaseflow import approved
from agentkit.report import (
    NO_MILESTONE,
    EnvStatus,
    MilestoneReport,
    ReleaseStatus,
    TaskEntry,
    deployment_status,
    milestone_sort_key,
    task_state,
)
from agentkit.specparse import deployment_hints, parse_acceptance, qa_results

log = logging.getLogger(__name__)
SPEC_STATES = ("done", "in review", "in progress", "blocked", "needs human")


class ReportError(Exception):
    pass


@dataclass(frozen=True)
class Snapshot:
    """Everything the report needs from SQLite, read once."""

    rows: Mapping[str, db.TaskRow]
    releases: Mapping[str, db.ReleaseRow]
    deployments: tuple[db.DeploymentRow, ...]


def load_milestones(ctx: Ctx) -> tuple[Milestone, ...]:
    text = ctx.git.show_file(ctx.default_ref, f"backlog/{MILESTONES_FILE}")
    return parse_milestones(text) if text else ()


def snapshot(ctx: Ctx) -> Snapshot:
    return Snapshot(
        rows={r.id: r for r in db.list_tasks(ctx.conn)},
        releases={r.version: r for r in db.list_releases(ctx.conn)},
        deployments=tuple(db.deployments(ctx.conn)),
    )


def _spec_ref(ctx: Ctx, label: str, row: db.TaskRow | None) -> str | None:
    if label == "done":
        return ctx.default_ref
    if row is not None and row.branch and ctx.git.ref_exists(f"refs/heads/{row.branch}"):
        return f"refs/heads/{row.branch}"
    return None


def task_entry(ctx: Ctx, task: Task, row: db.TaskRow | None) -> TaskEntry:
    state = task_state(task, row)
    ref = _spec_ref(ctx, state.label, row) if state.label in SPEC_STATES else None

    def read(name: str) -> str | None:
        return ctx.git.show_file(ref, f"specs/{task.id}/{name}") if ref else None

    criteria = qa_results(parse_acceptance(read("acceptance.md")), read("qa-report.md")) if ref else ()
    return TaskEntry(
        task=task,
        state=state,
        qa_round=row.qa_round if row is not None else None,
        gate=row.gate_result if row is not None else "",
        criteria=criteria,
        deployment_hints=deployment_hints(read("infra-notes.md")) if state.label == "done" else (),
    )


def release_status(ctx: Ctx, version: str, snap: Snapshot) -> ReleaseStatus:
    rel = snap.releases.get(version)
    if rel is None:
        return ReleaseStatus(version)
    envs = tuple(
        EnvStatus(
            environment=name,
            deployed=deployment_status(snap.deployments, version, name),
            needs_approval=env.approval == "human",
            approved=env.approval == "human" and approved(ctx, version, name),
        )
        for name, env in ctx.profile.deploy_section.environments.items()
    )
    return ReleaseStatus(version, rel.step, rel.mr_url, rel.failed_reason, envs)


def _milestone_index(listed: tuple[Milestone, ...], tasks: Mapping[str, Task]) -> dict[str, Milestone]:
    index = {m.key: m for m in reversed(listed)}  # first definition wins on duplicates
    for task in tasks.values():
        key = milestone_key(task.milestone) if task.milestone else ""
        if key not in index:
            index[key] = NO_MILESTONE if not key else Milestone(version=task.milestone or key, goal="")
    return index


def collect(ctx: Ctx, only: str | None = None) -> tuple[MilestoneReport, ...]:
    """One report per milestone (ordered by version, tasks without a milestone last), or just `only`."""
    tasks = ctx.backlog()
    listed = load_milestones(ctx)
    listed_keys = {m.key for m in listed}
    index = _milestone_index(listed, tasks)
    wanted = sorted(index, key=milestone_sort_key)
    if only is not None:
        if milestone_key(only) not in index:
            raise ReportError(f"unknown milestone {only} (known: {', '.join(k for k in wanted if k) or 'none'})")
        wanted = [milestone_key(only)]
    snap = snapshot(ctx)
    return tuple(_milestone_report(ctx, index[key], key in listed_keys, tasks, snap) for key in wanted)


def _milestone_report(
    ctx: Ctx, milestone: Milestone, listed: bool, tasks: Mapping[str, Task], snap: Snapshot
) -> MilestoneReport:
    key = milestone.key
    members = sorted(
        (t for t in tasks.values() if (milestone_key(t.milestone) if t.milestone else "") == key),
        key=lambda t: t.id,
    )
    entries = tuple(task_entry(ctx, t, snap.rows.get(t.id)) for t in members)
    release = release_status(ctx, key, snap) if key and ctx.profile.deploy_enabled else None
    return MilestoneReport(milestone, entries, release, listed or not key)


def milestone_report(ctx: Ctx, milestone: str) -> MilestoneReport | None:
    """The report of one milestone, or None when it cannot be built (never raises: used by releases)."""
    try:
        (report,) = collect(ctx, milestone)
    except Exception:  # a broken report must never stop a release
        log.exception("milestone report for %s failed", milestone)
        return None
    return report
