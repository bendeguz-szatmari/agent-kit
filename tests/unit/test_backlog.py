"""Tests for agentkit.backlog."""

from __future__ import annotations

import pytest

from agentkit.backlog import (
    BacklogError,
    Status,
    Task,
    design_problems,
    milestone_complete,
    next_task_id,
    parse_backlog,
    parse_task,
    select_candidates,
    waiting_text,
    with_status,
)


def task_text(
    task_id: str, status: str = "todo", priority: int = 1, deps: tuple[str, ...] = (), milestone: str = ""
) -> str:
    lines = [f"id: {task_id}", f"title: Task {task_id}", f"status: {status}", f"priority: {priority}"]
    if deps:
        lines.append(f"depends_on: [{', '.join(deps)}]")
    if milestone:
        lines.append(f"milestone: {milestone}")
    return "---\n" + "\n".join(lines) + "\n---\nBody text\n"


def make_task(task_id: str, status: Status = Status.TODO, priority: int = 1, **kwargs: object) -> Task:
    return Task.model_validate({"id": task_id, "title": task_id, "status": status, "priority": priority, **kwargs})


def _problems(files: dict[str, str]) -> list[str]:
    with pytest.raises(BacklogError) as excinfo:
        parse_backlog(files)
    return excinfo.value.problems


def test_parse_backlog_parses_valid_tasks_and_skips_readme() -> None:
    files = {"README.md": "# readme", "T-0001-a.md": task_text("T-0001"), "T-0002-b.md": task_text("T-0002")}

    tasks = parse_backlog(files)

    assert sorted(tasks) == ["T-0001", "T-0002"]
    assert tasks["T-0001"].file == "T-0001-a.md"


def test_duplicate_id_is_reported() -> None:
    files = {"T-0001-a.md": task_text("T-0001"), "T-0001-b.md": task_text("T-0001")}

    problems = _problems(files)

    assert any("duplicate id T-0001" in p for p in problems)


def test_unknown_status_is_reported() -> None:
    problems = _problems({"T-0001-a.md": task_text("T-0001", status="wip")})

    assert any(p.startswith("T-0001-a.md: status") for p in problems)


def test_missing_dependency_is_reported() -> None:
    problems = _problems({"T-0001-a.md": task_text("T-0001", deps=("T-0099",))})

    assert "T-0001-a.md: depends_on unknown task T-0099" in problems


def test_dependency_cycle_message_shows_cycle() -> None:
    files = {
        "T-0001-a.md": task_text("T-0001", deps=("T-0002",)),
        "T-0002-b.md": task_text("T-0002", deps=("T-0003",)),
        "T-0003-c.md": task_text("T-0003", deps=("T-0001",)),
    }

    problems = _problems(files)

    assert "dependency cycle: T-0001 -> T-0002 -> T-0003 -> T-0001" in problems


def test_id_filename_mismatch_is_reported() -> None:
    problems = _problems({"T-0002-a.md": task_text("T-0001")})

    assert "T-0002-a.md: id T-0001 does not match the file name" in problems


def test_bad_file_name_is_reported() -> None:
    problems = _problems({"T-0001-Upper.md": task_text("T-0001")})

    assert any("file name must be" in p for p in problems)


def test_missing_front_matter_is_reported() -> None:
    with pytest.raises(BacklogError):
        parse_task("T-0001-a.md", "no front matter")


def test_select_candidates_skips_idea_unmet_deps_and_in_pipeline() -> None:
    tasks = {
        "T-0001": make_task("T-0001", Status.IDEA),
        "T-0002": make_task("T-0002", depends_on=("T-0005",)),
        "T-0003": make_task("T-0003"),
        "T-0004": make_task("T-0004"),
        "T-0005": make_task("T-0005", Status.TODO),
    }

    selected = select_candidates(tasks, in_pipeline=["T-0003"])

    assert [t.id for t in selected] == ["T-0004", "T-0005"]


def test_select_candidates_allows_done_dependencies() -> None:
    tasks = {"T-0001": make_task("T-0001", Status.DONE), "T-0002": make_task("T-0002", depends_on=("T-0001",))}

    assert [t.id for t in select_candidates(tasks, [])] == ["T-0002"]


def test_select_candidates_orders_by_priority_then_id() -> None:
    tasks = {
        "T-0003": make_task("T-0003", priority=1),
        "T-0001": make_task("T-0001", priority=2),
        "T-0002": make_task("T-0002", priority=1),
    }

    assert [t.id for t in select_candidates(tasks, [])] == ["T-0002", "T-0003", "T-0001"]


def test_milestone_complete_ignores_dropped_and_requires_members() -> None:
    tasks = {
        "T-0001": make_task("T-0001", Status.DONE, milestone="v1"),
        "T-0002": make_task("T-0002", Status.DROPPED, milestone="v1"),
        "T-0003": make_task("T-0003", Status.TODO, milestone="v2"),
    }

    assert milestone_complete(tasks, "v1") is True
    assert milestone_complete(tasks, "v2") is False
    assert milestone_complete(tasks, "v3") is False


def test_with_status_returns_new_text_and_leaves_input_unchanged() -> None:
    original = task_text("T-0001")
    snapshot = str(original)

    updated = with_status(original, Status.DONE)

    assert original == snapshot
    assert "status: done" in updated
    assert "status: todo" not in updated
    assert parse_task("T-0001-a.md", updated).status is Status.DONE


def test_next_task_id_increments_highest_and_starts_at_one() -> None:
    assert next_task_id(["T-0001", "T-0007", "junk"]) == "T-0008"
    assert next_task_id([]) == "T-0001"


def test_task_clarifications_extracts_section() -> None:
    body = "Intro\n## Clarifications\nUse UTC.\n\n## Notes\nOther\n"

    task = make_task("T-0001", body=body)

    assert task.clarifications == "Use UTC."
    assert make_task("T-0002").clarifications == ""


def test_design_paths_are_parsed_without_trailing_slash() -> None:
    text = task_text("T-0001").replace(
        "priority: 1", "priority: 1\ndesign: [design/shared/forms.html, design/T-0001/]"
    )

    task = parse_task("T-0001-a.md", text)

    assert task.design == ("design/shared/forms.html", "design/T-0001")


@pytest.mark.parametrize(
    "path",
    ["backlog/samples/x.html", "/design/x.html", "design/../secret", "design/.hidden", "design", "design/a b"],
)
def test_design_path_outside_design_is_rejected(path: str) -> None:
    text = task_text("T-0001").replace("priority: 1", f"priority: 1\ndesign: ['{path}']")

    problems = _problems({"T-0001-a.md": text})

    assert any("T-0001-a.md: design" in p for p in problems)


def test_design_problems_reports_missing_paths() -> None:
    tasks = {"T-0001": make_task("T-0001", design=("design/shared", "design/T-0001"), file="T-0001-a.md")}

    problems = design_problems(tasks, lambda path: path == "design/shared")

    assert problems == ["T-0001-a.md: design path design/T-0001 does not exist"]


def test_waiting_text_names_open_and_dropped_dependencies() -> None:
    tasks = {
        "T-0001": make_task("T-0001", Status.DONE),
        "T-0002": make_task("T-0002"),
        "T-0003": make_task("T-0003", Status.DROPPED),
    }

    assert waiting_text(make_task("T-0009", depends_on=tuple(tasks)), tasks) == (
        "waiting for T-0002, T-0003 (dropped)"
    )
    assert waiting_text(make_task("T-0009", depends_on=("T-0001",)), tasks) == ""
