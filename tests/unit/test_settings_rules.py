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


def bash_patterns(kind: str) -> list[str]:
    rules = json.loads(SETTINGS.read_text(encoding="utf-8"))["permissions"][kind]
    return [r[len("Bash(") : -1] for r in rules if r.startswith("Bash(") and r.endswith(")")]


def bash_deny_patterns() -> list[str]:
    return bash_patterns("deny")


def matches(pattern: str, command: str) -> bool:
    """Claude Code Bash rule semantics: `*` matches anything; a trailing ` *` also matches the bare command,
    but only when it is the only wildcard."""
    regex = ".*".join(re.escape(part) for part in pattern.split("*"))
    if pattern.endswith(" *") and pattern.count("*") == 1:
        regex = regex[: -len(re.escape(" ") + ".*")] + r"(?: .*)?"
    return re.fullmatch(regex, command) is not None


@pytest.mark.parametrize("command", DEPLOYER_COMMANDS)
def test_no_bash_deny_rule_blocks_the_deployer_command(command: str) -> None:
    blocking = [p for p in bash_deny_patterns() if matches(p, command)]

    assert blocking == []


def test_deny_rules_still_block_direct_tool_calls() -> None:
    patterns = bash_deny_patterns()

    assert any(matches(p, "agentkit-orchestrate") for p in patterns)
    assert any(matches(p, "git tag v1.0.0") for p in patterns)


@pytest.mark.parametrize("command", ["git push", "git push origin HEAD"])
def test_git_push_is_left_to_the_guard(command: str) -> None:
    """Deny rules also apply to human sessions, which may push; agentkit-guard blocks it for every agent role."""
    assert [p for p in bash_deny_patterns() if matches(p, command)] == []


AGENTCTL_PREFIXES = [
    "agentctl",
    "/usr/local/bin/agentctl",
    "agentctl --project /srv/app",
    "/opt/x/agentctl --dry-run",
]


@pytest.mark.parametrize("prefix", AGENTCTL_PREFIXES)
@pytest.mark.parametrize(
    "args",
    [
        "approve-production 1.0.0 --yes",
        "release tag 1.0.0",
        "provision staging --check",
        "secrets set staging db_password",
        "infra-bootstrap",
        "infra-bootstrap --help",
    ],
)
def test_sensitive_agentctl_commands_are_denied(prefix: str, args: str) -> None:
    assert any(matches(p, f"{prefix} {args}") for p in bash_deny_patterns())


@pytest.mark.parametrize("prefix", AGENTCTL_PREFIXES)
@pytest.mark.parametrize(
    "args",
    [
        "promote 0.1.0 --yes",
        "promote T-0002 T-0008 --yes",
        "status",
        "report 0.1.0",
        "drop T-0001 --yes",
        "resume T-0001",
        "pause",
    ],
)
def test_other_agentctl_commands_ask_the_human(prefix: str, args: str) -> None:
    """An ask rule prompts in every permission mode; agentkit-guard blocks agentctl for every agent role."""
    command = f"{prefix} {args}"

    assert any(matches(p, command) for p in bash_patterns("ask"))
    assert [p for p in bash_deny_patterns() if matches(p, command)] == []


@pytest.mark.parametrize("command", ["agentkit-validate", "agentkit-validate --project /srv/app"])
def test_validate_runs_without_a_prompt(command: str) -> None:
    """It only reads; agentkit-guard still blocks it for every agent role."""
    assert any(matches(p, command) for p in bash_patterns("allow"))
    assert [p for p in bash_patterns("ask") + bash_deny_patterns() if matches(p, command)] == []
