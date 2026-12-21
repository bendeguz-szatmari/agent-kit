"""Design material: tasks list files under design/, which must exist on the default branch."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from harness import Project, git, task_md

from agentkit import EXIT_CONFIG

pytestmark = pytest.mark.e2e

DESIGN_TASK = task_md("T-0001", "Signup form").replace(
    "priority: 1", "priority: 1\ndesign: [design/shared/, design/T-0001/form.html]"
)


def test_missing_design_path_stops_the_run_until_the_human_adds_it(make_project: Callable[..., Project]) -> None:
    # Arrange: the task lists design files that are not on the default branch yet
    project = make_project({"T-0001-signup.md": task_md("T-0001", "Signup form", status="idea")})
    project.commit_on_main({"backlog/T-0001-signup.md": DESIGN_TASK}, "T-0001: link the design")

    # Act / Assert: invalid backlog, no agent runs
    assert project.run() == EXIT_CONFIG
    assert project.agents.roles() == []

    # Act: the human commits the design material
    project.commit_on_main(
        {"design/shared/tokens.css": ":root { --accent: #0a7; }\n", "design/T-0001/form.html": "<form></form>\n"},
        "design for T-0001",
    )

    # Assert: the task starts
    assert project.run() == 0
    assert project.agents.roles()[0] == "po"


def test_branch_that_changes_design_material_is_not_pushed(make_project: Callable[..., Project]) -> None:
    # Arrange: the developer edits the mockup it was asked to build against
    project = make_project({"T-0001-signup.md": task_md("T-0001", "Signup form", status="idea")})
    project.commit_on_main(
        {
            "design/shared/tokens.css": ":root { --accent: #0a7; }\n",
            "design/T-0001/form.html": "<form></form>\n",
            "backlog/T-0001-signup.md": DESIGN_TASK,
        },
        "T-0001 with its design",
    )
    project.agents.developer.append("edit_design")

    # Act
    assert project.run() == 0

    # Assert: handed to the human, nothing pushed
    row = project.task("T-0001")
    assert row.step == "needs_human"
    assert "design/T-0001/form.html" in row.blocked_reason
    assert git("ls-remote", "--heads", str(project.origin), "feat/T-0001", cwd=project.tmp) == ""


def test_agents_are_told_about_the_design_material(make_project: Callable[..., Project]) -> None:
    # Arrange
    project = make_project({"T-0001-signup.md": task_md("T-0001", "Signup form", status="idea")})
    project.commit_on_main(
        {
            "design/README.md": "# Design\nUse the tokens in shared/.\n",
            "design/shared/tokens.css": ":root { --accent: #0a7; }\n",
            "design/T-0001/form.html": "<form></form>\n",
            "backlog/T-0001-signup.md": DESIGN_TASK,
        },
        "T-0001 with its design",
    )

    # Act
    assert project.run() == 0

    # Assert: every task-bound role gets the paths, the shared rules and the precedence
    prompts = {c.role: c.prompt for c in project.agents.calls if c.task == "T-0001"}
    for role in ("architect", "developer", "qa"):
        assert "design/shared, design/T-0001/form.html" in prompts[role]
        assert "design/README.md holds the shared design rules" in prompts[role]
        assert "never copy their code" in prompts[role]

    # Assert: the MR puts the design material next to QA's screenshots
    (created,) = project.forge.created
    assert "## Design check" in created["description"]
    assert "[design/T-0001/form.html](" in created["description"]
    assert "[specs/T-0001/screenshots/AC-1-form.png](" in created["description"]
