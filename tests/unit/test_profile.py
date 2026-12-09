"""Tests for agentkit.profile."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from agentkit.paths import ProjectPaths
from agentkit.profile import Offering, ProfileError, find_todos, parse_profile, validate_project

VALID_TASK = "---\nid: T-0001\ntitle: First\nstatus: todo\npriority: 1\n---\nBody\n"


def _problems(raw: dict[str, Any]) -> list[str]:
    with pytest.raises(ProfileError) as excinfo:
        parse_profile(raw)
    return excinfo.value.problems


def test_valid_profile_parses(profile_raw: dict[str, Any]) -> None:
    profile = parse_profile(profile_raw)

    assert profile.gitlab.offering is Offering.COM
    assert profile.default_branch == "main"
    assert profile.command("lint") == "uv run ruff check"


def test_todo_fields_are_reported_with_dotted_paths(profile_raw: dict[str, Any]) -> None:
    profile_raw["project"]["name"] = "TODO"
    profile_raw["stack"]["languages"] = ["TODO: pick one"]

    problems = _problems(profile_raw)

    assert "project.name: still TODO" in problems
    assert "stack.languages[0]: still TODO" in problems


def test_find_todos_ignores_non_placeholder_values() -> None:
    assert list(find_todos({"a": {"b": "done", "c": 3}})) == []


def test_gate_step_not_in_stack_commands_is_rejected(profile_raw: dict[str, Any]) -> None:
    profile_raw["gate"]["steps"] = ["lint", "test_e2e"]

    problems = _problems(profile_raw)

    assert any("gate.steps not defined in stack.commands: test_e2e" in p for p in problems)


def test_gitlab_com_free_with_project_token_is_rejected(profile_raw: dict[str, Any]) -> None:
    profile_raw["gitlab"]["tier"] = "free"

    problems = _problems(profile_raw)

    assert any("project access tokens need Premium" in p for p in problems)


def test_bot_user_without_bot_username_is_rejected(profile_raw: dict[str, Any]) -> None:
    profile_raw["gitlab"]["auth_mode"] = "bot_user"

    problems = _problems(profile_raw)

    assert any("bot_username is required" in p for p in problems)


def test_gitlab_com_free_with_bot_user_parses(profile_raw: dict[str, Any]) -> None:
    profile_raw["gitlab"].update(tier="free", auth_mode="bot_user", bot_username="agent-bot")

    assert parse_profile(profile_raw).gitlab.bot_username == "agent-bot"


def test_self_managed_with_http_and_ca_cert_is_accepted(profile_raw: dict[str, Any]) -> None:
    profile_raw["gitlab"].update(
        offering="self-managed", host="git.internal", tier="free", api_protocol="http", ca_cert="/etc/ca.pem"
    )

    profile = parse_profile(profile_raw)

    assert profile.gitlab.api_protocol == "http"
    assert profile.gitlab.ca_cert == "/etc/ca.pem"


def test_gitlab_com_with_http_is_rejected(profile_raw: dict[str, Any]) -> None:
    profile_raw["gitlab"]["api_protocol"] = "http"

    assert any("self-managed only" in p for p in _problems(profile_raw))


def test_non_mapping_profile_is_rejected() -> None:
    with pytest.raises(ProfileError):
        parse_profile(["not", "a", "mapping"])


def _write_project(root: Path, raw: dict[str, Any], domain: str, tasks: dict[str, str]) -> ProjectPaths:
    paths = ProjectPaths(root)
    paths.agents_dir.mkdir(parents=True)
    paths.profile.write_text(yaml.safe_dump(raw), encoding="utf-8")
    paths.domain.write_text(domain, encoding="utf-8")
    paths.backlog.mkdir()
    for name, text in tasks.items():
        (paths.backlog / name).write_text(text, encoding="utf-8")
    return paths


def test_validate_project_accepts_a_complete_project(tmp_path: Path, profile_raw: dict[str, Any]) -> None:
    paths = _write_project(tmp_path, profile_raw, "# Domain\nOrders.\n", {"T-0001-first.md": VALID_TASK})

    profile, problems = validate_project(paths)

    assert problems == []
    assert profile is not None


def test_validate_project_reports_domain_todo(tmp_path: Path, profile_raw: dict[str, Any]) -> None:
    paths = _write_project(tmp_path, profile_raw, "# Domain\nTODO describe\n", {"T-0001-first.md": VALID_TASK})

    profile, problems = validate_project(paths)

    assert profile is None
    assert any(p.startswith("domain: ") and ":2: still contains TODO" in p for p in problems)


def test_validate_project_reports_invalid_backlog(tmp_path: Path, profile_raw: dict[str, Any]) -> None:
    bad = VALID_TASK.replace("status: todo", "status: wip")
    paths = _write_project(tmp_path, profile_raw, "# Domain\n", {"T-0001-first.md": bad})

    profile, problems = validate_project(paths)

    assert profile is None
    assert any(p.startswith("backlog: T-0001-first.md: status") for p in problems)


def test_validate_project_reports_missing_profile(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path)

    _, problems = validate_project(paths)

    assert any(p.startswith("profile: ") and "file not found" in p for p in problems)
