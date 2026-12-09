"""Tests for agentkit.statusline."""

from __future__ import annotations

from datetime import UTC, datetime

from agentkit.statusline import extract_usage, render

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
EVENT = {
    "model": {"display_name": "Opus"},
    "rate_limits": {
        "five_hour": {"used_percentage": 42.4, "resets_at": 1764590400},
        "seven_day": {"used_percentage": 12, "resets_at": 1765000000},
    },
}


def test_extract_usage_with_rate_limits() -> None:
    usage = extract_usage(EVENT, NOW)

    assert usage == {
        "five_hour_pct": 42.4,
        "five_hour_resets_at": 1764590400,
        "weekly_pct": 12,
        "weekly_resets_at": 1765000000,
        "recorded_at": "2026-12-01T12:00:00+00:00",
    }


def test_extract_usage_without_rate_limits_is_none() -> None:
    assert extract_usage({"model": {"id": "x"}}, NOW) is None
    assert extract_usage({"rate_limits": {"five_hour": {}}}, NOW) is None


def test_render_with_usage() -> None:
    assert render(EVENT, extract_usage(EVENT, NOW)) == "agent-kit · Opus · 5h 42% · week 12%"


def test_render_without_usage() -> None:
    assert render({"model": {"id": "claude-x"}}, None) == "agent-kit · claude-x · usage n/a"
    assert render({}, None) == "agent-kit · ? · usage n/a"
