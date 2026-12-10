"""Tests for agentkit.specparse (acceptance criteria, QA results, infra notes)."""

from __future__ import annotations

from pathlib import Path

from agentkit.specparse import (
    Criterion,
    Result,
    Verdict,
    deployment_hints,
    parse_acceptance,
    qa_results,
    read_verdict,
)

KIT = Path(__file__).resolve().parents[2]

ACCEPTANCE = """# Acceptance criteria: T-0001 Greeting

Every criterion has a stable ID (AC-1, AC-2, ...), is written as Given/When/Then.

## AC-1: Greeting on the home page
- **Given** a visitor
- **When** they open /
- **Then** they see "Hello"

## AC-2:
- **Given** a logged-in user
- **When** they open /
- **Then** they see their name

## AC-1: duplicate heading is ignored
"""

QA_TABLE = """PASS
# QA report: T-0001 Greeting

## Results per criterion
| Criterion | Result | Test(s) | Evidence |
|---|---|---|---|
| AC-1 | pass | `AC-1: greets` | screenshot |
| **AC-2** | checked manually | - | looked at it |
"""


def test_parse_acceptance_reads_template_style_headings() -> None:
    criteria = parse_acceptance(ACCEPTANCE)

    assert criteria == (
        Criterion("AC-1", "Greeting on the home page"),
        Criterion("AC-2", "Given a logged-in user When they open / Then they see their name"),
    )


def test_parse_acceptance_reads_bullets_numbers_and_tables() -> None:
    text = (
        "- AC-1: bullet criterion\n"
        "- **AC-2** bold criterion\n"
        "3) AC-3. numbered criterion\n"
        "| AC-4 | table criterion | extra |\n"
        "Nothing about AC-9 here\n"
    )

    criteria = parse_acceptance(text)

    assert [(c.id, c.text) for c in criteria] == [
        ("AC-1", "bullet criterion"),
        ("AC-2", "bold criterion"),
        ("AC-3", "numbered criterion"),
        ("AC-4", "table criterion · extra"),
    ]


def test_parse_acceptance_of_missing_file_is_empty() -> None:
    assert parse_acceptance(None) == ()


def test_parse_acceptance_of_the_kit_template_finds_two_criteria() -> None:
    template = (KIT / "templates" / "specs" / "acceptance.md").read_text(encoding="utf-8")

    assert [c.id for c in parse_acceptance(template)] == ["AC-1", "AC-2"]


def test_qa_results_from_table_rows() -> None:
    results = qa_results(parse_acceptance(ACCEPTANCE), QA_TABLE)

    assert [(r.id, r.result) for r in results] == [("AC-1", Result.PASS), ("AC-2", Result.PASS)]


def test_qa_results_from_lines_and_failure_headings() -> None:
    criteria = (Criterion("AC-1", "a"), Criterion("AC-2", "b"), Criterion("AC-3", "c"), Criterion("AC-10", "d"))
    report = (
        "FAIL\n\n- AC-1: passed\n- AC-10 ✗ failed\n\n## Failures\n### AC-2: wrong colour\nSteps...\n\n## Notes\n"
    )

    results = qa_results(criteria, report)

    assert [(r.id, r.result) for r in results] == [
        ("AC-1", Result.PASS),
        ("AC-2", Result.FAIL),
        ("AC-3", Result.UNKNOWN),
        ("AC-10", Result.FAIL),
    ]


def test_qa_results_ambiguous_cell_is_unknown_and_pass_verdict_is_marked_not_itemised() -> None:
    criteria = (Criterion("AC-1", "a"), Criterion("AC-2", "b"))
    report = "FAIL\n| AC-1 | pass/fail | | |\n"

    assert [r.result for r in qa_results(criteria, report)] == [Result.UNKNOWN, Result.UNKNOWN]
    assert [r.result for r in qa_results(criteria, "PASS\nall good\n")] == [Result.PASS_BY_VERDICT] * 2


def test_qa_results_without_report_are_unknown() -> None:
    assert [r.result for r in qa_results((Criterion("AC-1", "a"),), None)] == [Result.UNKNOWN]


def test_read_verdict() -> None:
    assert read_verdict("\n PASS\n") is Verdict.PASS
    assert read_verdict("FAIL: AC-2") is Verdict.FAIL
    assert read_verdict("") is Verdict.MISSING
    assert read_verdict(None) is Verdict.MISSING


def test_deployment_hints_lists_secrets_and_provisioning() -> None:
    notes = """# Infra notes: T-0003

## What changed
Added a worker service.

## Secrets you must set
| Environment | Name | Description | Command |
|---|---|---|---|
| staging | `smtp_password` | mail | `agentctl secrets set staging smtp_password` |

## Provisioning
yes, staging and production: run `agentctl provision staging`.
"""

    hints = deployment_hints(notes)

    assert hints == (
        "set secret `smtp_password` for staging: `agentctl secrets set staging smtp_password`",
        "provisioning: yes, staging and production: run agentctl provision staging.",
    )


def test_deployment_hints_none_and_fallback() -> None:
    assert deployment_hints(None) == ()
    assert deployment_hints("# Infra notes\n\nSomething changed.\n") == (
        "deployment code changed (see infra-notes.md)",
    )
