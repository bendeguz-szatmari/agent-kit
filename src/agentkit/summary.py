"""`agentkit-summary`: the morning digest sent to the log channel (nothing sent if all quiet)."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from agentkit import EXIT_CONFIG, EXIT_OK, db
from agentkit.backlog import BacklogError, Task, load_backlog, select_candidates
from agentkit.clock import Clock, SystemClock, iso, parse_iso
from agentkit.notify import Delivery, Message, channel_from_profile, render_for, route
from agentkit.paths import ProjectPaths, find_project_root
from agentkit.pm import Usage, read_usage
from agentkit.procs import dry_run_enabled
from agentkit.profile import ProfileError, Severity, load_profile


@dataclass(frozen=True)
class Digest:
    sections: tuple[tuple[str, str], ...]

    @property
    def empty(self) -> bool:
        return not self.sections


def _age(since: str, now: datetime) -> str:
    try:
        hours = (now - parse_iso(since)).total_seconds() / 3600
    except ValueError:
        return "?"
    return f"{hours / 24:.1f} d" if hours >= 48 else f"{hours:.0f} h"


def _pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.0f}%"


def build_digest(
    tasks_rows: list[db.TaskRow],
    releases: list[db.ReleaseRow],
    backlog: dict[str, Task],
    cost_24h: float,
    usage: Usage | None,
    max_open_mrs: int,
    now: datetime,
    cost_estimated: bool = False,
) -> Digest:
    since = now - timedelta(hours=24)
    merged = [r for r in tasks_rows if r.step == "merged" and parse_iso(r.updated_at) >= since]
    review = [r for r in tasks_rows if r.step == "review"]
    stuck = [r for r in tasks_rows if r.step in ("needs_human", "blocked")]
    rel_stuck = [r for r in releases if r.step in ("build_failed", "deploy_failed", "awaiting_tag")]
    staging = [r for r in releases if r.step in ("on_staging", "awaiting_production")]
    in_pipeline = [r.id for r in tasks_rows if r.step != "merged"]
    eligible = len(select_candidates(backlog, in_pipeline))
    sections: list[tuple[str, str]] = []
    if merged:
        sections.append(("Merged (24 h)", "\n".join(f"{r.id} {r.title}" for r in merged)))
    if review:
        sections.append(
            (
                "Waiting for your review",
                "\n".join(
                    f"{r.id} · {_age(r.updated_at, now)} · gate {r.gate_result or '?'} · {r.mr_url}"
                    for r in review
                ),
            )
        )
    if stuck:
        sections.append(("Needs you", "\n".join(f"{r.id} {r.step}: {r.blocked_reason[:120]}" for r in stuck)))
    if rel_stuck:
        sections.append(
            (
                "Releases needing you",
                "\n".join(f"{r.version}: {r.step} {r.failed_reason[:100]}" for r in rel_stuck),
            )
        )
    if staging:
        sections.append(
            (
                "Releases",
                "\n".join(f"{r.version} on staging, waiting for production approval" for r in staging),
            )
        )
    if len(review) >= max_open_mrs:
        sections.append(
            (
                "WIP limit",
                f"{len(review)}/{max_open_mrs} agent MRs open: no new work starts. {eligible} todo task(s) eligible.",
            )
        )
    if sections or cost_24h > 0:
        usage_text = "n/a" if usage is None else f"5 h {_pct(usage.five_hour_pct)} · week {_pct(usage.weekly_pct)}"
        sections.append(
            (
                "Cost and usage",
                f"{'~' if cost_estimated else ''}${cost_24h:.2f} in 24 h · {usage_text} · {eligible} eligible todo task(s)",
            )
        )
    return Digest(tuple(sections))


def digest_delivery(digest: Digest, project: str, now: datetime) -> Delivery:
    message = Message(
        event="daily_summary",
        subject="summary",
        title=f"Daily summary · {project}",
        description="",
        fields=digest.sections,
    )
    return route(message, Severity.LOW, project, now)


def run(paths: ProjectPaths, clock: Clock, dry_run: bool) -> int:
    try:
        profile = load_profile(paths.profile)
    except ProfileError as exc:
        print(f"agentkit-summary: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    if not profile.notifications.daily_summary.enabled:
        return EXIT_OK
    conn = db.open_db(paths.db)
    now = clock.now()
    since = iso(now - timedelta(hours=24))
    usage = read_usage(paths.usage)
    try:
        backlog = load_backlog(paths.backlog)
    except BacklogError:
        backlog = {}
    digest = build_digest(
        db.list_tasks(conn),
        db.list_releases(conn),
        backlog,
        db.cost_since(conn, since),
        usage.current(now) if usage is not None else None,
        profile.workflow.max_open_mrs,
        now,
        cost_estimated=db.estimated_cost_since(conn, since),
    )
    if digest.empty:
        return EXIT_OK
    delivery = digest_delivery(digest, profile.project.name, now)
    if dry_run:
        print(json.dumps(render_for(profile.notifications, delivery), indent=2))
        return EXIT_OK
    channel_from_profile(profile.notifications).send(delivery)
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agentkit-summary", description=__doc__)
    parser.add_argument("--project", type=Path, default=None)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    paths = ProjectPaths(args.project.resolve() if args.project else find_project_root())
    return run(paths, SystemClock(), dry_run_enabled(args.dry_run))


if __name__ == "__main__":
    sys.exit(main())
