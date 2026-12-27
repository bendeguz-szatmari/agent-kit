"""Warns on the alerts channel when a disk the pipeline writes to is nearly full."""

from __future__ import annotations

import logging
import shutil
from dataclasses import dataclass
from pathlib import Path

from agentkit.context import Ctx
from agentkit.notify import Message

log = logging.getLogger(__name__)

GIB = 1024**3


@dataclass(frozen=True)
class DiskUsage:
    path: Path
    used_percent: float
    free_bytes: int


def _existing(path: Path) -> Path:
    """The path or its nearest existing parent: the runner's directories appear with the first task."""
    return next((p for p in (path, *path.parents) if p.exists()), path)


def disk_usages(paths: list[Path]) -> list[DiskUsage]:
    """Usage of every filesystem below `paths`, each once, named after the first path on it."""
    usages: dict[int, DiskUsage] = {}
    for path in paths:
        try:
            target = _existing(path)
            device = target.stat().st_dev
            if device in usages:
                continue
            usage = shutil.disk_usage(target)
        except OSError as exc:
            log.warning("disk usage of %s is unknown: %s", path, exc)
            continue
        available = usage.used + usage.free  # like df: without the blocks reserved for root
        percent = 100 * usage.used / available if available else 0.0
        usages[device] = DiskUsage(path, percent, usage.free)
    return list(usages.values())


def warn_low_disk(ctx: Ctx) -> None:
    """One `disk_low` alert per disk and 6 hours while it is at or above notifications.disk_warn_percent."""
    layout = ctx.client.layout
    for usage in disk_usages([ctx.paths.root, layout.workspace_root, layout.exchange]):
        if usage.used_percent < ctx.profile.notifications.disk_warn_percent:
            continue
        summary = f"{usage.used_percent:.0f}% used, {usage.free_bytes / GIB:.1f} GiB free"
        log.warning("disk of %s is nearly full: %s", usage.path, summary)
        ctx.notifier.notify(
            Message(
                "disk_low",
                str(usage.path),
                "Disk nearly full",
                f"The disk of {usage.path} is nearly full: {summary}.",
                fields=(("Action needed", "Free some space, or move the runner root to a larger disk."),),
            )
        )
