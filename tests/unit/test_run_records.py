"""Run and gate records: start times, estimated costs and the migration of older rows."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agentkit import db


def test_migration_moves_end_times_back_to_the_start(tmp_path: Path) -> None:
    conn = db.connect(tmp_path / "p.db")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(db, "MIGRATIONS", db.MIGRATIONS[:2])
        db.migrate(conn)
    insert = "INSERT INTO runs(started_at, task, role, model, status, duration_s) VALUES (?, 'T-0001', 'qa', 'm', 'DONE', ?)"
    conn.execute(insert, ("2026-12-01T00:01:00+00:00", 90.4))
    conn.execute(insert, ("2026-12-01T12:00:00+00:00", 0))
    steps = json.dumps([{"name": "lint", "duration_s": 60}, {"name": "test", "duration_s": 600.2}])
    gate = "INSERT INTO gate_runs(started_at, subject, sha, steps_json, result) VALUES (?, 'T-0001', 'abc', ?, 'success')"
    conn.execute(gate, ("2026-12-01T12:11:01+00:00", steps))
    conn.execute(gate, ("2026-12-01T12:00:00+00:00", "[]"))

    assert db.migrate(conn) == len(db.MIGRATIONS)

    runs = [r.started_at for r in reversed(db.runs_for(conn, "T-0001"))]
    gates = [g.started_at for g in reversed(db.gate_runs_for(conn, "T-0001"))]
    assert runs == ["2026-11-30T23:59:29+00:00", "2026-12-01T12:00:00+00:00"]
    assert gates == ["2026-12-01T12:00:00+00:00", "2026-12-01T12:00:00+00:00"]
    assert db.migrate(conn) == len(db.MIGRATIONS)  # applied once
    assert {r.purpose for r in db.runs_for(conn, "T-0001")} == {""}
    assert runs == [r.started_at for r in reversed(db.runs_for(conn, "T-0001"))]


def test_a_run_counts_for_the_day_it_ended(tmp_path: Path) -> None:
    conn = db.open_db(tmp_path / "p.db")
    row = db.RunRow("2026-12-01T07:50:00+00:00", "T-0001", "qa", "m", "DONE", cost_usd=2.0, duration_s=1200)
    db.add_run(conn, row)
    db.add_run(
        conn, db.RunRow("2026-11-30T09:00:00+00:00", "T-0001", "qa", "m", "FAIL", cost_usd=5.0, cost_estimated=1)
    )

    assert db.cost_since(conn, "2026-12-01T08:00:00+00:00") == 2.0
    assert not db.estimated_cost_since(conn, "2026-12-01T08:00:00+00:00")
    assert db.estimated_cost_since(conn, "2026-11-30T08:00:00+00:00")
