"""Tests for `agentctl usage`: log analysis, aggregation, output and what it must never show."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from agentkit import cli, db
from agentkit.clock import iso
from agentkit.usage import UsageReport, collect_usage
from agentkit.usagelog import command_head, read_run_log
from agentkit.usagereport import render_usage, usage_json

START = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
NOW = START + timedelta(hours=10)
SINCE = iso(START - timedelta(days=1))
SECRET = "hunter2"


def at(seconds: float) -> str:
    return (START + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")


def use(second: float, call_id: str, tool: str, **data: Any) -> dict[str, Any]:
    usage = {"input_tokens": 10, "cache_read_input_tokens": 90_000, "cache_creation_input_tokens": 9_990}
    content = [{"type": "tool_use", "id": call_id, "name": tool, "input": data}]
    message = {"id": f"m-{call_id}", "model": "claude-sonnet-5-5", "usage": usage, "content": content}
    return {"type": "assistant", "timestamp": at(second), "message": message}


def result(second: float, call_id: str, error: bool = False) -> dict[str, Any]:
    block = {"type": "tool_result", "tool_use_id": call_id, "content": f"output {SECRET}", "is_error": error}
    return {"type": "user", "timestamp": at(second), "message": {"content": [block]}}


def limit(second: float, five: float, weekly: float, status: str = "allowed") -> dict[str, Any]:
    windows = {"five_hour": {"utilization": five}, "seven_day": {"utilization": weekly}}
    return {
        "type": "rate_limit_event",
        "written_at": at(second),
        "rate_limit_info": {"status": status, "unifiedWindows": windows},
    }


def finish(denied: tuple[str, ...] = ()) -> dict[str, Any]:
    denials = [{"tool_name": "Bash", "tool_use_id": d, "tool_input": {"command": SECRET}} for d in denied]
    return {
        "type": "result",
        "subtype": "success",
        "duration_api_ms": 30_000,
        "total_cost_usd": 1.5,
        "permission_denials": denials,
    }


def write_log(path: Path, *events: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("stderr noise\n" + "\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    return path


@pytest.mark.parametrize(
    ("command", "head"),
    [
        ("cd /x && TOKEN=abc ./gradlew --console=plain :server:test -Dkey=secret", "gradlew :server:test"),
        ("git commit -m 'secret words'", "git commit"),
        ("grep -rn hunter2 src", "grep"),
        ("PASSWORD='a b' curl -H x", "curl"),
        ("'my secret' x", "(other)"),
        ("export TOKEN=abc", "(other)"),
        ("", "(other)"),
    ],
)
def test_command_head_groups_without_values(command: str, head: str) -> None:
    assert command_head(command) == head


def test_run_log_numbers(tmp_path: Path) -> None:
    path = write_log(
        tmp_path / "run.jsonl",
        use(0, "a", "Bash", command="./gradlew test"),
        use(0, "b", "Read", file_path="/r/work/T-0001/src/A.java"),
        use(0, "b", "Read", file_path="/r/work/T-0001/src/A.java"),  # streamed twice
        result(5, "b"),
        result(60, "a", error=True),
        use(70, "c", "Bash", command=f"grep {SECRET} x"),
        result(71, "c", error=True),
        finish(denied=("c",)),
    )

    log = read_run_log(path)

    assert log.finished
    assert log.seconds == 71
    assert log.tool_seconds == 61  # the parallel read is inside the gradle call
    assert log.api_seconds == 30
    assert log.peak_context == 100_000
    assert (log.commands["gradlew test"].calls, log.commands["gradlew test"].errors) == (1, 1)
    assert log.denied == {"grep": 1}
    assert log.reads == {"/r/work/T-0001/src/A.java": 1}


@pytest.fixture
def project(tmp_path: Path) -> Path:
    """One merged task: architect, a timed-out developer (stored without numbers), qa cut off by the limit."""
    root = tmp_path / "shop"
    logs = root / ".agents" / "logs"
    conn = db.open_db(root / ".agents" / "state" / "pipeline.db")
    db.save_task(conn, db.TaskRow("T-0001", "merged", iso(START), iso(START + timedelta(hours=5)), title="Cart"))
    done = write_log(
        logs / "a-T-0001-architect.jsonl", limit(0, 0.2, 0.1), use(1, "a", "Read", file_path="x"), finish()
    )
    polls = [use(i * 60, f"p{i}", "Read", file_path="/r/work/T-0001/build.log") for i in range(11)]
    killed = write_log(logs / "b-T-0001-developer.jsonl", *polls)
    cut = write_log(logs / "c-T-0001-qa.jsonl", limit(0, 0.99, 0.2), limit(5, 1, 0.25, "rejected"))
    rows = [
        db.RunRow(iso(START), "T-0001", "architect", "opus", "DONE", "ok", 1.5, 600, str(done)),
        db.RunRow(
            iso(START + timedelta(hours=1)),
            "T-0001",
            "developer",
            "sonnet",
            "FAIL",
            "timed out after 600s",
            0,
            0,
            str(killed),
        ),
        db.RunRow(
            iso(START + timedelta(hours=2)),
            "T-0001",
            "qa",
            "sonnet",
            "FAIL",
            "agent printed no STATUS line",
            0,
            5,
            str(cut),
        ),
        db.RunRow(
            iso(START + timedelta(hours=3)),
            "T-0002",
            "qa",
            "sonnet",
            "DONE",
            "ok",
            0.5,
            60,
            "/gone.jsonl",
            0,
            "rebase",
        ),
        db.RunRow(iso(START - timedelta(days=9)), "T-0001", "qa", "sonnet", "DONE", "old", 100, 60, "/gone.jsonl"),
    ]
    for row in rows:
        db.add_run(conn, row)
    steps = json.dumps(
        [
            {"name": "lint", "ok": True, "duration_s": 60},
            {"name": "test_e2e", "ok": False, "duration_s": 240, "tail": SECRET},
        ]
    )
    db.add_gate_run(conn, db.GateRunRow(iso(START + timedelta(hours=3)), "T-0001", "abc", steps, "failed", SECRET))
    db.record_notification(conn, "mr_ready_for_review", "T-0001", iso(START + timedelta(hours=4)))
    conn.close()
    extra = write_log(logs / "d-T-0003-po.jsonl", finish())
    for path in logs.iterdir():
        os.utime(path, (START.timestamp(), START.timestamp()))
    os.utime(extra, (NOW.timestamp(), NOW.timestamp()))
    return root


def usage_of(project: Path, task: str = "") -> UsageReport:
    conn = db.open_db(project / ".agents" / "state" / "pipeline.db")
    try:
        return collect_usage(conn, project / ".agents" / "logs", SINCE, NOW, iso(NOW), task)
    finally:
        conn.close()


def test_report_totals_and_waste(project: Path) -> None:
    report = usage_of(project)

    assert report.total.runs == 4  # the old run is outside the period
    assert report.total.cost_estimated
    developer = next(r for r in report.roles if r.name == "developer (sonnet)")
    assert developer.agent_seconds == 600  # from the log: the row has no duration
    assert developer.cost_usd == pytest.approx(11 * (10 * 2 + 90_000 * 0.1 + 9_990 * 2.5) / 1e6, abs=1e-3)
    assert not next(r for r in report.roles if r.name == "architect (opus)").cost_estimated
    assert [(i.task, i.role) for i in report.limited] == [("T-0001", "qa")]
    assert [i.role for i in report.timeouts] == ["developer"]
    assert [i.detail for i in report.failed_gates] == ["test_e2e"]
    assert [(r.path, r.times) for r in report.repeated_reads] == [("build.log", 11)]
    assert report.subscription is not None
    assert (report.subscription.five_hour_peak, report.subscription.weekly_first) == (100.0, 10.0)
    assert report.subscription.weekly_last == 25.0
    assert report.missing_logs == 1
    assert [(i.task, i.role, i.cost_usd) for i in report.rebases] == [("T-0002", "qa", 0.5)]
    assert report.unrecorded_logs == ["d-T-0003-po.jsonl (may still be running)"]


def test_flow_of_a_merged_task(project: Path) -> None:
    (flow,) = usage_of(project).flows

    assert flow.total_seconds == 5 * 3600
    assert flow.review_seconds == 3600
    assert flow.gate_seconds == 300
    parts = flow.agent_seconds + flow.gate_seconds + flow.review_seconds + flow.other_seconds
    assert parts == pytest.approx(flow.total_seconds)


def test_one_task_only(project: Path) -> None:
    report = usage_of(project, "T-0002")

    assert [t.name for t in report.tasks] == ["T-0002"]
    assert (report.gate_runs, report.flows, report.unrecorded_logs) == (0, [], [])


def test_output_never_contains_tool_output_or_arguments(project: Path) -> None:
    report = usage_of(project)

    for text in (render_usage(report, "shop"), usage_json(report)):
        assert SECRET not in text
    assert json.loads(usage_json(report))["total"]["runs"] == 4


def test_agentctl_usage(project: Path, capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    assert cli.main(["--project", str(project), "usage", "--days", "3650"]) == 0
    text = capsys.readouterr().out
    assert text.startswith("# Agent usage: shop")
    assert "**Agent runs to rebase open MRs, $0.50:** 1" in text
    for heading in ("## Roles", "## Tasks", "## Merged tasks", "## Waste", "## Gaps"):
        assert heading in text

    out = tmp_path / "usage.json"
    assert (
        cli.main(["--project", str(project), "usage", "T-0001", "--days", "3650", "--json", "--out", str(out)])
        == 0
    )
    assert json.loads(out.read_text(encoding="utf-8"))["task"] == "T-0001"


def test_agentctl_usage_without_runs_or_database(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--project", str(tmp_path), "usage"]) != 0
    assert not (tmp_path / ".agents").exists()

    db.open_db(tmp_path / ".agents" / "state" / "pipeline.db").close()
    assert cli.main(["--project", str(tmp_path), "usage"]) == 0
    assert "No agent runs" in capsys.readouterr().out
