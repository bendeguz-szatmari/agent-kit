"""`agentctl usage`: where the agents' time and money go. Gathers the numbers from SQLite and the run logs."""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from statistics import median

from agentkit import db
from agentkit.agents import LIMITED
from agentkit.clock import parse_iso
from agentkit.usagelog import RunLog, ToolUse, read_run_log

REPEATED_READS = 5  # reading a file more often than this in one run counts as repeated
RUNNING_WITHIN = timedelta(minutes=90)  # a log without a record that changed this recently may still be written
WORKSPACE_RE = re.compile(r"^.*/work/[^/]+/")


@dataclass
class Totals:
    name: str
    runs: int = 0
    cost_usd: float = 0.0
    cost_estimated: bool = False
    agent_seconds: float = 0.0
    model_seconds: float = 0.0
    tool_seconds: float = 0.0
    gate_seconds: float = 0.0
    peak_context: int = 0  # median over the runs


@dataclass(frozen=True)
class Flow:
    """How a merged task spent its time from selection to merge."""

    task: str
    total_seconds: float
    agent_seconds: float
    gate_seconds: float
    review_seconds: float
    other_seconds: float


@dataclass(frozen=True)
class Incident:
    at: str
    task: str
    role: str
    detail: str
    cost_usd: float = 0.0


@dataclass(frozen=True)
class RepeatedRead:
    task: str
    role: str
    path: str
    times: int


@dataclass(frozen=True)
class CommandUse:
    command: str
    calls: int
    errors: int
    denied: int
    seconds: float


@dataclass(frozen=True)
class Subscription:
    five_hour_peak: float | None
    weekly_first: float | None
    weekly_last: float | None


@dataclass
class UsageReport:
    since: str
    until: str
    task: str
    total: Totals
    roles: list[Totals] = field(default_factory=list)
    tasks: list[Totals] = field(default_factory=list)
    flows: list[Flow] = field(default_factory=list)
    limited: list[Incident] = field(default_factory=list)
    timeouts: list[Incident] = field(default_factory=list)
    failed_gates: list[Incident] = field(default_factory=list)
    rebases: list[Incident] = field(default_factory=list)  # agent runs only: a clean rebase needs none
    gate_runs: int = 0
    repeated_reads: list[RepeatedRead] = field(default_factory=list)
    commands: list[CommandUse] = field(default_factory=list)
    subscription: Subscription | None = None
    missing_logs: int = 0
    unreadable_logs: list[str] = field(default_factory=list)
    unrecorded_logs: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class _Run:
    row: db.RunRow
    log: RunLog

    @property
    def seconds(self) -> float:
        return self.row.duration_s or self.log.seconds  # older timed-out runs were stored without a duration

    @property
    def estimated(self) -> bool:
        """The cost comes from the logged tokens, now or when the run was stored."""
        return bool(self.row.cost_estimated) or self.cost > self.row.cost_usd

    @property
    def cost(self) -> float:
        return self.row.cost_usd if self.row.cost_usd or self.log.finished else self.log.estimated_cost

    @property
    def cut_off(self) -> bool:
        """By the usage limit; older runs were stored as FAIL without a STATUS line."""
        return self.row.status == LIMITED or (
            self.log.cut_off and self.row.status == "FAIL" and "no STATUS line" in self.row.reason
        )


def gate_seconds(gate: db.GateRunRow) -> float:
    return float(sum(step.get("duration_s") or 0 for step in json.loads(gate.steps_json)))


def _totals(name: str, runs: list[_Run], gates: Iterable[db.GateRunRow] = ()) -> Totals:
    peaks = [r.log.peak_context for r in runs if r.log.peak_context]
    return Totals(
        name=name,
        runs=len(runs),
        cost_usd=round(sum(r.cost for r in runs), 4),
        cost_estimated=any(r.estimated for r in runs),
        agent_seconds=sum(r.seconds for r in runs),
        model_seconds=sum(r.log.api_seconds for r in runs),
        tool_seconds=sum(r.log.tool_seconds for r in runs),
        gate_seconds=sum(gate_seconds(g) for g in gates),
        peak_context=int(median(peaks)) if peaks else 0,
    )


def _grouped(runs: list[_Run], key: Callable[[_Run], str]) -> dict[str, list[_Run]]:
    groups: dict[str, list[_Run]] = defaultdict(list)
    for run in runs:
        groups[key(run)].append(run)
    return groups


def _by_cost(totals: Iterable[Totals]) -> list[Totals]:
    return sorted(totals, key=lambda t: -t.cost_usd)


def _flows(conn: sqlite3.Connection, since: str, task: str) -> list[Flow]:
    flows = []
    for row in db.list_tasks(conn, ("merged",)):
        if row.updated_at < since or (task and row.id != task):
            continue
        end = parse_iso(row.updated_at)
        total = (end - parse_iso(row.created_at)).total_seconds()
        agent = sum(r.duration_s for r in db.runs_for(conn, row.id, limit=1000))
        gate = sum(gate_seconds(g) for g in db.gate_runs_for(conn, row.id, limit=1000))
        ready = db.last_notification(conn, "mr_ready_for_review", row.id)
        review = max(0.0, (end - parse_iso(ready)).total_seconds()) if ready else 0.0
        flows.append(Flow(row.id, total, agent, gate, review, max(0.0, total - agent - gate - review)))
    return sorted(flows, key=lambda f: -f.total_seconds)


def _commands(runs: list[_Run]) -> list[CommandUse]:
    used: dict[str, ToolUse] = defaultdict(ToolUse)
    denied: Counter[str] = Counter()
    for run in runs:
        denied.update(run.log.denied)
        for name, use in run.log.commands.items():
            used[name].add(use)
    names = {*used, *denied}
    rows = [CommandUse(n, used[n].calls, used[n].errors, denied[n], used[n].seconds) for n in names]
    return sorted(rows, key=lambda c: (-c.seconds, c.command))


def _repeated_reads(runs: list[_Run]) -> list[RepeatedRead]:
    rows = [
        RepeatedRead(r.row.task, r.row.role, WORKSPACE_RE.sub("", path), times)
        for r in runs
        for path, times in r.log.reads.items()
        if times > REPEATED_READS
    ]
    return sorted(rows, key=lambda r: -r.times)


def _subscription(runs: list[_Run]) -> Subscription | None:
    limits = [limit for _, limit in sorted((x for r in runs for x in r.log.limits), key=lambda x: x[0])]
    five = [x.five_hour.pct for x in limits if x.five_hour.pct is not None]
    weekly = [x.weekly.pct for x in limits if x.weekly.pct is not None]
    if not five and not weekly:
        return None
    return Subscription(max(five, default=None), weekly[0] if weekly else None, weekly[-1] if weekly else None)


def _incident(run: _Run, detail: str) -> Incident:
    return Incident(run.row.started_at, run.row.task, run.row.role, detail, round(run.cost, 4))


def _failed_steps(gate: db.GateRunRow) -> str:
    failed = [str(s.get("name")) for s in json.loads(gate.steps_json) if not s.get("ok")]
    return ", ".join(failed) or gate.result


def _unrecorded(logs: Path, recorded: set[str], since: datetime, now: datetime, task: str) -> list[str]:
    names = []
    for path in sorted(logs.glob(f"*-{task}-*.jsonl" if task else "*.jsonl")):
        changed = datetime.fromtimestamp(path.stat().st_mtime, now.tzinfo)
        if path.name not in recorded and changed >= since:
            names.append(path.name + (" (may still be running)" if now - changed < RUNNING_WITHIN else ""))
    return names


def collect_usage(
    conn: sqlite3.Connection, logs: Path, since: str, now: datetime, until: str, task: str = ""
) -> UsageReport:
    """Everything that ended since `since`; `task` limits it to one task."""
    runs: list[_Run] = []
    missing, unreadable = 0, []
    for row in db.runs_since(conn, since, task):
        log = RunLog()
        try:
            log = read_run_log(logs / Path(row.log_path).name)
        except FileNotFoundError:
            missing += 1
        except OSError as exc:
            unreadable.append(f"{Path(row.log_path).name}: {exc.strerror}")
        runs.append(_Run(row, log))
    gates = db.gate_runs_since(conn, since, task)
    recorded = {Path(p).name for p in db.run_log_paths(conn)}
    by_task = _grouped(runs, lambda r: r.row.task)
    return UsageReport(
        since=since,
        until=until,
        task=task,
        total=_totals("total", runs, gates),
        roles=_by_cost(
            _totals(k, v) for k, v in _grouped(runs, lambda r: f"{r.row.role} ({r.row.model})").items()
        ),
        tasks=_by_cost(_totals(k, v, [g for g in gates if g.subject == k]) for k, v in by_task.items()),
        flows=_flows(conn, since, task),
        limited=[_incident(r, r.row.reason) for r in runs if r.cut_off],
        timeouts=[_incident(r, r.row.reason) for r in runs if r.row.reason.startswith("timed out")],
        failed_gates=[
            Incident(g.started_at, g.subject, "gate", _failed_steps(g)) for g in gates if g.result != "success"
        ],
        rebases=[
            _incident(r, f"{r.row.status} {r.row.reason}".strip()) for r in runs if r.row.purpose == db.REBASE
        ],
        gate_runs=len(gates),
        repeated_reads=_repeated_reads(runs),
        commands=_commands(runs),
        subscription=_subscription(runs),
        missing_logs=missing,
        unreadable_logs=unreadable,
        unrecorded_logs=_unrecorded(logs, recorded, parse_iso(since), now, task),
    )
