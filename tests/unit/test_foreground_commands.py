"""Agents run long commands in the foreground: no background tasks whose output they would poll."""

from __future__ import annotations

from agentkit.runnerexec import foreground_env


def test_commands_may_run_for_thirty_minutes_in_the_foreground() -> None:
    env = foreground_env(3600)

    assert env["BASH_DEFAULT_TIMEOUT_MS"] == env["BASH_MAX_TIMEOUT_MS"] == "1800000"
    assert env["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] == "1"


def test_a_command_never_outlives_a_shorter_agent_timeout() -> None:
    assert foreground_env(600)["BASH_MAX_TIMEOUT_MS"] == "600000"
