"""`agentkit-summary`: the morning digest sent to the Discord log channel (nothing sent if all quiet)."""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from agentkit import EXIT_CONFIG, EXIT_OK, db
from agentkit.backlog import BacklogError, Task, load_backlog, select_candidates
from agentkit.clock import Clock, SystemClock, iso, parse_iso
from agentkit.notify import Delivery, channel_from_profile, truncate
from agentkit.paths import ProjectPaths, find_project_root
from agentkit.pm import Usage, read_usage
from agentkit.procs import dry_run_enabled
from agentkit.profile import ProfileError, load_profile

COLOR_LOG = 0x9E9E9E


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


def build_digest(
    tasks_rows: list[db.TaskRow],
    releases: list[db.ReleaseRow],
    backlog: dict[str, Task],
    cost_24h: float,
    usage: Usage | None,
    max_open_mrs: int,
    now: datetime,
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
        usage_text = (
            "n/a" if usage is None else f"5 h {usage.five_hour_pct or 0:.0f}% · week {usage.weekly_pct or 0:.0f}%"
        )
        sections.append(
            ("Cost and usage", f"${cost_24h:.2f} in 24 h · {usage_text} · {eligible} eligible todo task(s)")
        )
    return Digest(tuple(sections))


def digest_payload(digest: Digest, project: str, now: datetime) -> Delivery:
    fields = [
        {"name": truncate(n, 256), "value": truncate(v, 1024), "inline": False} for n, v in digest.sections[:25]
    ]
    embed = {
        "title": f"Daily summary · {project}",
        "color": COLOR_LOG,
        "fields": fields,
        "timestamp": iso(now),
        "footer": {"text": project},
    }
    return Delivery(
        "log",
        {"username": f"agent-kit ({project})"[:80], "embeds": [embed], "allowed_mentions": {"parse": []}},
    )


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
    try:
        backlog = load_backlog(paths.backlog)
    except BacklogError:
        backlog = {}
    digest = build_digest(
        db.list_tasks(conn),
        db.list_releases(conn),
        backlog,
        db.cost_since(conn, iso(now - timedelta(hours=24))),
        read_usage(paths.usage),
        profile.workflow.max_open_mrs,
        now,
    )
    if digest.empty:
        return EXIT_OK
    delivery = digest_payload(digest, profile.project.name, now)
    if dry_run:
        print(delivery.payload)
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
