"""The `agentctl status` overview: pipeline state first, then the tasks grouped by what is happening to them."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping

from agentkit import db
from agentkit.backlog import Status, Task, waiting_text

NOT_STARTED = "not_started"  # `todo` in the backlog, not picked up yet
IDEA = "idea"
# top to bottom: running, waiting for review, stopped, not started; the rest only with --all
STEP_ORDER = (
    *reversed(db.ACTIVE_TASK_STEPS),  # closest to review first
    "review",
    "blocked",
    "needs_human",
    NOT_STARTED,
    IDEA,
    "merged",
    "dropped",
)
HIDDEN_STEPS = (IDEA, "merged", "dropped")


def pipeline_line(paused: bool, stop_reason: str = "") -> str:
    """`stop_reason`: why no work starts although the pipeline is not paused (usage limits)."""
    if paused:
        return "pipeline: paused (`agentctl unpause` continues)"
    return f"pipeline: unpaused, waiting: {stop_reason}" if stop_reason else "pipeline: unpaused"


def waiting_rows(tasks: Mapping[str, Task], in_pipeline: Iterable[str]) -> list[db.TaskRow]:
    """Rows for the backlog tasks that never entered the pipeline, in the order they are picked (priority, ID)."""
    known = set(in_pipeline)
    steps = {
        Status.TODO: NOT_STARTED,
        Status.IDEA: IDEA,
        Status.DONE: "merged",
        Status.DROPPED: "dropped",
    }
    return [
        db.TaskRow(id=t.id, step=steps[t.status], created_at="", updated_at="", title=t.title)
        for t in sorted(tasks.values(), key=lambda t: (t.priority, t.id))
        if t.id not in known
    ]


def waiting_notes(rows: Iterable[db.TaskRow], tasks: Mapping[str, Task]) -> dict[str, str]:
    """Which stopped or not started tasks wait for which dependencies."""
    steps = ("blocked", "needs_human", NOT_STARTED)
    notes = {r.id: waiting_text(tasks[r.id], tasks) for r in rows if r.step in steps and r.id in tasks}
    return {task_id: note for task_id, note in notes.items() if note}


def task_lines(rows: Iterable[db.TaskRow], show_all: bool, notes: Mapping[str, str] | None = None) -> list[str]:
    """The task table, with `notes` (by task ID) at the end of the line; without `show_all`, a last line counts
    what was left out."""
    notes = notes or {}
    ordered = sorted(rows, key=lambda r: STEP_ORDER.index(r.step))  # stable: keeps the order within a step
    shown = [r for r in ordered if show_all or r.step not in HIDDEN_STEPS]
    lines = [f"{'ID':<8} {'STEP':<12} {'QA':>3} {'GATE':<8} {'UPDATED':<20} {'TITLE':<40} MR/PR"] if shown else []
    lines += [
        f"{r.id:<8} {r.step:<12} {r.qa_round:>3} {r.gate_result or '-':<8} {r.updated_at or '-':<20} "
        f"{r.title[:40]:<40} {' '.join(filter(None, (r.mr_url, notes.get(r.id))))}".rstrip()
        for r in shown
    ]
    if not shown:
        lines.append("no tasks" if show_all else "no open tasks")
    hidden = Counter(r.step for r in ordered if r.step in HIDDEN_STEPS)
    if hidden and not show_all:
        counts = ", ".join(f"{hidden[step]} {step}" for step in HIDDEN_STEPS if hidden[step])
        lines.append(f"not shown: {counts} (`agentctl status --all`)")
    return lines
