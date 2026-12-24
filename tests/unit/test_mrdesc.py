"""Short MR descriptions (`workflow.mr_description: summary | goal`)."""

from __future__ import annotations

import pytest

from agentkit.mrdesc import SpecReader, short_task_mr_description, story_goal, story_summary

GOAL = "Users see a greeting. It uses their name."


def _story(summary: str = '"Adds a greeting."', goal: str = GOAL, title: str = "Greeting") -> str:
    front = f"---\ntask: T-0001\nsummary: {summary}\nareas: [core]\n---\n\n"
    return f"{front}# Story: {title}\n\n## Goal\n{goal}\n\n## User\nEveryone.\n"


def _reader(**files: str) -> SpecReader:
    return {name.replace("_", "-") + ".md": text for name, text in files.items()}.get


def test_summary_level_is_one_line() -> None:
    text = short_task_mr_description("summary", _reader(story=_story(), acceptance="AC-1"), "T-0001", "Title")

    assert text == "Adds a greeting.\n"


def test_goal_level_is_the_goal_section_only() -> None:
    text = short_task_mr_description("goal", _reader(story=_story(), qa_report="PASS"), "T-0001", "Title")

    assert text == f"## Goal\n\n{GOAL}\n"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('"Adds login: with SSO"', "Adds login: with SSO"),
        ("Adds login: with SSO", "Adds login: with SSO"),
        (r'"Renames \"Save\" to Send"', 'Renames "Save" to Send'),
        ("'It''s faster'", "It's faster"),
        ('"<one sentence: what this change does>"', ""),
        ('""', ""),
        ("", ""),
    ],
)
def test_story_summary_reads_the_front_matter_line(raw: str, expected: str) -> None:
    assert story_summary(_story(raw)) == expected


def test_summary_outside_the_front_matter_is_ignored() -> None:
    assert story_summary("# Story\n\nsummary: no\n") == ""


def test_goal_is_found_by_its_exact_heading() -> None:
    assert story_goal(_story(title="Goal tracking", goal="First.\n\n### Detail\nMore.")) == (
        "First.\n\n### Detail\nMore."
    )


@pytest.mark.parametrize(
    ("level", "story", "expected"),
    [
        ("summary", _story(summary=""), "Users see a greeting.\n"),
        ("summary", _story(summary="", goal=""), "Title\n"),
        ("goal", _story(goal=""), "Adds a greeting.\n"),
        ("goal", _story(summary="", goal=""), "Title\n"),
        ("goal", "", "Title\n"),
    ],
)
def test_missing_parts_fall_back(level: str, story: str, expected: str) -> None:
    assert level in ("summary", "goal")
    text = short_task_mr_description(
        "goal" if level == "goal" else "summary", _reader(story=story), "T-0001", "Title"
    )

    assert text == expected


def test_warnings_are_one_line_each() -> None:
    read = _reader(story=_story(), infra_notes="Set `KEY`.", infra_request="Needs KEY")

    text = short_task_mr_description("summary", read, "T-0001", "Title", ["a", "b", "c", "d", "e"])

    assert text.strip().split("\n\n") == [
        "Adds a greeting.",
        "⚠️ Build/test configuration changed: check `a`, `b`, `c` and 2 more before trusting the gate result.",
        "⚠️ Deployment changes: read `specs/T-0001/infra-notes.md` before merging (secrets, provisioning).",
    ]


def test_deferred_deployment_changes_are_named_without_infra_notes() -> None:
    read = _reader(story=_story(), infra_request="Needs KEY")

    text = short_task_mr_description("goal", read, "T-0001", "Title")

    assert text.endswith("\n\nDeployment changes deferred: see `specs/T-0001/infra-request.md`.\n")
