"""Resource decisions (deterministic, no LLM): which mode the pipeline runs in and which model per role."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path

from agentkit.clock import parse_iso
from agentkit.profile import ROLES, BudgetSection, ModelsSection

STALE_AFTER = timedelta(minutes=30)
DOWNGRADED_DEVELOPER_MODEL = "sonnet"


class Mode(StrEnum):
    NORMAL = "normal"
    QA_ONLY = "qa_only"
    STOP = "stop"


@dataclass(frozen=True)
class Usage:
    five_hour_pct: float | None
    weekly_pct: float | None
    recorded_at: datetime


@dataclass(frozen=True)
class Decision:
    mode: Mode
    reason: str
    models: dict[str, str] = field(default_factory=dict)

    def model_for(self, role: str) -> str:
        return self.models[role.replace("-", "_")]

    def to_json(self) -> str:
        return json.dumps({**asdict(self), "mode": self.mode.value}, indent=2, sort_keys=True)


def read_usage(path: Path) -> Usage | None:
    """Read `.agents/state/usage.json` written by `agentkit-statusline`; None if missing or unreadable."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return Usage(
            five_hour_pct=_pct(data.get("five_hour_pct")),
            weekly_pct=_pct(data.get("weekly_pct")),
            recorded_at=parse_iso(str(data["recorded_at"])),
        )
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _pct(value: object) -> float | None:
    return float(value) if isinstance(value, int | float) else None


def read_pause_until(path: Path) -> datetime | None:
    try:
        return parse_iso(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def decide(
    budget: BudgetSection,
    models: ModelsSection,
    usage: Usage | None,
    pause_until: datetime | None,
    now: datetime,
) -> Decision:
    base_models = {role: models.for_role(role) for role in ROLES}
    if pause_until is not None and pause_until > now:
        return Decision(Mode.STOP, f"rate-limited until {pause_until.isoformat()}", base_models)

    if usage is None or now - usage.recorded_at > STALE_AFTER:
        if budget.usage_source == "none":
            return Decision(Mode.NORMAL, "usage tracking disabled (usage_source: none)", base_models)
        age = "missing" if usage is None else f"stale ({usage.recorded_at.isoformat()})"
        return Decision(Mode.QA_ONLY, f"usage data {age}: cautious mode", base_models)

    five = usage.five_hour_pct or 0.0
    weekly = usage.weekly_pct or 0.0
    if five >= budget.five_hour_stop_at:
        reason = f"5-hour usage {five:.0f}% >= {budget.five_hour_stop_at:.0f}%"
        return Decision(Mode.STOP, reason, base_models)
    if weekly >= budget.weekly_stop_at:
        return Decision(Mode.STOP, f"weekly usage {weekly:.0f}% >= {budget.weekly_stop_at:.0f}%", base_models)

    tuned = dict(base_models)
    notes: list[str] = []
    if weekly >= budget.weekly_downgrade_dev_at:
        tuned["developer"] = DOWNGRADED_DEVELOPER_MODEL
        notes.append(f"developer downgraded (weekly {weekly:.0f}%)")
    if weekly >= budget.weekly_qa_only_at:
        return Decision(Mode.QA_ONLY, "; ".join([f"weekly usage {weekly:.0f}% >= qa_only", *notes]), tuned)
    return Decision(Mode.NORMAL, "; ".join(notes) or "within budget", tuned)
