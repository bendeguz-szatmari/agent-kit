"""What one agent run did, read from its stream-json log.

Only numbers, tool names, the first words of commands and file paths are kept: no prompts, agent text, tool
output or full command lines.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any

from agentkit.clock import parse_iso
from agentkit.pricing import estimate_cost
from agentkit.ratelimit import RateLimit, parse_rate_limit

ASSIGNMENTS_RE = re.compile(r"^(?:[A-Za-z_]\w*=(?:\"[^\"]*\"|'[^']*'|\S*)\s+)+")
SEPARATOR_RE = re.compile(r"&&|\|\||;|\n")
PLAIN_WORD_RE = re.compile(r"^[A-Za-z0-9_./:-]{1,60}$")
SKIPPED_COMMANDS = frozenset({"cd", "export", "set", "#"})
MULTI_COMMANDS = frozenset(
    {
        "gradlew",
        "gradle",
        "mvn",
        "mvnw",
        "git",
        "npm",
        "pnpm",
        "yarn",
        "npx",
        "docker",
        "uv",
        "cargo",
        "go",
        "make",
    }
)
OTHER_COMMAND = "(other)"


@dataclass
class ToolUse:
    calls: int = 0
    errors: int = 0
    seconds: float = 0.0
    chars: int = 0

    def add(self, other: ToolUse) -> None:
        self.calls += other.calls
        self.errors += other.errors
        self.seconds += other.seconds
        self.chars += other.chars


@dataclass
class RunLog:
    start: datetime | None = None
    end: datetime | None = None
    finished: bool = False  # has a result event
    api_seconds: float = 0.0
    tool_seconds: float = 0.0  # parallel calls counted once
    peak_context: int = 0
    estimated_cost: float = 0.0
    tools: dict[str, ToolUse] = field(default_factory=dict)
    commands: dict[str, ToolUse] = field(default_factory=dict)
    denied: Counter[str] = field(default_factory=Counter)
    reads: Counter[str] = field(default_factory=Counter)
    limits: list[tuple[datetime, RateLimit]] = field(default_factory=list)

    @property
    def seconds(self) -> float:
        return (self.end - self.start).total_seconds() if self.start and self.end else 0.0

    @property
    def cut_off(self) -> bool:
        return bool(self.limits) and self.limits[-1][1].rejected


def command_head(command: str) -> str:
    """The first words of the first real command, enough to group by. Never values: a word that is not plain
    text (quotes, `=`, ...) is left out."""
    for part in SEPARATOR_RE.split(command):
        words = ASSIGNMENTS_RE.sub("", part.strip() + " ").split()
        if not words or words[0] in SKIPPED_COMMANDS:
            continue
        if not PLAIN_WORD_RE.match(words[0]):
            return OTHER_COMMAND
        name = PurePosixPath(words[0]).name
        if name not in MULTI_COMMANDS:
            return name
        details = [w for w in words[1:] if PLAIN_WORD_RE.match(w) and not w.startswith("-")]
        return " ".join([name, *details[: 1 if name == "git" else 2]])
    return OTHER_COMMAND


def busy_seconds(spans: Iterable[tuple[datetime, datetime]]) -> float:
    total, end = 0.0, None
    for begin, stop in sorted(spans):
        if end is None or begin > end:
            total += (stop - begin).total_seconds()
            end = stop
        elif stop > end:
            total += (stop - end).total_seconds()
            end = stop
    return total


@dataclass
class _Call:
    tool: str
    command: str
    at: datetime | None


class _Reader:
    """Collects one log line by line."""

    def __init__(self) -> None:
        self.log = RunLog()
        self.calls: dict[str, _Call] = {}
        self.done: set[str] = set()
        self.spans: list[tuple[datetime, datetime]] = []
        self.messages: list[Mapping[str, Any]] = []

    def event(self, event: Mapping[str, Any]) -> None:
        at = _time(event.get("timestamp") or event.get("written_at"))
        if at is not None:
            self.log.start = min(self.log.start or at, at)
            self.log.end = max(self.log.end or at, at)
        kind, message = event.get("type"), event.get("message")
        if kind == "assistant" and isinstance(message, Mapping):
            self._assistant(event, message, at)
        elif kind == "user" and isinstance(message, Mapping):
            for block in _blocks(message, "tool_result"):
                self._result(block, at)
        elif kind == "rate_limit_event":
            limit = parse_rate_limit(event)
            moment = at or self.log.end
            if limit is not None and moment is not None:
                self.log.limits.append((moment, limit))
        elif kind == "result":
            self.log.finished = True
            self.log.api_seconds = _number(event.get("duration_api_ms")) / 1000
            self._denials(event.get("permission_denials"))

    def _assistant(self, event: Mapping[str, Any], message: Mapping[str, Any], at: datetime | None) -> None:
        self.messages.append(message)
        usage = message.get("usage")
        if isinstance(usage, Mapping) and not event.get("parent_tool_use_id"):
            names = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
            self.log.peak_context = max(self.log.peak_context, int(sum(_number(usage.get(n)) for n in names)))
        for block in _blocks(message, "tool_use"):
            data = block.get("input")
            data = data if isinstance(data, Mapping) else {}
            tool = str(block.get("name"))
            command = command_head(str(data.get("command", ""))) if tool == "Bash" else ""
            if str(block.get("id")) not in self.calls and tool == "Read":
                self.log.reads[str(data.get("file_path"))] += 1
            self.calls.setdefault(str(block.get("id")), _Call(tool, command, at))

    def _result(self, block: Mapping[str, Any], at: datetime | None) -> None:
        call_id = str(block.get("tool_use_id"))
        call = self.calls.get(call_id)
        if call is None or call_id in self.done:
            return
        self.done.add(call_id)
        seconds = 0.0
        if at is not None and call.at is not None and at > call.at:
            seconds = (at - call.at).total_seconds()
            self.spans.append((call.at, at))
        size = len(json.dumps(block.get("content"), ensure_ascii=False))
        use = ToolUse(1, int(bool(block.get("is_error"))), seconds, size)
        self.log.tools.setdefault(call.tool, ToolUse()).add(use)
        if call.command:
            self.log.commands.setdefault(call.command, ToolUse()).add(use)

    def _denials(self, denials: object) -> None:
        for denial in denials if isinstance(denials, list) else []:
            if isinstance(denial, Mapping):
                call = self.calls.get(str(denial.get("tool_use_id")))
                self.log.denied[(call.command or call.tool) if call else str(denial.get("tool_name"))] += 1

    def finish(self) -> RunLog:
        self.log.tool_seconds = busy_seconds(self.spans)
        self.log.estimated_cost = estimate_cost(self.messages)
        return self.log


def _time(value: object) -> datetime | None:
    try:
        return parse_iso(value) if isinstance(value, str) else None
    except ValueError:
        return None


def _number(value: object) -> float:
    return float(value) if isinstance(value, int | float) else 0.0


def _blocks(message: Mapping[str, Any], kind: str) -> list[Mapping[str, Any]]:
    content = message.get("content")
    if not isinstance(content, list):
        return []
    return [b for b in content if isinstance(b, Mapping) and b.get("type") == kind]


def read_run_log(path: Path) -> RunLog:
    """Raises OSError when the log cannot be read; lines that are not JSON objects (stderr) are skipped."""
    reader = _Reader()
    with path.open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict):
                reader.event(event)
    return reader.finish()
