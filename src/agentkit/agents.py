"""Agent invocation model: the `claude -p` argv, stream-json parsing, STATUS/SELECTED/cost/rate limits.

The process itself runs as the runner user (runnerexec.ClaudeBackend); the orchestrator only parses.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Protocol

log = logging.getLogger(__name__)

STATUS_RE = re.compile(r"^\s*STATUS:\s*(DONE|BLOCKED|FAIL)\b\s*(?:[-–—:]\s*(.*))?$", re.MULTILINE)
SELECTED_RE = re.compile(r"^\s*SELECTED:\s*(T-\d{4,})\s*$", re.MULTILINE)
SECRET_ENV_RE = re.compile(
    r"(TOKEN|WEBHOOK|SECRET|PASSWORD|PASSWD|API_KEY|PRIVATE_KEY|CREDENTIAL|^GLAB_|(^|_)(PAT|AUTH|OAUTH)(_|$))",
    re.IGNORECASE,
)
WEBHOOK_URL_PREFIXES = ("https://discord", "https://hooks.slack.com")
CLAUDE_AUTH_ENV = frozenset({"ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_AUTH_TOKEN"})
SCRUB_EXTRA_ENV = "AGENTKIT_SCRUB_ENV"  # comma-separated extra variable names to remove


def is_secret_env(name: str, value: str, extra: frozenset[str] = frozenset()) -> bool:
    if name in CLAUDE_AUTH_ENV:
        return False
    if name in extra or SECRET_ENV_RE.search(name):
        return True
    return name.upper().endswith("_URL") and value.strip().lower().startswith(WEBHOOK_URL_PREFIXES)


def scrub_env(env: Mapping[str, str]) -> dict[str, str]:
    """Drop credentials (GitLab token, Discord or Slack webhooks, ...) before spawning an agent; keep Claude's auth."""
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
    # Admin repo mode: the kit's agents and settings come from these files instead of the code repo's .claude/
    # (the code repo's own settings and CLAUDE.md still load).
    agents_file: Path | None = None
    settings_file: Path | None = None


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
    if request.agents_file is not None:
        argv += ["--agents", str(request.agents_file)]
    if request.settings_file is not None:
        argv += ["--settings", str(request.settings_file)]
    return [*argv, request.prompt]


FRONT_MATTER_RE = re.compile(r"\A---\n(.*?)\n---\n?(.*)\Z", re.DOTALL)


def agents_definition(agents_dir: Path) -> dict[str, dict[str, object]]:
    """`claude --agents` JSON from agent files (`*.md` with YAML front matter: name, description, tools,
    model). Files without a name or description are skipped."""
    import yaml  # the guard hook imports this module's neighbours; keep yaml off its import path

    agents: dict[str, dict[str, object]] = {}
    for path in sorted(agents_dir.glob("*.md")):
        if path.is_symlink() or not path.is_file():
            continue
        match = FRONT_MATTER_RE.match(path.read_text(encoding="utf-8"))
        if match is None:
            continue
        meta = yaml.safe_load(match.group(1)) or {}
        name, description = meta.get("name"), meta.get("description")
        if not isinstance(name, str) or not isinstance(description, str):
            continue
        agent: dict[str, object] = {"description": description, "prompt": match.group(2).strip()}
        tools = meta.get("tools")
        if isinstance(tools, str):
            agent["tools"] = [t.strip() for t in tools.split(",") if t.strip()]
        if isinstance(meta.get("model"), str):
            agent["model"] = meta["model"]
        agents[name] = agent
    return agents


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
