"""The pipeline on a GitHub profile: same flow, GitHub links and wording."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from harness import Project, task_md

pytestmark = pytest.mark.e2e

BACKLOG = {"T-0001-greeting.md": task_md("T-0001", "Greeting")}
WEB = "https://github.com/group/demo"


def test_task_reaches_review_with_github_links(make_project: Callable[..., Project]) -> None:
    project = make_project(BACKLOG, forge="github")
    project.agents.qa.extend(["PASS"])
    project.agents.developer.extend(["ok"])

    assert project.run() == 0

    assert project.task("T-0001").step == "review"
    (created,) = project.forge.created
    assert (created["source"], created["reviewer"]) == ("feat/T-0001", "alice")
    assert f"{WEB}/blob/main/backlog/T-0001-greeting.md" in created["description"]


def test_closed_pr_notification_uses_github_words(make_project: Callable[..., Project]) -> None:
    project = make_project(BACKLOG, forge="github")
    project.agents.qa.extend(["PASS"])
    project.agents.developer.extend(["ok"])
    assert project.run() == 0

    project.forge.set_state(1, "closed")
    assert project.run() == 0

    (closed,) = project.sent("PR closed without merge")
    assert closed.target
