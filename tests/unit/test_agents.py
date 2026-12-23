"""Tests for agentkit.agents (pure parts: command line, stream parsing, status)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from agentkit.agents import (
    AgentRequest,
    StreamSummary,
    build_command,
    interpret,
    parse_status,
    summarize_stream,
)

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def request(role: str = "developer", max_turns: int | None = None) -> AgentRequest:
    return AgentRequest(
        role=role,
        task="T-0001",
        prompt="do the thing",
        model="opus",
        cwd=Path("/tmp/wt"),
        log_path=Path("/tmp/log"),
        timeout_s=60,
        max_turns=max_turns,
    )


def summary(text: str, retry_delay_ms: int | None = None, subtype: str = "success") -> StreamSummary:
    return StreamSummary(text, 0.5, False, subtype, retry_delay_ms)


def test_parse_status_takes_last_status_line() -> None:
    text = "STATUS: FAIL - early\nmore work\nSTATUS: DONE - all good\n"

    assert parse_status(text) == ("DONE", "all good")


def test_parse_status_missing_line_is_fail() -> None:
    status, reason = parse_status("I did some work")

    assert status == "FAIL"
    assert "no STATUS" in reason


def test_summarize_stream_extracts_cost_result_text_and_retry() -> None:
    lines = [
        json.dumps({"type": "system", "subtype": "init"}),
        json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "thinking aloud"}]}}),
        json.dumps({"type": "system", "subtype": "api_retry", "error": "rate_limit", "retry_delay_ms": 60000}),
        "not json at all",
        json.dumps({"type": "result", "subtype": "success", "total_cost_usd": 1.25, "result": "STATUS: DONE"}),
    ]

    result = summarize_stream(lines)

    assert result.cost_usd == 1.25
    assert result.retry_delay_ms == 60000
    assert result.subtype == "success"
    assert "thinking aloud" in result.text
    assert result.text.endswith("STATUS: DONE")


def test_summarize_stream_ignores_non_rate_limit_retries() -> None:
    lines = [json.dumps({"type": "system", "subtype": "api_retry", "error": "overloaded", "retry_delay_ms": 5})]

    assert summarize_stream(lines).retry_delay_ms is None


def test_interpret_sets_rate_limited_until() -> None:
    result = interpret(summary("STATUS: DONE", retry_delay_ms=90_000), 3.0, NOW)

    assert result.rate_limited_until == NOW + timedelta(seconds=90)
    assert result.status == "DONE"


def test_interpret_without_retry_has_no_rate_limit_and_parses_selected() -> None:
    result = interpret(summary("SELECTED: T-0042\nSTATUS: DONE"), 1.0, NOW)

    assert result.rate_limited_until is None
    assert result.selected == "T-0042"


def test_interpret_turns_error_subtype_into_fail() -> None:
    result = interpret(summary("STATUS: DONE", subtype="error_max_turns"), 1.0, NOW)

    assert result.status == "FAIL"


def test_build_command_has_exactly_documented_flags() -> None:
    argv = build_command(request())

    assert argv == [
        "claude",
        "-p",
        "--agent",
        "developer",
        "--model",
        "opus",
        "--permission-mode",
        "auto",
        "--permission-prompts",
        "none",
        "--output-format",
        "stream-json",
        "--verbose",
        "do the thing",
    ]


def test_build_command_adds_max_turns_only_when_set() -> None:
    argv = build_command(request(max_turns=40))

    assert argv[-3:] == ["--max-turns", "40", "do the thing"]
    assert "--max-turns" not in build_command(request(max_turns=None))


def test_release_manager_role_maps_to_hyphenated_agent() -> None:
    argv = build_command(request(role="release_manager"))

    assert argv[argv.index("--agent") + 1] == "release-manager"


def test_scrub_env_removes_gitlab_token_and_webhooks_but_keeps_claude_auth() -> None:
    from agentkit.agents import scrub_env

    env = {
        "GITLAB_TOKEN": "glpat-x",
        "DISCORD_WEBHOOK_ALERTS": "https://discord/x",
        "SLACK_WEBHOOK_LOG": "https://hooks.slack.com/services/T0/B0/x",
        "MY_SECRET": "s",
        "ANTHROPIC_API_KEY": "k",
        "CLAUDE_CODE_OAUTH_TOKEN": "o",
        "PATH": "/usr/bin",
        "AGENTKIT_SCRUB_ENV": "CUSTOM_CRED",
        "CUSTOM_CRED": "c",
    }

    result = scrub_env(env)

    assert set(result) == {"ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "PATH", "AGENTKIT_SCRUB_ENV"}


def test_scrub_env_extended_denylist_keeps_path_identity_and_claude_auth() -> None:
    from agentkit.agents import scrub_env

    env = {
        "GITLAB_PAT": "glpat-x",
        "MY_CREDENTIALS_FILE": "/c",
        "GLAB_HOST": "gitlab.example.com",
        "NPM_AUTH": "a",
        "SSH_AUTH_SOCK": "/tmp/agent",
        "ALERTS_URL": "https://discord.com/api/webhooks/1/x",
        "SLACK_ALERTS_URL": "https://hooks.slack.com/services/T0/B0/x",
        "DOCS_URL": "https://example.com",
        "PATH": "/usr/bin",
        "GIT_AUTHOR_EMAIL": "agent@example.com",
        "ANTHROPIC_AUTH_TOKEN": "t",
    }

    assert set(scrub_env(env)) == {"DOCS_URL", "PATH", "GIT_AUTHOR_EMAIL", "ANTHROPIC_AUTH_TOKEN"}


def test_scrub_names_lists_profile_credential_envs(profile_raw: dict[str, Any]) -> None:
    from agentkit.profile import parse_profile
    from agentkit.taskflow import scrub_names

    profile_raw["gitlab"]["token_env"] = "MY_GL"
    profile_raw["notifications"]["discord"]["alerts_webhook_env"] = "ALERTS"
    names = scrub_names(parse_profile(profile_raw), "EXISTING, MY_GL")

    assert names.split(",") == [
        "EXISTING",
        "MY_GL",
        "ALERTS",
        "DISCORD_WEBHOOK_LOG",
        "SLACK_WEBHOOK_ALERTS",
        "SLACK_WEBHOOK_LOG",
    ]


def test_build_command_keeps_the_repositorys_own_settings_and_claude_md() -> None:
    """The target repo's CLAUDE.md and .claude/settings.json must keep loading: no flag may narrow the sources."""
    argv = build_command(request())

    assert not any(arg.startswith(("--setting-sources", "--bare", "--settings")) for arg in argv)


def test_every_agent_follows_the_repositorys_claude_md() -> None:
    agents = Path(__file__).resolve().parents[2] / "agents"
    for path in sorted(agents.glob("*.md")):
        text = path.read_text(encoding="utf-8")
        assert "**The repository's own conventions.**" in text, path.name
        assert "then `CLAUDE.md`" in text, path.name
