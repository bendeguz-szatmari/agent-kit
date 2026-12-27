"""The subscription's usage limit pauses the pipeline; it continues by itself after the reset."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest
from harness import Project, git, task_md

from agentkit import db
from agentkit.agents import AgentRequest
from agentkit.runnerexec import Emit, ResultBackend

pytestmark = pytest.mark.e2e

TWO_TASKS = {
    "T-0001-first.md": task_md("T-0001", "First", priority=1),
    "T-0002-second.md": task_md("T-0002", "Second", priority=2),
}


def _reset_limit(project: Project) -> None:
    past = datetime.now(UTC) - timedelta(minutes=1)
    project.paths.pause_until.write_text(past.isoformat() + "\n", encoding="utf-8")


def _runs(project: Project, task_id: str) -> list[db.RunRow]:
    conn = db.open_db(project.paths.db)
    try:
        return db.runs_for(conn, task_id)
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("role", "step"), [("architect", "designing"), ("developer", "developing"), ("qa", "testing")]
)
def test_the_task_keeps_its_step_and_finishes_after_the_reset(
    make_project: Callable[..., Project], role: str, step: str
) -> None:
    # Arrange
    project = make_project(TWO_TASKS)
    project.agents.limit.append(role)

    # Act: the limit is reached; the next run starts nothing
    assert project.run() == 0
    calls = len(project.agents.calls)
    assert project.run() == 0

    # Assert: no hand-off, no QA round spent, no other agent started
    row = project.task("T-0001")
    assert (row.step, row.qa_round, row.blocked_reason) == (step, 0, "")
    assert not project.channel.sent
    assert project.agents.calls[-1].role == role
    assert len(project.agents.calls) == calls
    assert _runs(project, "T-0001")[0].status == "LIMITED"

    # Act: the limit was reset
    _reset_limit(project)
    assert project.run() == 0

    # Assert: the same role continued and was told so, once
    assert project.agents.calls[calls].role == role
    assert "CONTINUE." in project.agents.calls[calls].prompt
    assert sum("CONTINUE." in c.prompt for c in project.agents.calls) == 1
    assert project.task("T-0001").step == "review"


def test_unfinished_work_survives_the_limit(make_project: Callable[..., Project]) -> None:
    project = make_project({"T-0001-first.md": task_md("T-0001", "First")})
    project.agents.limit.append("developer")

    assert project.run() == 0

    assert git("show", "feat/T-0001:src/half.txt", cwd=project.root).strip() == "unfinished"


def test_the_po_is_not_asked_again_before_the_reset(make_project: Callable[..., Project]) -> None:
    project = make_project(TWO_TASKS)
    project.agents.limit.append("po")

    assert project.run() == 0
    assert project.run() == 0
    assert project.agents.roles() == ["po"]

    _reset_limit(project)
    assert project.run() == 0
    assert project.task("T-0001").step == "review"


@pytest.mark.parametrize("role", ["developer", "qa"])
def test_a_rebase_waits_for_the_reset_without_a_hand_off(make_project: Callable[..., Project], role: str) -> None:
    # Arrange: an open MR that conflicts with the default branch
    project = make_project({"T-0001-greeting.md": task_md("T-0001", "Greeting")})
    assert project.run() == 0
    head = project.origin_sha("refs/heads/feat/T-0001")
    project.commit_on_main({"app.txt": "human change\n"}, "human edits app.txt")
    sent = len(project.channel.sent)
    project.agents.limit.append(role)

    # Act
    assert project.run() == 0

    # Assert: untouched MR, nobody notified
    assert project.task("T-0001").step == "review"
    assert project.origin_sha("refs/heads/feat/T-0001") == head
    assert len(project.channel.sent) == sent

    # Act + assert: rebased after the reset
    _reset_limit(project)
    assert project.run() == 0
    assert project.task("T-0001").step == "review"
    assert project.origin_sha("refs/heads/feat/T-0001") != head


def test_usage_reported_by_a_run_is_recorded_and_stops_the_next_agent(
    make_project: Callable[..., Project], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Arrange: usage_source runs; every run reports 92% of the 5-hour window
    project = make_project(TWO_TASKS)
    budget = project.profile.budget.model_copy(update={"usage_source": "runs"})
    project.profile = project.profile.model_copy(update={"budget": budget})
    reset = int((datetime.now(UTC) + timedelta(hours=1)).timestamp())
    windows = {"five_hour": {"utilization": 0.92, "resetsAt": reset}, "seven_day": {"utilization": 0.5}}
    event = {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "unifiedWindows": windows}}
    original = ResultBackend.run

    def run(self: ResultBackend, request: AgentRequest, emit: Emit) -> bool:
        emit(json.dumps(event))
        return original(self, request, emit)

    monkeypatch.setattr(ResultBackend, "run", run)

    # Act
    assert project.run() == 0

    # Assert: the po ran, the architect did not start above the threshold
    assert project.agents.roles() == ["po"]
    assert project.task("T-0001").step == "designing"
    usage = json.loads(project.paths.usage.read_text(encoding="utf-8"))
    assert (usage["five_hour_pct"], usage["five_hour_resets_at"], usage["weekly_pct"]) == (92.0, reset, 50.0)
    assert not project.channel.sent
