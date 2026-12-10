"""Tests for MILESTONES.md parsing and validation, and promote selection (agentkit.backlog)."""

from __future__ import annotations

import pytest

from agentkit.backlog import (
    BacklogError,
    Milestone,
    milestone_problems,
    parse_backlog,
    parse_milestones,
    select_promotions,
)

MILESTONES = """# Milestones

Intro text is ignored.

## 0.1.0: Walking skeleton
Exit criteria:
- A visitor can open the home page on staging
- The health check is green

Free text about the skeleton.

## v0.2.0: Accounts
**Exit criteria:**
* Users can sign up
- [ ] Users can log in
"""


def task_text(task_id: str, status: str = "idea", milestone: str = "") -> str:
    lines = [f"id: {task_id}", f"title: Task {task_id}", f"status: {status}", "priority: 2"]
    if milestone:
        lines.append(f"milestone: {milestone}")
    return "---\n" + "\n".join(lines) + "\n---\nBody\n"


def test_parse_milestones_reads_version_goal_criteria_and_notes() -> None:
    # Act
    parsed = parse_milestones(MILESTONES)

    # Assert
    assert parsed == (
        Milestone(
            version="0.1.0",
            goal="Walking skeleton",
            exit_criteria=("A visitor can open the home page on staging", "The health check is green"),
            notes="Free text about the skeleton.",
        ),
        Milestone(version="v0.2.0", goal="Accounts", exit_criteria=("Users can sign up", "Users can log in")),
    )
    assert parsed[1].key == "0.2.0"


def test_parse_milestones_without_exit_criteria_keeps_text_as_notes() -> None:
    parsed = parse_milestones("## 1.0.0: Launch\n\nJust text.\n")

    assert parsed == (Milestone(version="1.0.0", goal="Launch", notes="Just text."),)


def test_parse_milestones_of_empty_text_is_empty() -> None:
    assert parse_milestones("") == ()


def test_duplicate_milestone_versions_are_reported() -> None:
    text = "## 0.1.0: A\nExit criteria:\n- x\n\n## v0.1.0: B\n"

    problems = milestone_problems(text, {})

    assert problems == ["MILESTONES.md: duplicate milestone v0.1.0"]


def test_malformed_milestone_heading_is_reported() -> None:
    problems = milestone_problems("## Version one\n## 0.2: Short version\n", {})

    assert len(problems) == 2
    assert all("must be `## <version>: <goal>`" in p for p in problems)


def test_task_milestone_must_be_listed_when_milestones_file_exists() -> None:
    files = {
        "MILESTONES.md": MILESTONES,
        "T-0001-a.md": task_text("T-0001", milestone="0.1.0"),
        "T-0002-b.md": task_text("T-0002", milestone="0.2.0"),  # listed as v0.2.0: same milestone
        "T-0003-c.md": task_text("T-0003", milestone="0.9.0"),
    }

    with pytest.raises(BacklogError) as excinfo:
        parse_backlog(files)

    assert excinfo.value.problems == ["T-0003-c.md: milestone 0.9.0 is not listed in MILESTONES.md"]


def test_milestones_file_is_not_parsed_as_a_task() -> None:
    files = {"MILESTONES.md": MILESTONES, "T-0001-a.md": task_text("T-0001", milestone="0.1.0")}

    assert sorted(parse_backlog(files)) == ["T-0001"]


def test_without_milestones_file_any_milestone_is_accepted() -> None:
    assert parse_backlog({"T-0001-a.md": task_text("T-0001", milestone="7.7.7")})


def test_select_promotions_by_milestone_takes_only_idea_tasks() -> None:
    tasks = parse_backlog(
        {
            "T-0001-a.md": task_text("T-0001", "idea", "0.1.0"),
            "T-0002-b.md": task_text("T-0002", "todo", "0.1.0"),
            "T-0003-c.md": task_text("T-0003", "idea", "0.2.0"),
        }
    )

    promote, refused, unknown = select_promotions(tasks, ["v0.1.0"])

    assert [t.id for t in promote] == ["T-0001"]
    assert refused == ()
    assert unknown == ()


def test_select_promotions_refuses_named_non_idea_tasks_and_reports_unknown() -> None:
    tasks = parse_backlog({"T-0001-a.md": task_text("T-0001", "done"), "T-0002-b.md": task_text("T-0002", "idea")})

    promote, refused, unknown = select_promotions(tasks, ["T-0001", "T-0002", "T-0002", "T-0099", "3.0.0"])

    assert [t.id for t in promote] == ["T-0002"]
    assert [t.id for t in refused] == ["T-0001"]
    assert unknown == ("T-0099", "3.0.0")
