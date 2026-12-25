"""The project settings' Bash deny rules must never block the deployer's one legitimate command.

Claude Code evaluates deny before allow, and a Bash rule's `*` matches any characters, so a pattern like
`Bash(*/agentkit-deploy *)` would also match `sudo -n -u deploy /usr/local/bin/agentkit-deploy run ...`.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

SETTINGS = Path(__file__).resolve().parents[2] / "settings" / "settings.json"
DEPLOYER_COMMANDS = [
    "sudo -n -u deploy /usr/local/bin/agentkit-deploy run app staging 1.0.0",
    "sudo -n -u deploy /opt/custom/bin/agentkit-deploy check app production 2.3.4",
    "sudo -n -u deploy /usr/local/bin/agentkit-deploy rollback app staging",
]


def bash_deny_patterns() -> list[str]:
    rules = json.loads(SETTINGS.read_text(encoding="utf-8"))["permissions"]["deny"]
    return [r[len("Bash(") : -1] for r in rules if r.startswith("Bash(") and r.endswith(")")]


def matches(pattern: str, command: str) -> bool:
    """Claude Code Bash rule semantics: `*` matches anything; a trailing ` *` also matches the bare command."""
    regex = ".*".join(re.escape(part) for part in pattern.split("*"))
    if pattern.endswith(" *"):
        regex = regex[: -len(re.escape(" ") + ".*")] + r"(?: .*)?"
    return re.fullmatch(regex, command) is not None


@pytest.mark.parametrize("command", DEPLOYER_COMMANDS)
def test_no_bash_deny_rule_blocks_the_deployer_command(command: str) -> None:
    blocking = [p for p in bash_deny_patterns() if matches(p, command)]

    assert blocking == []


def test_deny_rules_still_block_direct_tool_calls() -> None:
    patterns = bash_deny_patterns()

    assert any(matches(p, "agentctl status") for p in patterns)
    assert any(matches(p, "/usr/local/bin/agentctl status") for p in patterns)
    assert any(matches(p, "git tag v1.0.0") for p in patterns)


@pytest.mark.parametrize("command", ["git push", "git push origin HEAD"])
def test_git_push_is_left_to_the_guard(command: str) -> None:
    """Deny rules also apply to human sessions, which may push; agentkit-guard blocks it for every agent role."""
    assert [p for p in bash_deny_patterns() if matches(p, command)] == []
