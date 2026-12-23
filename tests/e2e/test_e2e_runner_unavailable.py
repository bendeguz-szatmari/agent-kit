"""A gate that cannot run (the runner's Docker is down) holds the task instead of spending a QA round."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from harness import Project, discord, task_md

from agentkit import runnerexec

pytestmark = pytest.mark.e2e


def test_gate_waits_for_the_runner_and_notifies_once(
    make_project: Callable[..., Project], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Arrange: the runner's Docker does not answer
    project = make_project({"T-0001-signup.md": task_md("T-0001", "Signup form")})
    monkeypatch.setattr(runnerexec, "docker_problem", lambda env: "docker unreachable at /run/user/1/docker.sock")

    # Act: two runs while it is down
    assert project.run() == 0
    assert project.run() == 0

    # Assert: still gating, no extra round, no gate report blaming the code, one alert
    row = project.task("T-0001")
    assert row.step == "gating"
    assert row.gate_result == ""
    assert project.agents.roles().count("developer") == 1
    alerts = project.sent("runner is unavailable")
    assert len(alerts) == 1
    assert "docker unreachable at /run/user/1/docker.sock" in discord(alerts[0])["embeds"][0]["description"]

    # Act: Docker is back
    monkeypatch.setattr(runnerexec, "docker_problem", lambda env: "")
    assert project.run() == 0

    # Assert: the gate passed and the MR is open
    row = project.task("T-0001")
    assert row.gate_result == "success"
    assert row.mr_url
