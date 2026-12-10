"""Sanitized summary of ansible-playbook output for `agentkit-deploy`'s caller (the runner user).

The caller never sees raw Ansible output: module results, diffs and error bodies may contain secrets
(vault values, templated files). It gets only task names with per-host changed/failed state, the
PLAY RECAP lines and the exit code. The full (masked) output goes to the deploy-only log.
"""

from __future__ import annotations

import re

TASK_RE = re.compile(r"^TASK \[(?P<name>.*?)\] \**\s*$")
RESULT_RE = re.compile(r"^(?P<state>changed|failed|fatal|unreachable): \[(?P<host>[^\]]+)\]")
RECAP_HEADER_RE = re.compile(r"^PLAY RECAP \**\s*$")
RECAP_LINE_RE = re.compile(r"^(?P<host>\S+)\s+:\s+(?P<counts>(?:[a-z]+=\d+\s*)+)$")
SAFE_TEXT_RE = re.compile(r"[^A-Za-z0-9 _.:/@,+()\[\]-]")
MAX_NAME_CHARS = 120
MAX_HOST_CHARS = 100
STATE_LABELS = {"changed": "changed", "failed": "failed", "fatal": "failed", "unreachable": "unreachable"}


def _safe(text: str, limit: int) -> str:
    """Printable, single-line, bounded: no quotes, braces or `=`, so no `key=value` or JSON fragments."""
    return SAFE_TEXT_RE.sub("?", text.strip())[:limit]


def _host(raw: str) -> str:
    return _safe(raw.split(" -> ", maxsplit=1)[0], MAX_HOST_CHARS)


def task_lines(output: str) -> list[str]:
    """`TASK <name> on <host>: changed|failed|unreachable`, once per task/host/state, in output order."""
    lines: list[str] = []
    task = "?"
    for raw in output.splitlines():
        if match := TASK_RE.match(raw):
            task = _safe(match.group("name"), MAX_NAME_CHARS)
        elif match := RESULT_RE.match(raw):
            line = f"TASK {task} on {_host(match.group('host'))}: {STATE_LABELS[match.group('state')]}"
            if line not in lines:
                lines.append(line)
    return lines


def recap_lines(output: str) -> list[str]:
    lines: list[str] = []
    in_recap = False
    for raw in output.splitlines():
        if RECAP_HEADER_RE.match(raw):
            in_recap = True
            lines.append("PLAY RECAP")
        elif in_recap and (match := RECAP_LINE_RE.match(raw.strip())):
            counts = " ".join(match.group("counts").split())
            lines.append(f"{_host(match.group('host'))} : {counts}")
    return lines


def summarize(output: str, returncode: int) -> str:
    """The only ansible-derived text printed to the caller of check/run/rollback."""
    return "\n".join([*task_lines(output), *recap_lines(output), f"ansible-playbook exit {returncode}"])
