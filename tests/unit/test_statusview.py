from __future__ import annotations

from agentkit import db
from agentkit.backlog import Status, Task
from agentkit.statusview import STEP_ORDER, pipeline_line, task_lines, waiting_rows


def row(task_id: str, step: str) -> db.TaskRow:
    return db.TaskRow(id=task_id, step=step, created_at="", updated_at="2026-01-01T00:00:00Z", title=task_id)


def ids(lines: list[str]) -> list[str]:
    return [line.split()[0] for line in lines if line.startswith("T-")]


ROWS = [
    row("T-0001", "merged"),
    row("T-0002", "needs_human"),
    row("T-0003", "not_started"),
    row("T-0004", "blocked"),
    row("T-0005", "review"),
    row("T-0006", "developing"),
    row("T-0007", "dropped"),
    row("T-0008", "idea"),
]


def test_open_tasks_are_listed_running_first_and_the_rest_is_counted() -> None:
    lines = task_lines(ROWS, show_all=False)

    assert ids(lines) == ["T-0006", "T-0005", "T-0004", "T-0002", "T-0003"]
    assert lines[-1] == "not shown: 1 idea, 1 merged, 1 dropped (`agentctl status --all`)"


def test_all_lists_the_finished_tasks_last() -> None:
    lines = task_lines(ROWS, show_all=True)

    assert ids(lines)[5:] == ["T-0008", "T-0001", "T-0007"]
    assert "not shown" not in lines[-1]


def test_only_merged_tasks() -> None:
    assert task_lines([row("T-0001", "merged")], show_all=False) == [
        "no open tasks",
        "not shown: 1 merged (`agentctl status --all`)",
    ]


def test_every_task_step_has_a_place() -> None:
    assert set(db.TASK_STEPS) <= set(STEP_ORDER)


def test_waiting_rows_leave_out_tasks_in_the_pipeline_and_sort_by_priority() -> None:
    tasks = {
        t.id: t
        for t in (
            Task(id="T-0001", title="a", status=Status.TODO, priority=1),
            Task(id="T-0002", title="b", status=Status.TODO, priority=3),
            Task(id="T-0003", title="c", status=Status.TODO, priority=2),
            Task(id="T-0004", title="d", status=Status.IDEA, priority=1),
        )
    }

    rows = waiting_rows(tasks, ["T-0001"])

    assert [(r.id, r.step) for r in rows] == [
        ("T-0004", "idea"),
        ("T-0003", "not_started"),
        ("T-0002", "not_started"),
    ]


def test_pipeline_line() -> None:
    assert pipeline_line(True, "rate-limited").startswith("pipeline: paused")
    assert pipeline_line(False) == "pipeline: unpaused"
    assert pipeline_line(False, "rate-limited until x") == "pipeline: unpaused, waiting: rate-limited until x"
