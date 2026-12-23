"""Deploy is on, but the infra bootstrap has not been merged yet: playbook_dir does not exist."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from harness import Project, task_md

pytestmark = pytest.mark.e2e

FEATURE = {"T-0001-greeting.md": task_md("T-0001", "Greeting")}


def test_feature_task_defers_its_infra_request(make_project: Callable[..., Project]) -> None:
    project = make_project(FEATURE, deploy_code=False)
    project.agents.architect.append("infra_request")

    assert project.run() == 0

    assert project.agents.roles() == ["po", "architect", "developer", "qa"]
    assert project.task("T-0001").step == "review"
    (created,) = project.forge.created
    assert "## Deployment changes deferred" in created["description"]
    assert "GREETING_TOKEN" in created["description"]
    assert "agentctl infra-bootstrap" in created["description"]


def test_feature_task_with_deploy_code_runs_infra(make_project: Callable[..., Project]) -> None:
    project = make_project(FEATURE)
    project.agents.architect.append("infra_request")

    project.run()

    assert "infra" in project.agents.roles()
    assert "Deployment changes deferred" not in "".join(c["description"] for c in project.forge.created)


def test_infra_task_stops_before_the_architect(make_project: Callable[..., Project]) -> None:
    infra = task_md("T-0002", "Servers").replace("type: feature", "type: infra")
    project = make_project({"T-0002-servers.md": infra}, deploy_code=False)

    assert project.run() == 0

    assert project.agents.roles() == ["po"]
    row = project.task("T-0002")
    assert row.step == "needs_human"
    assert "deployment code (deploy/ansible/) does not exist yet" in row.blocked_reason
    (alert,) = project.sent("needs human")
    assert "agentctl infra-bootstrap" in str(alert)
    assert "agentctl retry T-0002" in str(alert)
