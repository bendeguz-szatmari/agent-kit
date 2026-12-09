"""`agentkit-statusline`: Claude Code statusline command that records subscription usage.

Claude Code passes a JSON object on stdin. For claude.ai subscribers it contains
`rate_limits.five_hour.used_percentage` / `rate_limits.seven_day.used_percentage` (+ `resets_at`, epoch
seconds). We persist them to .agents/state/usage.json with a timestamp and print a short status line.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from agentkit.clock import iso
from agentkit.paths import ProjectPaths, find_project_root


def extract_usage(event: dict[str, Any], now: datetime) -> dict[str, Any] | None:
    limits = event.get("rate_limits")
    if not isinstance(limits, dict):
        return None
    five = limits.get("five_hour") or {}
    week = limits.get("seven_day") or {}
    if not isinstance(five, dict) or not isinstance(week, dict):
        return None
    if "used_percentage" not in five and "used_percentage" not in week:
        return None
    return {
        "five_hour_pct": five.get("used_percentage"),
        "five_hour_resets_at": five.get("resets_at"),
        "weekly_pct": week.get("used_percentage"),
        "weekly_resets_at": week.get("resets_at"),
        "recorded_at": iso(now),
    }


def render(event: dict[str, Any], usage: dict[str, Any] | None) -> str:
    model = (event.get("model") or {}).get("display_name") or (event.get("model") or {}).get("id") or "?"
    if usage is None:
        return f"agent-kit · {model} · usage n/a"
    five = usage.get("five_hour_pct")
    week = usage.get("weekly_pct")
    return f"agent-kit · {model} · 5h {_fmt(five)} · week {_fmt(week)}"


def _fmt(value: object) -> str:
    return f"{float(value):.0f}%" if isinstance(value, int | float) else "n/a"


def write_atomic(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".tmp{os.getpid()}")
    tmp.write_text(json.dumps(data, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def main() -> int:
    try:
        event = json.load(sys.stdin)
    except (json.JSONDecodeError, ValueError):
        print("agent-kit · statusline: no input")
        return 0
    if not isinstance(event, dict):
        event = {}
    usage = extract_usage(event, datetime.now(UTC))
    if usage is not None:
        workspace = (event.get("workspace") or {}).get("project_dir") or event.get("cwd")
        root = find_project_root(Path(workspace) if workspace else None)
        with contextlib.suppress(OSError):  # the statusline must never break the session
            write_atomic(ProjectPaths(root).usage, usage)
    print(render(event, usage))
    return 0


if __name__ == "__main__":
    sys.exit(main())
