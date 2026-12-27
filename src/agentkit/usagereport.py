"""Markdown for `agentctl usage`."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import asdict

from agentkit.usage import Incident, Totals, UsageReport

TOP = 10


def _time(seconds: float) -> str:
    minutes = round(seconds / 60)
    if minutes < 1:
        return f"{seconds:.0f} s" if seconds else "-"
    return f"{minutes} min" if minutes < 90 else f"{seconds / 3600:.1f} h"


def _usd(value: float, estimated: bool = False) -> str:
    return f"{'~' if estimated else ''}${value:.2f}"


def _tokens(value: int) -> str:
    return f"{value / 1000:.0f}k" if value else "-"


def _table(header: Sequence[str], rows: Sequence[Sequence[str]], numbers_from: int = 1) -> list[str]:
    cells = [list(header), *[[c.replace("|", "\\|").replace("\n", " ") for c in row] for row in rows]]
    widths = [max(3, *(len(row[i]) for row in cells)) for i in range(len(header))]

    def line(row: Sequence[str]) -> str:
        padded = [
            c.ljust(w) if i < numbers_from else c.rjust(w)
            for i, (c, w) in enumerate(zip(row, widths, strict=True))
        ]
        return f"| {' | '.join(padded)} |"

    rule = ["-" * w if i < numbers_from else "-" * (w - 1) + ":" for i, w in enumerate(widths)]
    return [line(cells[0]), f"| {' | '.join(rule)} |", *(line(row) for row in cells[1:])]


def _more(count: int) -> list[str]:
    return [f"\n… and {count - TOP} more (`--json` has all)"] if count > TOP else []


def _totals_row(t: Totals, gate: bool) -> list[str]:
    row = [t.name, str(t.runs), _usd(t.cost_usd, t.cost_estimated), _time(t.agent_seconds), _time(t.model_seconds)]
    row.append(_time(t.tool_seconds))
    return [*row, *([_time(t.gate_seconds)] if gate else []), _tokens(t.peak_context)]


def _incidents(title: str, items: Sequence[Incident], cost: bool = True) -> list[str]:
    if not items:
        return []
    shown = [
        f"- {i.at[:16].replace('T', ' ')} {i.task} {i.role}{f' {_usd(i.cost_usd)}' if cost else ''}: {i.detail[:120]}"
        for i in items[-TOP:]
    ]
    return ["", f"**{title}:** {len(items)}", "", *shown, *_more(len(items))]


def _waste(report: UsageReport) -> list[str]:
    lines = _incidents("Cut off by the usage limit", report.limited)
    lines += _incidents("Timed out", report.timeouts)
    lines += _incidents(f"Failed gates (of {report.gate_runs})", report.failed_gates, cost=False)
    if report.rebases:
        cost = _usd(sum(i.cost_usd for i in report.rebases))
        lines += _incidents(f"Agent runs to rebase open MRs, {cost}", report.rebases)
    if report.repeated_reads:
        rows = [[f"{r.task} {r.role}", r.path[-70:], str(r.times)] for r in report.repeated_reads[:TOP]]
        lines += ["", "**Files read again and again in one run**", ""]
        lines += [*_table(["Run", "File", "Reads"], rows, numbers_from=2), *_more(len(report.repeated_reads))]
    denied = sorted((c for c in report.commands if c.denied), key=lambda c: -c.denied)
    if denied:
        rows = [[c.command, str(c.denied), str(c.calls)] for c in denied[:TOP]]
        lines += ["", f"**Denied calls:** {sum(c.denied for c in denied)}", ""]
        lines += [*_table(["Command", "Denied", "Calls"], rows), *_more(len(denied))]
    slow = [c for c in report.commands if c.seconds >= 60]
    if slow:
        rows = [[c.command, str(c.calls), str(c.errors), _time(c.seconds)] for c in slow[:TOP]]
        lines += ["", "**Slowest commands**", "", *_table(["Command", "Calls", "Errors", "Time"], rows)]
        lines += _more(len(slow))
    return ["", "## Waste", *(lines or ["", "Nothing found."])]


def _flow(report: UsageReport) -> list[str]:
    if not report.flows:
        return []
    rows = [
        [
            f.task,
            *map(_time, (f.total_seconds, f.agent_seconds, f.gate_seconds, f.review_seconds, f.other_seconds)),
        ]
        for f in report.flows
    ]
    names = ("total_seconds", "agent_seconds", "gate_seconds", "review_seconds", "other_seconds")
    total = ["all", *(_time(sum(getattr(f, name) for f in report.flows)) for name in names)]
    header = ["Task", "Start to merge", "Agents", "Gate", "Waiting for merge", "Other waiting"]
    note = "Other waiting: your answers, usage limits and the time until the next cron run."
    return ["", "## Merged tasks", "", *_table(header, [total, *rows[:TOP]]), *_more(len(rows)), "", note]


def _gaps(report: UsageReport) -> list[str]:
    lines = []
    if report.total.cost_estimated:
        lines.append("- `~` costs are lower bounds: a run ended without reporting its cost.")
    if report.missing_logs:
        lines.append(f"- {report.missing_logs} run(s) have no log file: their tools and context are missing here.")
    lines += [f"- Unreadable log: {name}" for name in report.unreadable_logs]
    lines += [f"- Log without a run record, not counted: {name}" for name in report.unrecorded_logs]
    return ["", "## Gaps", "", *lines] if lines else []


def render_usage(report: UsageReport, project: str) -> str:
    scope = f"{project} {report.task}".strip()
    period = f"{report.since[:16].replace('T', ' ')} to {report.until[:16].replace('T', ' ')} UTC"
    lines = [f"# Agent usage: {scope}", "", period]
    if not report.total.runs:
        return "\n".join([*lines, "", "No agent runs in this period.", *_gaps(report)]) + "\n"
    t = report.total
    lines += ["", f"{t.runs} runs, {_usd(t.cost_usd, t.cost_estimated)} at list price, {_time(t.agent_seconds)} of agents, "
              f"{_time(t.gate_seconds)} of gate runs"]  # fmt: skip
    sub = report.subscription
    if sub is not None:
        five = "n/a" if sub.five_hour_peak is None else f"at most {sub.five_hour_peak:.0f}%"
        week = (
            "n/a"
            if sub.weekly_last is None
            else f"{sub.weekly_first:.0f}% at the start, {sub.weekly_last:.0f}% at the end"
        )
        lines += ["", f"Subscription: 5-hour window {five}; weekly {week}"]
    header = ["Role", "Runs", "Cost", "Agent time", "Model", "Tools", "Peak context"]
    lines += ["", "## Roles", "", *_table(header, [_totals_row(r, gate=False) for r in report.roles])]
    header = ["Task", "Runs", "Cost", "Agent time", "Model", "Tools", "Gate", "Peak context"]
    lines += ["", "## Tasks", "", *_table(header, [_totals_row(r, gate=True) for r in report.tasks[:TOP]])]
    lines += [*_more(len(report.tasks)), "", "Peak context: the median over the runs, in tokens."]
    return "\n".join([*lines, *_flow(report), *_waste(report), *_gaps(report)]) + "\n"


def usage_json(report: UsageReport) -> str:
    return json.dumps(asdict(report), indent=2, ensure_ascii=False) + "\n"
