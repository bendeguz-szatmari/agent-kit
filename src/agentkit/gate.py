"""Deterministic test gate (no LLM): runs profile commands in a fresh worktree of an exact commit."""

from __future__ import annotations

import json
import re
import shlex
import sqlite3
from dataclasses import asdict, dataclass
from pathlib import Path

from agentkit import db
from agentkit.clock import Clock, iso
from agentkit.forge import ForgeApi, ForgeError
from agentkit.gitops import Git
from agentkit.profile import Profile
from agentkit.runnerclient import RunnerClient, RunnerError
from agentkit.runnerproto import StepReply, StepSpec

INFRA_STEP = "infra_check"


def infra_check_command(binary: str, profile: Profile) -> str:
    """agentkit-infra-check with the playbook dir and download allowlist from the orchestrator's profile (the
    checkout has no profile in admin repo mode, and one from the branch is the agent's)."""
    _, deploy = profile.require_deploy()
    hosts = "".join(f" --allow-host {shlex.quote(host)}" for host in deploy.download_allowlist)
    return f"{shlex.quote(binary)} --dir {shlex.quote(deploy.playbook_dir)}{hosts}"


RUNNER_STEP = "runner"  # pseudo step: the runner could not run the steps at all (not a code failure)
FAILED_TEST_PATTERNS = (
    re.compile(r"^FAILED\s+(\S+::\S+)", re.MULTILINE),  # pytest
    re.compile(r"^(\S+ > .+) FAILED$", re.MULTILINE),  # gradle/junit
    re.compile(r"^\s*(?:×|✗|FAIL)\s+(.+?)\s*$", re.MULTILINE),  # vitest/jest/playwright
    re.compile(r"^\[ERROR\]\s+(\S+)\s+.*<<<\s*FAILURE", re.MULTILINE),  # maven surefire
)
MAX_FAILED_NAMES = 20
STATUS_PREFIX = "runner-reported: "
TAIL_LINES = 40


@dataclass(frozen=True)
class StepResult:
    name: str
    ok: bool
    duration_s: float
    timed_out: bool = False
    failed_tests: tuple[str, ...] = ()
    tail: str = ""


@dataclass(frozen=True)
class GateResult:
    sha: str
    passed: bool
    steps: tuple[StepResult, ...]
    log_path: Path
    summary: str

    @property
    def infra_error(self) -> bool:
        """The runner failed before or around the steps (Docker down, sudo, disk): retry, don't blame the code."""
        return any(step.name == RUNNER_STEP and not step.ok for step in self.steps)

    def report_markdown(self) -> str:
        lines = [f"# Gate report for {self.sha[:12]}", "", f"Result: {'PASS' if self.passed else 'FAIL'}", ""]
        lines.append(f"Summary: {self.summary}")
        for step in self.steps:
            if step.ok:
                continue
            lines += ["", f"## Step `{step.name}` failed" + (" (timeout)" if step.timed_out else "")]
            if step.failed_tests:
                lines += ["", "Failing tests:", *[f"- {name}" for name in step.failed_tests]]
            lines += ["", "Last output lines:", "```", step.tail, "```"]
        lines += ["", f"Full log: {self.log_path}"]
        return "\n".join(lines) + "\n"


def status_text(summary: str) -> str:
    """Commit status description: the gate runs on the agent runner, so its result is runner-reported."""
    return f"{STATUS_PREFIX}{summary}"


def summarize(steps: tuple[StepResult, ...]) -> str:
    parts = []
    for step in steps:
        mark = "✓" if step.ok else "✗"
        extra = f" ({len(step.failed_tests)} failed)" if step.failed_tests else ""
        extra = " (timeout)" if step.timed_out else extra
        parts.append(f"{step.name} {mark}{extra}")
    return " ".join(parts) or "no steps"


def failed_test_names(output: str) -> tuple[str, ...]:
    names: list[str] = []
    for pattern in FAILED_TEST_PATTERNS:
        for match in pattern.findall(output):
            if match not in names:
                names.append(match)
    return tuple(names[:MAX_FAILED_NAMES])


@dataclass(frozen=True)
class Gate:
    profile: Profile
    git: Git
    client: RunnerClient
    conn: sqlite3.Connection
    clock: Clock
    log_dir: Path
    forge: ForgeApi | None = None
    infra_check_bin: str = "agentkit-infra-check"

    def steps_for(self, sha: str) -> list[str]:
        steps = list(self.profile.gate.steps)
        if self.profile.playbook_dir is None:
            return steps
        default = self.git.remote_ref(self.profile.default_branch)
        playbook_dir = self.profile.playbook_dir.strip("/") + "/"
        try:
            changed = self.git.changed_paths(default, sha) if self.git.ref_exists(default) else []
        except Exception:
            changed = []
        if any(p.startswith(playbook_dir) for p in changed):
            steps.append(INFRA_STEP)
        return steps

    def run(self, sha: str, subject: str, ref: str = "", report: bool = True) -> GateResult:
        started = self.clock.now()
        stamp = started.strftime("%Y%m%dT%H%M%S")
        safe_ref = re.sub(r"[^A-Za-z0-9._-]+", "_", ref or subject)
        log_path = self.log_dir / f"gate-{safe_ref}-{sha[:12]}-{stamp}.log"
        name = self.profile.gate.status_name
        self._status(report, sha, "running", name, "gate running", ref)
        steps = self._run_steps(sha, log_path)
        passed = all(s.ok for s in steps)
        summary = summarize(steps)
        result = GateResult(sha=sha, passed=passed, steps=steps, log_path=log_path, summary=summary)
        db.add_gate_run(
            self.conn,
            db.GateRunRow(
                started_at=iso(started),
                subject=subject,
                sha=sha,
                steps_json=json.dumps([asdict(s) for s in steps]),
                result="success" if passed else "error" if result.infra_error else "failed",
                summary=summary,
                log_path=str(log_path),
            ),
        )
        self._status(report, sha, "success" if passed else "failed", name, summary, ref)
        return result

    def _status(self, report: bool, sha: str, state: str, name: str, text: str, ref: str) -> None:
        if not report or self.forge is None:
            return
        try:
            self.forge.set_status(sha, state, name, status_text(text), ref=ref)
        except ForgeError as exc:
            log_file = self.log_dir / "agentkit-forge-errors.log"
            log_file.parent.mkdir(parents=True, exist_ok=True)
            with log_file.open("a", encoding="utf-8") as handle:
                handle.write(f"{iso(self.clock.now())} status {state} for {sha}: {exc}\n")

    def command_for(self, step: str) -> str:
        if step == INFRA_STEP:
            return infra_check_command(self.infra_check_bin, self.profile)
        return self.profile.command(step)

    def _run_steps(self, sha: str, log_path: Path) -> tuple[StepResult, ...]:
        """install + steps in one fresh checkout of sha, run as the runner user; stop at the first failure."""
        specs = [StepSpec(name=step, command=self.command_for(step)) for step in ["install", *self.steps_for(sha)]]
        try:
            reply = self.client.exec("gate", sha, specs, self.profile.gate.timeout_minutes * 60, log_path)
        except RunnerError as exc:
            return (StepResult(RUNNER_STEP, False, 0.0, tail=str(exc)[-4000:]),)
        results = tuple(_step_result(step) for step in reply.steps)
        return tuple(r for r in results if r.name != "install" or not r.ok) or results


def _step_result(step: StepReply) -> StepResult:
    tail = "\n".join(step.output.splitlines()[-TAIL_LINES:])
    return StepResult(
        name=step.name,
        ok=step.ok,
        duration_s=step.duration_s,
        timed_out=step.timed_out,
        failed_tests=() if step.ok else failed_test_names(step.output),
        tail="" if step.ok else tail,
    )
