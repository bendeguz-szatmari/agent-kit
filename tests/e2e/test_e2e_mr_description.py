"""`workflow.mr_description`: how much of the specs a task MR shows."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from harness import Project, task_md

from agentkit.profile import Profile

pytestmark = pytest.mark.e2e

BACKLOG = {"T-0001-greeting.md": task_md("T-0001", "Greeting")}


def _description(project: Project, level: str) -> str:
    raw = project.profile.model_dump(mode="json", exclude_none=True)
    raw["workflow"]["mr_description"] = level
    project.profile = Profile.model_validate(raw)
    assert project.run() == 0
    (created,) = project.forge.created
    assert created["title"] == "T-0001: Greeting"
    assert created["reviewer"] == "alice"
    return str(created["description"])


def test_summary_level(make_project: Callable[..., Project]) -> None:
    assert _description(make_project(BACKLOG), "summary") == "Adds a greeting: hello.\n"


def test_goal_level(make_project: Callable[..., Project]) -> None:
    assert _description(make_project(BACKLOG), "goal") == "## Goal\n\nUsers are greeted by name.\n"


def test_full_level(make_project: Callable[..., Project]) -> None:
    text = _description(make_project(BACKLOG), "full")

    assert "## Story" in text and "## QA report" in text and "## Test gate" in text
    assert "Adds a greeting: hello." not in text  # front matter stays out


def test_short_level_keeps_the_build_config_warning(make_project: Callable[..., Project]) -> None:
    project = make_project(BACKLOG)
    project.agents.developer.append("build_config")

    text = _description(project, "summary")

    assert text.startswith("Adds a greeting: hello.\n\n⚠️ Build/test configuration changed: check ")
    assert "`package.json`" in text


def test_the_repository_guidelines_decide_title_and_text(make_project: Callable[..., Project]) -> None:
    project = make_project(BACKLOG)
    project.agents.developer.append("mr_text")

    assert project.run() == 0

    (created,) = project.forge.created
    assert created["title"] == "feat(core): greet users"
    assert created["description"] == "## Why\n\nGreeting.\n\n\\/merge\n\nTask: T-0001\n"
    assert created["reviewer"] == "alice"


def test_the_text_survives_a_fix_round(make_project: Callable[..., Project]) -> None:
    project = make_project(BACKLOG)
    project.agents.developer.append("mr_text")
    project.agents.qa.append("FAIL")

    assert project.run() == 0

    assert project.agents.roles().count("developer") == 2
    (created,) = project.forge.created
    assert created["title"] == "feat(core): greet users"
