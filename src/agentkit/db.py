"""SQLite pipeline state: schema, versioned migrations and repository functions."""

from __future__ import annotations

import dataclasses
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, fields, replace
from pathlib import Path
from typing import Any, TypeVar

TASK_STEPS = (
    "planning",
    "designing",
    "infra",
    "developing",
    "testing",
    "gating",
    "review",
    "needs_human",
    "blocked",
    "merged",
    "dropped",
)
DEPLOY_STARTED = "started"
ACTIVE_TASK_STEPS = ("planning", "designing", "infra", "developing", "testing", "gating")
RELEASE_STEPS = (
    "release_mr_open",
    "awaiting_tag",
    "tagged",
    "building",
    "built",
    "deploying_staging",
    "on_staging",
    "awaiting_production",
    "deploying_production",
    "released",
    "build_failed",
    "deploy_failed",
)

MIGRATIONS: tuple[str, ...] = (
    """
    CREATE TABLE tasks (
        id TEXT PRIMARY KEY,
        title TEXT NOT NULL DEFAULT '',
        type TEXT NOT NULL DEFAULT 'feature',
        step TEXT NOT NULL,
        qa_round INTEGER NOT NULL DEFAULT 0,
        branch TEXT NOT NULL DEFAULT '',
        worktree TEXT NOT NULL DEFAULT '',
        mr_iid INTEGER,
        mr_url TEXT NOT NULL DEFAULT '',
        head_sha TEXT NOT NULL DEFAULT '',
        gate_result TEXT NOT NULL DEFAULT '',
        blocked_reason TEXT NOT NULL DEFAULT '',
        blocked_at TEXT NOT NULL DEFAULT '',
        blocked_file_sha TEXT NOT NULL DEFAULT '',
        blocked_from_step TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    CREATE TABLE runs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        started_at TEXT NOT NULL,
        task TEXT NOT NULL,
        role TEXT NOT NULL,
        model TEXT NOT NULL,
        status TEXT NOT NULL,
        reason TEXT NOT NULL DEFAULT '',
        cost_usd REAL NOT NULL DEFAULT 0,
        duration_s REAL NOT NULL DEFAULT 0,
        log_path TEXT NOT NULL DEFAULT ''
    );
    CREATE TABLE gate_runs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        started_at TEXT NOT NULL,
        subject TEXT NOT NULL,
        sha TEXT NOT NULL,
        steps_json TEXT NOT NULL,
        result TEXT NOT NULL,
        summary TEXT NOT NULL DEFAULT '',
        log_path TEXT NOT NULL DEFAULT ''
    );
    CREATE TABLE releases (
        version TEXT PRIMARY KEY,
        milestone TEXT NOT NULL,
        step TEXT NOT NULL,
        branch TEXT NOT NULL DEFAULT '',
        mr_iid INTEGER,
        mr_url TEXT NOT NULL DEFAULT '',
        tag_sha TEXT NOT NULL DEFAULT '',
        artifact_dir TEXT NOT NULL DEFAULT '',
        artifact_manifest_sha256 TEXT NOT NULL DEFAULT '',
        failed_reason TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    CREATE TABLE deployments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        version TEXT NOT NULL,
        environment TEXT NOT NULL,
        action TEXT NOT NULL DEFAULT 'run',
        result TEXT NOT NULL,
        manifest_sha256 TEXT NOT NULL DEFAULT '',
        at TEXT NOT NULL,
        source_file TEXT NOT NULL DEFAULT '' UNIQUE
    );
    CREATE TABLE notifications (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        event TEXT NOT NULL,
        subject TEXT NOT NULL,
        sent_at TEXT NOT NULL
    );
    CREATE INDEX notifications_event_subject ON notifications(event, subject, sent_at);
    CREATE TABLE provisions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        environment TEXT NOT NULL,
        ref TEXT NOT NULL,
        sha TEXT NOT NULL,
        fingerprint TEXT NOT NULL,
        at TEXT NOT NULL
    );
    """,
    """
    CREATE TABLE review_feedback (
        task_id TEXT NOT NULL,
        feedback_id TEXT NOT NULL,
        picked_at TEXT NOT NULL,
        replied_at TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (task_id, feedback_id)
    );
    """,
    # started_at used to be the end time: move the existing rows back by their duration.
    """
    ALTER TABLE runs ADD COLUMN cost_estimated INTEGER NOT NULL DEFAULT 0;
    UPDATE runs SET started_at = COALESCE(
        strftime('%Y-%m-%dT%H:%M:%S+00:00', started_at, '-' || duration_s || ' seconds'), started_at);
    UPDATE gate_runs SET started_at = COALESCE(
        strftime('%Y-%m-%dT%H:%M:%S+00:00', started_at, '-' || (
            SELECT COALESCE(SUM(json_extract(value, '$.duration_s')), 0) FROM json_each(steps_json)
        ) || ' seconds'), started_at);
    """,
    """
    ALTER TABLE runs ADD COLUMN purpose TEXT NOT NULL DEFAULT '';
    """,
)


@dataclass(frozen=True)
class TaskRow:
    id: str
    step: str
    created_at: str
    updated_at: str
    title: str = ""
    type: str = "feature"
    qa_round: int = 0
    branch: str = ""
    worktree: str = ""
    mr_iid: int | None = None
    mr_url: str = ""
    head_sha: str = ""
    gate_result: str = ""
    blocked_reason: str = ""
    blocked_at: str = ""
    blocked_file_sha: str = ""
    blocked_from_step: str = ""


@dataclass(frozen=True)
class ReleaseRow:
    version: str
    milestone: str
    step: str
    created_at: str
    updated_at: str
    branch: str = ""
    mr_iid: int | None = None
    mr_url: str = ""
    tag_sha: str = ""
    artifact_dir: str = ""
    artifact_manifest_sha256: str = ""
    failed_reason: str = ""


REBASE = "rebase"


@dataclass(frozen=True)
class RunRow:
    started_at: str
    task: str
    role: str
    model: str
    status: str
    reason: str = ""
    cost_usd: float = 0.0
    duration_s: float = 0.0
    log_path: str = ""
    cost_estimated: int = 0  # 1: no result event, cost_usd is a lower bound from the logged tokens
    purpose: str = ""  # REBASE, or '' for a normal step of the task


@dataclass(frozen=True)
class GateRunRow:
    started_at: str
    subject: str
    sha: str
    steps_json: str
    result: str
    summary: str = ""
    log_path: str = ""


@dataclass(frozen=True)
class DeploymentRow:
    version: str
    environment: str
    result: str
    at: str
    action: str = "run"
    manifest_sha256: str = ""
    source_file: str = ""


@dataclass(frozen=True)
class ProvisionRow:
    environment: str
    ref: str
    sha: str
    fingerprint: str
    at: str


Row = TypeVar("Row")


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def schema_version(conn: sqlite3.Connection) -> int:
    conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
    row = conn.execute("SELECT MAX(version) AS v FROM schema_version").fetchone()
    return int(row["v"] or 0)


def migrate(conn: sqlite3.Connection) -> int:
    """Apply pending migrations; returns the resulting schema version."""
    current = schema_version(conn)
    for number, script in enumerate(MIGRATIONS, start=1):
        if number <= current:
            continue
        with transaction(conn):
            for statement in (s.strip() for s in script.split(";")):
                if statement:
                    conn.execute(statement)
            conn.execute("INSERT INTO schema_version(version) VALUES (?)", (number,))
    return len(MIGRATIONS)


def open_db(path: Path) -> sqlite3.Connection:
    conn = connect(path)
    migrate(conn)
    return conn


def _from_row(cls: type[Row], row: sqlite3.Row) -> Row:
    names = {f.name for f in fields(cls)}  # type: ignore[arg-type]
    return cls(**{k: row[k] for k in row.keys() if k in names})  # noqa: SIM118 (sqlite3.Row)


def _insert(conn: sqlite3.Connection, table: str, obj: Any, replace_on_conflict: bool = False) -> None:
    data = dataclasses.asdict(obj)
    columns = ", ".join(data)
    marks = ", ".join("?" for _ in data)
    verb = "INSERT OR REPLACE" if replace_on_conflict else "INSERT"
    with transaction(conn):
        conn.execute(f"{verb} INTO {table} ({columns}) VALUES ({marks})", tuple(data.values()))


# --- tasks -------------------------------------------------------------------------------------------


def get_task(conn: sqlite3.Connection, task_id: str) -> TaskRow | None:
    row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    return _from_row(TaskRow, row) if row else None


def list_tasks(conn: sqlite3.Connection, steps: tuple[str, ...] | None = None) -> list[TaskRow]:
    rows = conn.execute("SELECT * FROM tasks ORDER BY id").fetchall()
    tasks = [_from_row(TaskRow, r) for r in rows]
    return [t for t in tasks if steps is None or t.step in steps]


def list_open_mrs(conn: sqlite3.Connection) -> list[TaskRow]:
    """Tasks whose MR is open: in review, reworked after review feedback, or stopped meanwhile."""
    return [
        t
        for t in list_tasks(conn)
        if t.step == "review" or (t.mr_iid is not None and t.step not in ("merged", "dropped"))
    ]


def save_task(conn: sqlite3.Connection, task: TaskRow) -> TaskRow:
    if task.step not in TASK_STEPS:
        raise ValueError(f"unknown task step {task.step}")
    _insert(conn, "tasks", task, replace_on_conflict=True)
    return task


def update_task(conn: sqlite3.Connection, task: TaskRow, now: str, **changes: Any) -> TaskRow:
    return save_task(conn, replace(task, updated_at=now, **changes))


def delete_task(conn: sqlite3.Connection, task_id: str) -> None:
    with transaction(conn):
        conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))


# --- review feedback ---------------------------------------------------------------------------------


def handled_feedback(conn: sqlite3.Connection, task_id: str) -> set[str]:
    rows = conn.execute("SELECT feedback_id FROM review_feedback WHERE task_id = ?", (task_id,)).fetchall()
    return {str(r["feedback_id"]) for r in rows}


def start_review_round(
    conn: sqlite3.Connection, task_id: str, feedback_ids: Sequence[str], step: str, now: str
) -> None:
    """Record the feedback as picked up and send the task back to `step`, both or neither."""
    if step not in ACTIVE_TASK_STEPS:
        raise ValueError(f"not a working step: {step}")
    with transaction(conn):
        conn.executemany(
            "INSERT INTO review_feedback(task_id, feedback_id, picked_at) VALUES (?, ?, ?)",
            [(task_id, f, now) for f in feedback_ids],
        )
        conn.execute(
            "UPDATE tasks SET step = ?, qa_round = 0, gate_result = '', updated_at = ? WHERE id = ?",
            (step, now, task_id),
        )


def feedback_awaits_reply(conn: sqlite3.Connection, task_id: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM review_feedback WHERE task_id = ? AND replied_at = '' LIMIT 1", (task_id,)
    ).fetchone()
    return row is not None


def mark_feedback_replied(conn: sqlite3.Connection, task_id: str, now: str) -> None:
    with transaction(conn):
        conn.execute(
            "UPDATE review_feedback SET replied_at = ? WHERE task_id = ? AND replied_at = ''", (now, task_id)
        )


# --- runs / gate runs ---------------------------------------------------------------------------------


RUN_ENDED = "strftime('%Y-%m-%dT%H:%M:%S+00:00', started_at, '+' || duration_s || ' seconds')"


def add_run(conn: sqlite3.Connection, run: RunRow) -> None:
    _insert(conn, "runs", run)


def runs_for(conn: sqlite3.Connection, task: str, limit: int = 20) -> list[RunRow]:
    rows = conn.execute("SELECT * FROM runs WHERE task = ? ORDER BY id DESC LIMIT ?", (task, limit)).fetchall()
    return [_from_row(RunRow, r) for r in rows]


def cost_since(conn: sqlite3.Connection, since_iso: str) -> float:
    """Cost of the runs that ended since then, so a run counts in exactly one daily summary."""
    row = conn.execute(f"SELECT COALESCE(SUM(cost_usd), 0) AS c FROM runs WHERE {RUN_ENDED} >= ?", (since_iso,))  # noqa: S608
    return float(row.fetchone()["c"])


def runs_since(conn: sqlite3.Connection, since_iso: str, task: str = "") -> list[RunRow]:
    """Runs that ended since then, oldest first."""
    sql = f"SELECT * FROM runs WHERE {RUN_ENDED} >= ? AND (? = '' OR task = ?) ORDER BY id"  # noqa: S608
    return [_from_row(RunRow, r) for r in conn.execute(sql, (since_iso, task, task)).fetchall()]


def run_log_paths(conn: sqlite3.Connection) -> list[str]:
    return [str(r["log_path"]) for r in conn.execute("SELECT log_path FROM runs").fetchall()]


def gate_runs_since(conn: sqlite3.Connection, since_iso: str, subject: str = "") -> list[GateRunRow]:
    sql = "SELECT * FROM gate_runs WHERE started_at >= ? AND (? = '' OR subject = ?) ORDER BY id"
    return [_from_row(GateRunRow, r) for r in conn.execute(sql, (since_iso, subject, subject)).fetchall()]


def estimated_cost_since(conn: sqlite3.Connection, since_iso: str) -> bool:
    sql = f"SELECT 1 FROM runs WHERE cost_estimated AND {RUN_ENDED} >= ? LIMIT 1"  # noqa: S608
    return conn.execute(sql, (since_iso,)).fetchone() is not None


def add_gate_run(conn: sqlite3.Connection, gate_run: GateRunRow) -> None:
    _insert(conn, "gate_runs", gate_run)


def gate_runs_for(conn: sqlite3.Connection, subject: str, limit: int = 10) -> list[GateRunRow]:
    rows = conn.execute(
        "SELECT * FROM gate_runs WHERE subject = ? ORDER BY id DESC LIMIT ?", (subject, limit)
    ).fetchall()
    return [_from_row(GateRunRow, r) for r in rows]


# --- releases / deployments / provisions ---------------------------------------------------------------


def get_release(conn: sqlite3.Connection, version: str) -> ReleaseRow | None:
    row = conn.execute("SELECT * FROM releases WHERE version = ?", (version,)).fetchone()
    return _from_row(ReleaseRow, row) if row else None


def list_releases(conn: sqlite3.Connection) -> list[ReleaseRow]:
    rows = conn.execute("SELECT * FROM releases ORDER BY created_at, version").fetchall()
    return [_from_row(ReleaseRow, r) for r in rows]


def save_release(conn: sqlite3.Connection, release: ReleaseRow) -> ReleaseRow:
    if release.step not in RELEASE_STEPS:
        raise ValueError(f"unknown release step {release.step}")
    _insert(conn, "releases", release, replace_on_conflict=True)
    return release


def update_release(conn: sqlite3.Connection, release: ReleaseRow, now: str, **changes: Any) -> ReleaseRow:
    return save_release(conn, replace(release, updated_at=now, **changes))


def add_deployment(conn: sqlite3.Connection, deployment: DeploymentRow) -> bool:
    """Insert a deployment; returns False if this result file was already ingested."""
    if deployment.source_file:
        seen = conn.execute(
            "SELECT 1 FROM deployments WHERE source_file = ?", (deployment.source_file,)
        ).fetchone()
        if seen:
            return False
    _insert(conn, "deployments", deployment)
    return True


def deployments(conn: sqlite3.Connection, environment: str | None = None) -> list[DeploymentRow]:
    if environment is None:
        rows = conn.execute("SELECT * FROM deployments ORDER BY id").fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM deployments WHERE environment = ? ORDER BY id", (environment,)
        ).fetchall()
    return [_from_row(DeploymentRow, r) for r in rows]


def interrupted_deployments(rows: list[DeploymentRow]) -> list[DeploymentRow]:
    """`started` records with no final record after them for the same environment, version and action.

    agentkit-deploy serializes check/run/rollback with a lock and writes `started` before Ansible and the
    final record after, so a `started` that is not followed by its final record was interrupted (or is
    still running right now)."""
    interrupted = []
    for index, row in enumerate(rows):
        if row.result != DEPLOY_STARTED:
            continue
        key = (row.environment, row.version, row.action)
        following = next((r for r in rows[index + 1 :] if (r.environment, r.version, r.action) == key), None)
        if following is None or following.result == DEPLOY_STARTED:
            interrupted.append(row)
    return interrupted


def add_provision(conn: sqlite3.Connection, provision: ProvisionRow) -> None:
    _insert(conn, "provisions", provision)


def last_provision(conn: sqlite3.Connection, environment: str) -> ProvisionRow | None:
    row = conn.execute(
        "SELECT * FROM provisions WHERE environment = ? ORDER BY id DESC LIMIT 1", (environment,)
    ).fetchone()
    return _from_row(ProvisionRow, row) if row else None


# --- notifications ---------------------------------------------------------------------------------------


def notification_sent_since(conn: sqlite3.Connection, event: str, subject: str, since_iso: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM notifications WHERE event = ? AND subject = ? AND sent_at >= ? LIMIT 1",
        (event, subject, since_iso),
    ).fetchone()
    return row is not None


def record_notification(conn: sqlite3.Connection, event: str, subject: str, sent_at: str) -> None:
    with transaction(conn):
        conn.execute(
            "INSERT INTO notifications(event, subject, sent_at) VALUES (?, ?, ?)", (event, subject, sent_at)
        )


def last_notification(conn: sqlite3.Connection, event: str, subject: str) -> str:
    """When this notification was last sent; '' if never."""
    row = conn.execute(
        "SELECT MAX(sent_at) AS at FROM notifications WHERE event = ? AND subject = ?", (event, subject)
    )
    return str(row.fetchone()["at"] or "")
