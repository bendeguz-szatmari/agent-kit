"""run_agent(): invoke `claude -p` for one role, stream the log, parse STATUS/SELECTED/cost/rate limits."""

from __future__ import annotations

import json
import logging
import re
import subprocess
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Protocol

from agentkit.clock import Clock, iso
from agentkit.procs import merged_env

log = logging.getLogger(__name__)

STATUS_RE = re.compile(r"^\s*STATUS:\s*(DONE|BLOCKED|FAIL)\b\s*(?:[-–—:]\s*(.*))?$", re.MULTILINE)
SELECTED_RE = re.compile(r"^\s*SELECTED:\s*(T-\d{4,})\s*$", re.MULTILINE)
SECRET_ENV_RE = re.compile(
    r"(TOKEN|WEBHOOK|SECRET|PASSWORD|PASSWD|API_KEY|PRIVATE_KEY|CREDENTIAL|^GLAB_|(^|_)(PAT|AUTH|OAUTH)(_|$))",
    re.IGNORECASE,
)
DISCORD_URL_PREFIX = "https://discord"
CLAUDE_AUTH_ENV = frozenset({"ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_AUTH_TOKEN"})
SCRUB_EXTRA_ENV = "AGENTKIT_SCRUB_ENV"  # comma-separated extra variable names to remove


def is_secret_env(name: str, value: str, extra: frozenset[str] = frozenset()) -> bool:
    if name in CLAUDE_AUTH_ENV:
        return False
    if name in extra or SECRET_ENV_RE.search(name):
        return True
    return name.upper().endswith("_URL") and value.strip().lower().startswith(DISCORD_URL_PREFIX)


def scrub_env(env: Mapping[str, str]) -> dict[str, str]:
    """Drop credentials (GitLab token, Discord webhooks, ...) before spawning an agent; keep Claude's auth."""
    extra = frozenset(n.strip() for n in env.get(SCRUB_EXTRA_ENV, "").split(",") if n.strip())
    return {k: v for k, v in env.items() if not is_secret_env(k, v, extra)}


AGENT_NAMES = {
    "po": "po",
    "architect": "architect",
    "developer": "developer",
    "qa": "qa",
    "infra": "infra",
    "release_manager": "release-manager",
    "deployer": "deployer",
}


@dataclass(frozen=True)
class AgentRequest:
    role: str
    task: str
    prompt: str
    model: str
    cwd: Path
    log_path: Path
    timeout_s: float
    max_turns: int | None = None
    env: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class AgentResult:
    status: str  # DONE | BLOCKED | FAIL
    reason: str
    selected: str = ""
    cost_usd: float = 0.0
    duration_s: float = 0.0
    rate_limited_until: datetime | None = None
    text: str = ""


class AgentRunner(Protocol):
    def run(self, request: AgentRequest) -> AgentResult: ...


def build_command(request: AgentRequest) -> list[str]:
    argv = [
        "claude",
        "-p",
        "--agent",
        AGENT_NAMES.get(request.role, request.role),
        "--model",
        request.model,
        "--permission-mode",
        "auto",
        "--permission-prompts",
        "none",
        "--output-format",
        "stream-json",
        "--verbose",
    ]
    if request.max_turns:
        argv += ["--max-turns", str(request.max_turns)]
    return [*argv, request.prompt]


@dataclass(frozen=True)
class StreamSummary:
    text: str
    cost_usd: float
    is_error: bool
    subtype: str
    retry_delay_ms: int | None


def summarize_stream(lines: Sequence[str]) -> StreamSummary:
    """Collect assistant text, final result and the latest rate-limit retry from stream-json lines."""
    texts: list[str] = []
    cost = 0.0
    is_error = False
    subtype = ""
    retry_delay: int | None = None
    for line in lines:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        if kind == "assistant":
            texts.extend(_assistant_text(event))
        elif kind == "result":
            cost = float(event.get("total_cost_usd") or 0.0)
            is_error = bool(event.get("is_error"))
            subtype = str(event.get("subtype", ""))
            if isinstance(event.get("result"), str):
                texts.append(event["result"])
        elif kind == "system" and event.get("subtype") == "api_retry" and event.get("error") == "rate_limit":
            retry_delay = int(event.get("retry_delay_ms") or 0)
    return StreamSummary("\n".join(texts), cost, is_error, subtype, retry_delay)


def _assistant_text(event: Mapping[str, object]) -> list[str]:
    message = event.get("message")
    if not isinstance(message, dict):
        return []
    content = message.get("content")
    if not isinstance(content, list):
        return []
    return [str(c.get("text", "")) for c in content if isinstance(c, dict) and c.get("type") == "text"]


def parse_status(text: str) -> tuple[str, str]:
    """Return (status, reason) from the LAST `STATUS:` line; missing → FAIL."""
    matches = STATUS_RE.findall(text)
    if not matches:
        return "FAIL", "agent printed no STATUS line"
    status, reason = matches[-1]
    return status, (reason or "").strip()


def parse_selected(text: str) -> str:
    matches = SELECTED_RE.findall(text)
    return matches[-1] if matches else ""


def interpret(summary: StreamSummary, duration: float, now: datetime) -> AgentResult:
    status, reason = parse_status(summary.text)
    if summary.subtype.startswith("error_") and status == "DONE":
        status, reason = "FAIL", f"run ended with {summary.subtype}"
    until = now + timedelta(milliseconds=summary.retry_delay_ms) if summary.retry_delay_ms else None
    return AgentResult(
        status=status,
        reason=reason,
        selected=parse_selected(summary.text),
        cost_usd=summary.cost_usd,
        duration_s=duration,
        rate_limited_until=until,
        text=summary.text[-20000:],
    )


@dataclass(frozen=True)
class ClaudeCliRunner:
    """Runs the Claude Code CLI headless. Swappable for an Agent SDK runner behind AgentRunner."""

    clock: Clock
    pause_file: Path | None = None

    def run(self, request: AgentRequest) -> AgentResult:
        argv = build_command(request)
        env = scrub_env(merged_env(dict(request.env)))
        request.log_path.parent.mkdir(parents=True, exist_ok=True)
        started = time.monotonic()
        lines = _stream_process(argv, request.cwd, env, request.log_path, request.timeout_s)
        result = interpret(summarize_stream(lines), time.monotonic() - started, self.clock.now())
        if lines and lines[-1] == "__AGENTKIT_TIMEOUT__":
            result = AgentResult("FAIL", f"timed out after {request.timeout_s:.0f}s", cost_usd=result.cost_usd)
        if result.rate_limited_until and self.pause_file is not None:
            self.pause_file.parent.mkdir(parents=True, exist_ok=True)
            self.pause_file.write_text(iso(result.rate_limited_until) + "\n", encoding="utf-8")
        return result


def _stream_process(argv: list[str], cwd: Path, env: dict[str, str], log_path: Path, timeout: float) -> list[str]:
    lines: list[str] = []
    try:
        process = subprocess.Popen(
            argv,
            cwd=cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            text=True,
            bufsize=1,
        )
    except FileNotFoundError:
        return [
            '{"type":"result","subtype":"error_during_execution","is_error":true,"result":"STATUS: FAIL - claude CLI not found"}'
        ]
    timer = threading.Timer(timeout, process.kill)
    timer.start()
    try:
        with log_path.open("w", encoding="utf-8") as handle:
            assert process.stdout is not None  # noqa: S101 - guaranteed by PIPE
            for line in process.stdout:
                handle.write(line)
                lines.append(line.rstrip("\n"))
        process.wait()
    finally:
        timed_out = not timer.is_alive() and process.returncode not in (0, None) and process.returncode < 0
        timer.cancel()
    if timed_out:
        lines.append("__AGENTKIT_TIMEOUT__")
    return lines
