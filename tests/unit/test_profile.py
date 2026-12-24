"""Tests for agentkit.profile."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest
import yaml

from agentkit.paths import ProjectPaths
from agentkit.profile import (
    DeployDisabledError,
    Forge,
    Offering,
    ProfileError,
    design_size_warning,
    find_todos,
    parse_profile,
    validate_project,
)

VALID_TASK = "---\nid: T-0001\ntitle: First\nstatus: todo\npriority: 1\n---\nBody\n"


def _problems(raw: dict[str, Any]) -> list[str]:
    with pytest.raises(ProfileError) as excinfo:
        parse_profile(raw)
    return excinfo.value.problems


def test_valid_profile_parses(profile_raw: dict[str, Any]) -> None:
    profile = parse_profile(profile_raw)

    assert profile.forge is Forge.GITLAB
    assert profile.gitlab is not None and profile.gitlab.offering is Offering.COM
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

    gitlab = parse_profile(profile_raw).gitlab
    assert gitlab is not None and gitlab.bot_username == "agent-bot"


def test_self_managed_with_http_and_ca_cert_is_accepted(profile_raw: dict[str, Any]) -> None:
    profile_raw["gitlab"].update(
        offering="self-managed", host="git.internal", tier="free", api_protocol="http", ca_cert="/etc/ca.pem"
    )

    profile = parse_profile(profile_raw)

    assert profile.gitlab is not None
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


def test_validate_project_reports_missing_design_path(tmp_path: Path, profile_raw: dict[str, Any]) -> None:
    task = VALID_TASK.replace("status: todo", "status: todo\ndesign: [design/T-0001/, design/shared/form.html]")
    paths = _write_project(tmp_path, profile_raw, "# Domain\n", {"T-0001-first.md": task})
    (tmp_path / "design" / "T-0001").mkdir(parents=True)

    profile, problems = validate_project(paths)

    assert profile is None
    assert problems == ["backlog: T-0001-first.md: design path design/shared/form.html does not exist"]


def test_design_size_warning_only_above_the_limit(tmp_path: Path) -> None:
    assert design_size_warning(tmp_path) == ""
    (tmp_path / "design").mkdir()
    (tmp_path / "design" / "big.png").write_bytes(b"x" * 2048)

    assert design_size_warning(tmp_path, limit=4096) == ""
    assert "design/ holds" in design_size_warning(tmp_path, limit=1024)


def test_validate_project_reports_missing_profile(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path)

    _, problems = validate_project(paths)

    assert any(p.startswith("profile: ") and "file not found" in p for p in problems)


GITHUB = {"repository": "acme/shop", "bot_username": "acme-agent", "human_reviewer": "alice"}


def _github(profile_raw: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    del profile_raw["gitlab"]
    return {**profile_raw, "forge": "github", "github": {**GITHUB, **overrides}}


def test_forge_must_be_named(profile_raw: dict[str, Any]) -> None:
    del profile_raw["forge"]

    assert _problems(profile_raw) == ["forge: required since GitHub support; add `forge: gitlab` to the profile"]


def test_forge_must_be_gitlab_or_github(profile_raw: dict[str, Any]) -> None:
    profile_raw["forge"] = "bitbucket"

    assert any(p.startswith("forge:") for p in _problems(profile_raw))


def test_github_profile_parses_with_defaults(profile_raw: dict[str, Any]) -> None:
    profile = parse_profile(_github(profile_raw))

    assert profile.forge is Forge.GITHUB
    assert profile.gitlab is None
    assert profile.github is not None
    assert (profile.github.host, profile.github.token_env) == ("github.com", "GITHUB_TOKEN")


def test_forge_section_must_match(profile_raw: dict[str, Any]) -> None:
    profile_raw["forge"] = "github"

    assert any("the github section is required" in p for p in _problems(profile_raw))


def test_section_of_the_other_forge_is_rejected(profile_raw: dict[str, Any]) -> None:
    raw = _github(copy.deepcopy(profile_raw))
    raw["gitlab"] = profile_raw["gitlab"]

    assert any("forge is github: remove the gitlab section" in p for p in _problems(raw))


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"repository": "shop"}, "repository must be owner/name"),
        ({"repository": "acme/shop/x"}, "repository must be owner/name"),
        ({"host": "https://github.com"}, "host must be a host name"),
        ({"ca_cert": "/etc/ca.pem"}, "ca_cert is for GitHub Enterprise Server only"),
        ({"bot_username": "Alice"}, "bot_username must be a dedicated agent account"),
    ],
)
def test_github_section_rules(profile_raw: dict[str, Any], overrides: dict[str, Any], message: str) -> None:
    assert any(message in p for p in _problems(_github(profile_raw, **overrides)))


def test_github_enterprise_server_accepts_ca_cert(profile_raw: dict[str, Any]) -> None:
    profile = parse_profile(_github(profile_raw, host="github.example.com", ca_cert="/etc/ca.pem"))

    assert profile.github is not None and profile.github.ca_cert == "/etc/ca.pem"


def test_profile_without_build_and_deploy_is_valid(profile_raw: dict[str, Any]) -> None:
    del profile_raw["build"], profile_raw["deploy"]

    profile = parse_profile(profile_raw)

    assert not profile.deploy_enabled
    assert profile.playbook_dir is None
    with pytest.raises(DeployDisabledError, match="deploy is off"):
        _ = profile.deploy_section


@pytest.mark.parametrize("section", ["build", "deploy"])
def test_build_and_deploy_go_together(profile_raw: dict[str, Any], section: str) -> None:
    del profile_raw[section]

    problems = _problems(profile_raw)

    assert any("build and deploy go together" in p for p in problems)


def test_open_infra_tasks_are_refused_without_deploy(tmp_path: Path, profile_raw: dict[str, Any]) -> None:
    del profile_raw["build"], profile_raw["deploy"]
    agents = tmp_path / ".agents"
    agents.mkdir()
    (agents / "profile.yaml").write_text(yaml.safe_dump(profile_raw), encoding="utf-8")
    (agents / "domain.md").write_text("# Domain\n\nA real domain.\n", encoding="utf-8")
    backlog = tmp_path / "backlog"
    backlog.mkdir()
    (backlog / "T-0001-servers.md").write_text(
        VALID_TASK.replace("status: todo", "type: infra\nstatus: todo"), encoding="utf-8"
    )

    profile, problems = validate_project(ProjectPaths(tmp_path))

    assert profile is None
    assert any("type infra needs deploy" in p for p in problems), problems


def test_admin_repo_profile_is_valid_without_deploy(profile_raw: dict[str, Any]) -> None:
    del profile_raw["build"], profile_raw["deploy"]
    profile_raw["admin_repo"] = {"code_remote_url": "git@gitlab.com:me/app.git", "default_branch": "trunk"}

    profile = parse_profile(profile_raw)

    assert profile.admin_mode
    assert profile.admin_default_branch == "trunk"
    assert profile.default_branch == "main"


def test_admin_repo_with_deploy_is_valid(profile_raw: dict[str, Any]) -> None:
    profile_raw["admin_repo"] = {"code_remote_url": "git@gitlab.com:me/app.git"}

    profile = parse_profile(profile_raw)

    assert profile.admin_mode
    assert profile.deploy_enabled


@pytest.mark.parametrize("url", ["", "--upload-pack=evil", "not a url", "relative/path"])
def test_admin_repo_needs_a_git_url(profile_raw: dict[str, Any], url: str) -> None:
    del profile_raw["build"], profile_raw["deploy"]
    profile_raw["admin_repo"] = {"code_remote_url": url}

    assert any("code_remote_url must be a git URL" in p for p in _problems(profile_raw))


def test_mr_description_defaults_to_full(profile_raw: dict[str, Any]) -> None:
    assert parse_profile(profile_raw).workflow.mr_description == "full"


@pytest.mark.parametrize("level", ["summary", "goal", "full"])
def test_mr_description_levels_parse(profile_raw: dict[str, Any], level: str) -> None:
    profile_raw["workflow"] = {"mr_description": level}

    assert parse_profile(profile_raw).workflow.mr_description == level


def test_unknown_mr_description_level_is_rejected(profile_raw: dict[str, Any]) -> None:
    profile_raw["workflow"] = {"mr_description": "short"}

    assert any(p.startswith("workflow.mr_description") for p in _problems(profile_raw))
