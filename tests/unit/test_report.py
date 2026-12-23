"""Tests for agentkit.report (states, Markdown, Discord message), pure functions over data."""

from __future__ import annotations

from datetime import UTC, datetime

from agentkit import db
from agentkit.backlog import Milestone, Status, Task
from agentkit.notify import EMBED_TOTAL_MAX, discord_payload, route
from agentkit.profile import Severity
from agentkit.report import (
    EnvStatus,
    MilestoneReport,
    ReleaseStatus,
    TaskEntry,
    TaskState,
    chat_message,
    compact_checklist,
    deployment_status,
    milestone_sort_key,
    render_report,
    task_state,
)
from agentkit.specparse import CriterionResult, Result

NOW = "2026-12-10T08:00:00Z"
MILESTONE = Milestone(version="0.1.0", goal="Walking skeleton", exit_criteria=("Home page on staging",))


def task(task_id: str, status: Status = Status.TODO, title: str = "") -> Task:
    return Task(id=task_id, title=title or f"Task {task_id}", status=status, priority=1, milestone="0.1.0")


def row(task_id: str, step: str, **kwargs: object) -> db.TaskRow:
    return db.TaskRow(id=task_id, step=step, created_at=NOW, updated_at=NOW, **kwargs)  # type: ignore[arg-type]


def sample_report() -> MilestoneReport:
    done = TaskEntry(
        task("T-0001", Status.DONE, "Greeting | hello"),
        TaskState("done"),
        qa_round=1,
        gate="success",
        criteria=(
            CriterionResult("AC-1", "Greets the visitor", Result.PASS),
            CriterionResult("AC-2", "Shows the name", Result.UNKNOWN),
        ),
        deployment_hints=("set secret `smtp_password` for staging",),
    )
    review = TaskEntry(
        task("T-0002"),
        TaskState("in review", "https://gl/mr/2"),
        qa_round=0,
        gate="success",
        criteria=(CriterionResult("AC-1", "Lists items", Result.FAIL),),
    )
    blocked = TaskEntry(task("T-0003"), TaskState("blocked", "Which colour?"), qa_round=0)
    idea = TaskEntry(task("T-0004", Status.IDEA), TaskState("idea", "not approved"))
    release = ReleaseStatus(
        "0.1.0",
        "awaiting_production",
        "https://gl/mr/9",
        environments=(
            EnvStatus("staging", "success at 2026-12-09"),
            EnvStatus("production", "not deployed", needs_approval=True),
        ),
    )
    return MilestoneReport(MILESTONE, (done, review, blocked, idea), release)


def test_task_state_from_backlog_status_and_pipeline_row() -> None:
    assert task_state(task("T-0001", Status.DONE), None) == TaskState("done")
    assert task_state(task("T-0001"), row("T-0001", "merged")) == TaskState("done")
    assert task_state(task("T-0001", Status.DROPPED), row("T-0001", "review")) == TaskState("dropped")
    assert task_state(task("T-0001"), row("T-0001", "review", mr_url="u")) == TaskState("in review", "u")
    assert task_state(task("T-0001"), row("T-0001", "needs_human", blocked_reason="why\n?")) == TaskState(
        "needs human", "why ?"
    )
    assert task_state(task("T-0001"), row("T-0001", "testing")) == TaskState("in progress", "at testing")
    assert task_state(task("T-0001"), None) == TaskState("todo", "not started")
    assert task_state(task("T-0001", Status.IDEA), None) == TaskState("idea", "not approved")


def test_deployment_status_uses_the_last_row_of_the_version() -> None:
    rows = [
        db.DeploymentRow("0.1.0", "staging", "started", "t1"),
        db.DeploymentRow("0.1.0", "staging", "success", "t2"),
        db.DeploymentRow("0.0.9", "production", "success", "t0"),
    ]

    assert deployment_status(rows, "0.1.0", "staging") == "success at t2"
    assert deployment_status(rows, "0.1.0", "production") == "not deployed"
    assert deployment_status(rows[:1], "0.1.0", "staging") == "run started at t1 (no result yet)"


def test_milestones_sort_by_version_then_text_then_none() -> None:
    keys = ["0.10.0", "", "next", "0.2.0", "1.0.0-rc.1"]

    assert sorted(keys, key=milestone_sort_key) == ["0.2.0", "0.10.0", "1.0.0-rc.1", "next", ""]


def test_render_report_contains_table_criteria_release_and_checklist() -> None:
    text = render_report([sample_report()], "demo", NOW)

    assert text.startswith("# Milestone report: demo\n")
    assert "## 0.1.0: Walking skeleton" in text
    assert "Exit criteria:\n- Home page on staging" in text
    assert "Progress: 1/4 done · 1 in review · 1 blocked · 1 idea" in text
    assert "| T-0001 | Greeting \\| hello | done | 1 | success |" in text
    assert "| T-0002 | Task T-0002 | in review: https://gl/mr/2 | 0 | success |" in text
    assert "| T-0004 | Task T-0004 | idea: not approved | - | - |" in text
    assert "- AC-1 **PASS**: Greets the visitor" in text
    assert "- AC-2 **unknown**: Shows the name" in text
    assert "- AC-1 **FAIL**: Lists items" in text  # in-review task shows its QA state too
    assert "- Release 0.1.0: awaiting_production · MR https://gl/mr/9" in text
    assert "- production: not deployed · approval missing: `agentctl approve-production 0.1.0`" in text
    checklist = text.split("### Check on staging before approving production", 1)[1]
    assert "- [ ] AC-1: Greets the visitor" in checklist
    assert "- [ ] AC-2: Shows the name" in checklist
    assert "Lists items" not in checklist  # only done tasks are on the staging checklist
    assert "- T-0001: set secret `smtp_password` for staging" in checklist


def test_render_report_without_release_or_done_tasks() -> None:
    report = MilestoneReport(MILESTONE, (TaskEntry(task("T-0005"), TaskState("todo", "not started")),))

    text = render_report([report], "demo", NOW)

    assert "No done tasks yet." in text
    assert "### Release" not in text


def test_compact_checklist_is_cut_with_a_pointer() -> None:
    entry = TaskEntry(
        task("T-0001", Status.DONE),
        TaskState("done"),
        criteria=tuple(CriterionResult(f"AC-{n}", "x" * 50, Result.PASS) for n in range(1, 40)),
    )
    report = MilestoneReport(MILESTONE, (entry,))

    text = compact_checklist(report, limit=400)

    assert len(text) <= 400
    assert "more" in text
    assert text.endswith("Full list: `agentctl report 0.1.0`")


def test_chat_message_has_counts_stuck_items_and_fits_embed_limits() -> None:
    reports = [sample_report()] * 40

    message = chat_message(reports, "demo")
    payload = discord_payload(route(message, Severity.LOW, "demo", datetime(2026, 12, 10, tzinfo=UTC)), "")

    embed = payload["embeds"][0]
    assert embed["fields"][0]["name"] == "0.1.0: Walking skeleton"
    assert "1/4 done" in embed["fields"][0]["value"]
    assert "T-0003 blocked: Which colour?" in embed["fields"][0]["value"]
    assert "`agentctl report 0.1.0`" in embed["fields"][0]["value"]
    assert len(embed["fields"]) <= 25
    size = len(embed["title"]) + len(embed["description"]) + len(embed["footer"]["text"])
    assert size + sum(len(f["name"]) + len(f["value"]) for f in embed["fields"]) <= EMBED_TOTAL_MAX
