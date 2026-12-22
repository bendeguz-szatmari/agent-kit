"""Deploy off (no build/deploy sections): tasks end at the merged MR, no release, no infra, no deploy commands."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from harness import Project, task_md

from agentkit import EXIT_CONFIG, cli, db
from agentkit.taskflow import NO_DEPLOY_HINT

pytestmark = pytest.mark.e2e

VERSION = "0.1.0"
BACKLOG = {"T-0001-greeting.md": task_md("T-0001", "Greeting", milestone=VERSION)}


def test_task_ends_at_the_merged_mr_without_a_release(make_project: Callable[..., Project]) -> None:
    project = make_project(BACKLOG, deploy=False)

    assert project.run() == 0

    assert project.agents.roles() == ["po", "architect", "developer", "qa"]
    architect = project.agents.calls[1]
    assert NO_DEPLOY_HINT in architect.prompt
    assert project.task("T-0001").step == "review"

    merge_sha = project.merge_into_main("feat/T-0001")
    project.forge.set_state(1, "merged", merge_sha)
    assert project.run() == 0
    assert project.run() == 0

    # The milestone is complete, but deploy is off: no release MR, no release row.
    assert project.task("T-0001").step == "merged"
    assert "status: done" in project.read_main("backlog/T-0001-greeting.md")
    assert db.list_releases(project.ctx().conn) == []
    assert len(project.forge.created) == 1
    assert "release_manager" not in project.agents.roles()


@pytest.mark.parametrize("command", [["release", "tag", VERSION], ["artifacts"], ["secrets", "list", "staging"]])
def test_deploy_commands_are_refused(
    make_project: Callable[..., Project], capsys: pytest.CaptureFixture[str], command: list[str]
) -> None:
    project = make_project(BACKLOG, deploy=False)

    code = cli.main(["--project", str(project.root), *command])

    assert code == EXIT_CONFIG
    assert "deploy is off in the profile" in capsys.readouterr().err


def test_open_infra_task_is_a_backlog_problem(make_project: Callable[..., Project]) -> None:
    infra = task_md("T-0002", "Servers").replace("type: feature", "type: infra")
    project = make_project(BACKLOG, deploy=False)
    project.commit_on_main({"backlog/T-0002-servers.md": infra}, "add infra task")

    assert project.run() == EXIT_CONFIG
