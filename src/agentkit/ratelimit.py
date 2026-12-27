"""Subscription limits from the `rate_limit_event` lines of `claude -p --output-format stream-json`.

The event is not documented, so everything about it is optional here: an unknown shape is ignored.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from agentkit.clock import iso

FALLBACK_PAUSE = timedelta(minutes=30)
MAX_PAUSE = timedelta(days=8)  # longer than the weekly window: a wrong value never stops the pipeline for good
MILLISECONDS_FROM = 1e11  # epoch seconds stay below this until the year 5138


@dataclass(frozen=True)
class Window:
    pct: float | None = None
    resets_at: datetime | None = None


@dataclass(frozen=True)
class RateLimit:
    rejected: bool
    kind: str = ""
    resets_at: datetime | None = None
    five_hour: Window = Window()
    weekly: Window = Window()

    def pause_until(self, now: datetime) -> datetime:
        """When a rejected request may be tried again."""
        return min(self.resets_at or now + FALLBACK_PAUSE, now + MAX_PAUSE)

    def usage_record(self, now: datetime) -> dict[str, Any] | None:
        """The usage.json content (the statusline's format); None when the event had no percentages."""
        if self.five_hour.pct is None and self.weekly.pct is None:
            return None
        return {
            "five_hour_pct": self.five_hour.pct,
            "five_hour_resets_at": _epoch(self.five_hour.resets_at),
            "weekly_pct": self.weekly.pct,
            "weekly_resets_at": _epoch(self.weekly.resets_at),
            "recorded_at": iso(now),
        }


def _epoch(moment: datetime | None) -> int | None:
    return int(moment.timestamp()) if moment is not None else None


def from_epoch(value: object) -> datetime | None:
    """Epoch seconds or milliseconds; None for anything else."""
    if isinstance(value, bool) or not isinstance(value, int | float) or value <= 0:
        return None
    try:
        return datetime.fromtimestamp(value / 1000 if value >= MILLISECONDS_FROM else value, UTC)
    except (OverflowError, ValueError, OSError):
        return None


def _window(windows: object, name: str) -> Window:
    data = windows.get(name) if isinstance(windows, Mapping) else None
    if not isinstance(data, Mapping):
        return Window()
    used = data.get("utilization")
    known = isinstance(used, int | float) and not isinstance(used, bool)
    return Window(round(float(used) * 100, 1) if known else None, from_epoch(data.get("resetsAt")))  # type: ignore[arg-type]


def parse_rate_limit(event: Mapping[str, Any]) -> RateLimit | None:
    info = event.get("rate_limit_info")
    if not isinstance(info, Mapping) or not isinstance(info.get("status"), str):
        return None
    windows = info.get("unifiedWindows")
    return RateLimit(
        rejected=info["status"] == "rejected" and info.get("isUsingOverage") is not True,
        kind=str(info.get("rateLimitType") or ""),
        resets_at=from_epoch(info.get("resetsAt")),
        five_hour=_window(windows, "five_hour"),
        weekly=_window(windows, "seven_day"),
    )
