"""Milestone progress report: what is done, what to test on staging (pure data and rendering, no LLM).

reportcollect.py gathers the data (backlog, SQLite, spec files); this module only decides states and renders
Markdown for `agentctl report`, the release MR and a compact chat message (Discord or Slack).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from agentkit import db
from agentkit.backlog import Milestone, Status, Task
from agentkit.notify import Message
from agentkit.specparse import CriterionResult, Result
from agentkit.versioncmp import VersionError, version_key

NO_MILESTONE = Milestone(version="", goal="Tasks without a milestone")
STATE_ORDER = ("done", "in review", "in progress", "blocked", "needs human", "todo", "idea", "dropped")
RESULT_MARK = {
    Result.PASS: "PASS",
    Result.PASS_BY_VERDICT: "PASS (not itemised by QA)",
    Result.FAIL: "FAIL",
    Result.UNKNOWN: "unknown",
}
STUCK_STATES = ("blocked", "needs human")
REASON_MAX = 160
CHAT_CHECKLIST_MAX = 2500
CHAT_FIELD_MAX = 1000


@dataclass(frozen=True)
class TaskState:
    label: str
    detail: str = ""

    def text(self) -> str:
        return f"{self.label}: {self.detail}" if self.detail else self.label


@dataclass(frozen=True)
class TaskEntry:
    task: Task
    state: TaskState
    qa_round: int | None = None
    gate: str = ""
    criteria: tuple[CriterionResult, ...] = ()
    deployment_hints: tuple[str, ...] = ()


@dataclass(frozen=True)
class EnvStatus:
    environment: str
    deployed: str
    needs_approval: bool = False
    approved: bool = False


@dataclass(frozen=True)
class ReleaseStatus:
    version: str
    step: str = ""
    mr_url: str = ""
    failed_reason: str = ""
    environments: tuple[EnvStatus, ...] = ()


@dataclass(frozen=True)
class MilestoneReport:
    milestone: Milestone
    tasks: tuple[TaskEntry, ...]
    release: ReleaseStatus | None = None
    listed: bool = True

    @property
    def done(self) -> tuple[TaskEntry, ...]:
        return tuple(e for e in self.tasks if e.state.label == "done")

    @property
    def stuck(self) -> tuple[TaskEntry, ...]:
        return tuple(e for e in self.tasks if e.state.label in STUCK_STATES)


# --- states ----------------------------------------------------------------------------------------------


def task_state(task: Task, row: db.TaskRow | None) -> TaskState:
    """Human-readable state from the backlog status (default branch) and the pipeline row, if any."""
    if task.status is Status.DONE or (row is not None and row.step == "merged"):
        return TaskState("done")
    if task.status is Status.DROPPED or (row is not None and row.step == "dropped"):
        return TaskState("dropped")
    if row is not None:
        if row.step == "review":
            return TaskState("in review", row.mr_url)
        if row.step in ("blocked", "needs_human"):
            return TaskState(row.step.replace("_", " "), _short(row.blocked_reason))
        return TaskState("in progress", f"at {row.step}")
    if task.status is Status.TODO:
        return TaskState("todo", "not started")
    return TaskState("idea", "not approved")


def deployment_status(rows: Iterable[db.DeploymentRow], version: str, environment: str) -> str:
    """The last deployment action of `version` on `environment`, or 'not deployed'."""
    matching = [r for r in rows if r.version == version and r.environment == environment]
    if not matching:
        return "not deployed"
    last = matching[-1]
    if last.result == db.DEPLOY_STARTED:
        return f"{last.action} started at {last.at} (no result yet)"
    action = "" if last.action == "run" else f" ({last.action})"
    return f"{last.result}{action} at {last.at}"


def milestone_sort_key(version: str) -> tuple[int, tuple[Any, ...], str]:
    if not version:
        return (2, (), "")
    try:
        return (0, version_key(version), version)
    except VersionError:
        return (1, (), version)


def counts(report: MilestoneReport) -> str:
    tally = Counter(e.state.label for e in report.tasks)
    active = [e for e in report.tasks if e.state.label != "dropped"]
    parts = [f"{tally[label]} {label}" for label in STATE_ORDER if tally[label] and label != "done"]
    return f"{len(report.done)}/{len(active)} done" + (" · " + " · ".join(parts) if parts else "")


def _short(text: str) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= REASON_MAX else flat[: REASON_MAX - 1] + "…"


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ") or "-"


def _title(milestone: Milestone) -> str:
    if not milestone.version:
        return milestone.goal
    return f"{milestone.version}: {milestone.goal}" if milestone.goal else milestone.version


# --- Markdown ----------------------------------------------------------------------------------------------


def render_report(reports: Iterable[MilestoneReport], project: str, generated_at: str) -> str:
    lines = [f"# Milestone report: {project}", "", f"Generated {generated_at} from the default branch.", ""]
    for report in reports:
        lines += render_milestone(report)
    return "\n".join(lines).rstrip() + "\n"


def render_milestone(report: MilestoneReport) -> list[str]:
    milestone = report.milestone
    lines = [f"## {_title(milestone)}", ""]
    if not report.listed and milestone.version:
        lines += ["_Not listed in backlog/MILESTONES.md._", ""]
    if milestone.exit_criteria:
        lines += ["Exit criteria:", *(f"- {c}" for c in milestone.exit_criteria), ""]
    lines += [f"Progress: {counts(report)}", ""]
    lines += _task_table(report.tasks)
    lines += _criteria_section(report.tasks)
    if report.release is not None:
        lines += _release_section(report.release)
    if milestone.version:
        lines += staging_checklist(report)
    return lines


def _task_table(entries: tuple[TaskEntry, ...]) -> list[str]:
    if not entries:
        return ["No tasks.", ""]
    rows = [
        f"| {e.task.id} | {_cell(e.task.title)} | {_cell(e.state.text())} | "
        f"{'-' if e.qa_round is None else e.qa_round} | {_cell(e.gate)} |"
        for e in entries
    ]
    return ["| ID | Title | State | QA round | Gate |", "|---|---|---|---|---|", *rows, ""]


def _criteria_section(entries: tuple[TaskEntry, ...]) -> list[str]:
    shown = [e for e in entries if e.state.label in ("done", "in review")]
    if not shown:
        return []
    lines = ["### Acceptance criteria and QA results", ""]
    for entry in shown:
        lines.append(f"#### {entry.task.id} {entry.task.title} ({entry.state.label})")
        lines.append("")
        lines += [f"- {c.id} **{RESULT_MARK[c.result]}**: {c.text}" for c in entry.criteria] or [
            "- no acceptance criteria found"
        ]
        lines.append("")
    return lines


def _release_section(release: ReleaseStatus) -> list[str]:
    lines = ["### Release", ""]
    if not release.step:
        return [*lines, f"- Release {release.version}: not started (starts when every task is done)", ""]
    mr = f" · MR {release.mr_url}" if release.mr_url else ""
    lines.append(f"- Release {release.version}: {release.step}{mr}")
    if release.failed_reason:
        lines.append(f"- Failure: {_short(release.failed_reason)}")
    for env in release.environments:
        approval = ""
        if env.needs_approval:
            approval = (
                " · approved"
                if env.approved
                else f" · approval missing: `agentctl approve-production {release.version}`"
            )
        lines.append(f"- {env.environment}: {env.deployed}{approval}")
    return [*lines, ""]


def checklist_items(report: MilestoneReport) -> list[tuple[TaskEntry, list[str]]]:
    return [(e, [f"{c.id}: {c.text}" for c in e.criteria]) for e in report.done]


def staging_checklist(report: MilestoneReport) -> list[str]:
    """Markdown section: every criterion of every done task as a checkbox, plus deployment changes."""
    lines = ["### Check on staging before approving production", ""]
    items = checklist_items(report)
    if not items:
        lines += ["No done tasks yet.", ""]
    for entry, criteria in items:
        lines.append(f"**{entry.task.id} {entry.task.title}**")
        lines.append("")
        lines += [f"- [ ] {c}" for c in criteria] or ["- [ ] no acceptance criteria found: check the task by hand"]
        lines.append("")
    hints = [(e.task.id, h) for e in report.done for h in e.deployment_hints]
    if hints:
        lines += ["#### Deployment changes", "", *(f"- {task_id}: {hint}" for task_id, hint in hints), ""]
    return lines


def compact_checklist(report: MilestoneReport, limit: int = CHAT_CHECKLIST_MAX) -> str:
    """Plain lines for the chat message, cut at `limit` characters with a pointer to the full report."""
    lines = [f"☐ {e.task.id} {c}" for e, criteria in checklist_items(report) for c in criteria]
    lines += [f"⚠ {e.task.id}: {h}" for e in report.done for h in e.deployment_hints]
    pointer = f"Full list: `agentctl report {report.milestone.version}`"
    kept: list[str] = []
    used = len(pointer) + 1
    for line in lines:
        if used + len(line) + 1 > limit:
            kept.append(f"…and {len(lines) - len(kept)} more")
            break
        kept.append(line)
        used += len(line) + 1
    return "\n".join([*kept, pointer]) if kept else pointer


# --- chat --------------------------------------------------------------------------------------------------


def chat_message(reports: Iterable[MilestoneReport], project: str) -> Message:
    """Compact summary for the log channel: counts per milestone and blocked items."""
    fields: list[tuple[str, str]] = []
    for report in reports:
        stuck = [f"{e.task.id} {e.state.text()}" for e in report.stuck]
        lines = [counts(report), *stuck]
        if report.milestone.version:
            lines.append(f"Staging checklist: `agentctl report {report.milestone.version}`")
        value = "\n".join(lines)
        fields.append((_title(report.milestone), value[:CHAT_FIELD_MAX]))
    return Message(
        event="milestone_report",
        subject="report",
        title=f"Milestone report · {project}",
        description="Progress per milestone (from the default branch).",
        fields=tuple(fields),
    )
