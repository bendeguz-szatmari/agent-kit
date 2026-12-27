"""Tests for agentkit.pm (resource decisions)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from agentkit.pm import DOWNGRADED_DEVELOPER_MODEL, Mode, Usage, decide, read_usage
from agentkit.profile import BudgetSection, ModelsSection

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
BUDGET = BudgetSection()
MODELS = ModelsSection()


def fresh(five: float | None, weekly: float | None) -> Usage:
    return Usage(five_hour_pct=five, weekly_pct=weekly, recorded_at=NOW - timedelta(minutes=1))


def test_low_usage_runs_normal_with_profile_models() -> None:
    decision = decide(BUDGET, MODELS, fresh(10, 20), None, NOW)

    assert decision.mode is Mode.NORMAL
    assert decision.model_for("developer") == MODELS.developer
    assert decision.model_for("release-manager") == MODELS.release_manager


def test_weekly_above_qa_only_threshold_gives_qa_only() -> None:
    decision = decide(BUDGET, MODELS, fresh(10, BUDGET.weekly_qa_only_at), None, NOW)

    assert decision.mode is Mode.QA_ONLY


def test_five_hour_above_stop_threshold_stops() -> None:
    decision = decide(BUDGET, MODELS, fresh(BUDGET.five_hour_stop_at, 10), None, NOW)

    assert decision.mode is Mode.STOP
    assert "5-hour" in decision.reason


def test_weekly_above_stop_threshold_stops() -> None:
    decision = decide(BUDGET, MODELS, fresh(10, BUDGET.weekly_stop_at), None, NOW)

    assert decision.mode is Mode.STOP
    assert "weekly" in decision.reason


def test_stale_usage_gives_qa_only() -> None:
    stale = Usage(five_hour_pct=1, weekly_pct=1, recorded_at=NOW - timedelta(hours=2))

    decision = decide(BUDGET, MODELS, stale, None, NOW)

    assert decision.mode is Mode.QA_ONLY
    assert "stale" in decision.reason


def test_missing_usage_gives_qa_only() -> None:
    decision = decide(BUDGET, MODELS, None, None, NOW)

    assert decision.mode is Mode.QA_ONLY
    assert "missing" in decision.reason


def test_usage_source_none_without_usage_runs_normal() -> None:
    budget = BudgetSection(usage_source="none")

    decision = decide(budget, MODELS, None, None, NOW)

    assert decision.mode is Mode.NORMAL


def test_pause_until_in_future_stops() -> None:
    decision = decide(BUDGET, MODELS, fresh(1, 1), NOW + timedelta(minutes=5), NOW)

    assert decision.mode is Mode.STOP
    assert "rate-limited" in decision.reason


def test_pause_until_in_past_is_ignored() -> None:
    decision = decide(BUDGET, MODELS, fresh(1, 1), NOW - timedelta(minutes=5), NOW)

    assert decision.mode is Mode.NORMAL


def test_developer_downgraded_above_weekly_downgrade_threshold() -> None:
    weekly = BUDGET.weekly_downgrade_dev_at + 1

    decision = decide(BUDGET, MODELS, fresh(1, weekly), None, NOW)

    assert decision.mode is Mode.NORMAL
    assert decision.model_for("developer") == DOWNGRADED_DEVELOPER_MODEL
    assert decision.model_for("po") == MODELS.po
    assert "downgraded" in decision.reason


def test_read_usage_parses_statusline_file(tmp_path: Path) -> None:
    path = tmp_path / "usage.json"
    path.write_text(
        json.dumps({"five_hour_pct": 42, "weekly_pct": 12.5, "recorded_at": "2026-12-01T11:59:00+00:00"}),
        encoding="utf-8",
    )

    usage = read_usage(path)

    assert usage == Usage(42.0, 12.5, datetime(2026, 12, 1, 11, 59, tzinfo=UTC))


def test_read_usage_tolerates_null_percentages(tmp_path: Path) -> None:
    path = tmp_path / "usage.json"
    path.write_text(json.dumps({"five_hour_pct": None, "recorded_at": "2026-12-01T11:59:00"}), encoding="utf-8")

    usage = read_usage(path)

    assert usage is not None
    assert usage.five_hour_pct is None
    assert usage.recorded_at.tzinfo is not None


def test_read_usage_returns_none_for_missing_or_corrupt_files(tmp_path: Path) -> None:
    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not json", encoding="utf-8")
    no_timestamp = tmp_path / "nots.json"
    no_timestamp.write_text(json.dumps({"weekly_pct": 3}), encoding="utf-8")

    assert read_usage(tmp_path / "missing.json") is None
    assert read_usage(corrupt) is None
    assert read_usage(no_timestamp) is None


RUNS = BudgetSection(usage_source="runs")


def reported(five: float | None, weekly: float | None, age: timedelta = timedelta(hours=1)) -> Usage:
    return Usage(five, weekly, NOW - age, NOW + timedelta(hours=2), NOW + timedelta(days=3))


def test_usage_from_runs_counts_until_the_window_resets() -> None:
    usage = reported(RUNS.five_hour_stop_at, 20)

    assert decide(RUNS, MODELS, usage, None, NOW).mode is Mode.STOP
    assert decide(RUNS, MODELS, usage, None, NOW + timedelta(hours=2)).mode is Mode.NORMAL


def test_weekly_usage_from_runs_outlives_the_five_hour_reset() -> None:
    usage = reported(100, RUNS.weekly_qa_only_at)

    decision = decide(RUNS, MODELS, usage, None, NOW + timedelta(hours=3))

    assert decision.mode is Mode.QA_ONLY
    assert decision.model_for("developer") == DOWNGRADED_DEVELOPER_MODEL


def test_missing_or_old_usage_from_runs_never_blocks() -> None:
    old = reported(100, 100, timedelta(days=9))

    assert decide(RUNS, MODELS, None, None, NOW).mode is Mode.NORMAL
    assert decide(RUNS, MODELS, old, None, NOW + timedelta(days=4)).mode is Mode.NORMAL
    assert decide(RUNS, MODELS, Usage(100, 100, NOW - timedelta(hours=1)), None, NOW).mode is Mode.NORMAL


def test_usage_source_none_ignores_percentages_but_not_a_reached_limit() -> None:
    none = BudgetSection(usage_source="none")

    assert decide(none, MODELS, fresh(100, 100), None, NOW).mode is Mode.NORMAL
    assert decide(none, MODELS, None, NOW + timedelta(minutes=1), NOW).mode is Mode.STOP
