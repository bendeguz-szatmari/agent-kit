"""Deterministic test gate (no LLM): runs profile commands in a fresh worktree of an exact commit."""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from agentkit import db
from agentkit.clock import Clock, iso
from agentkit.gitlab import GitLabApi, GitLabError
from agentkit.gitops import Git
from agentkit.procs import Runner
from agentkit.profile import Profile

INFRA_STEP = "infra_check"
FAILED_TEST_PATTERNS = (
    re.compile(r"^FAILED\s+(\S+::\S+)", re.MULTILINE),  # pytest
    re.compile(r"^(\S+ > .+) FAILED$", re.MULTILINE),  # gradle/junit
    re.compile(r"^\s*(?:×|✗|FAIL)\s+(.+?)\s*$", re.MULTILINE),  # vitest/jest/playwright
    re.compile(r"^\[ERROR\]\s+(\S+)\s+.*<<<\s*FAILURE", re.MULTILINE),  # maven surefire
)
MAX_FAILED_NAMES = 20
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
    runner: Runner
    conn: sqlite3.Connection
    clock: Clock
    log_dir: Path
    gitlab: GitLabApi | None = None
    infra_check_bin: str = "agentkit-infra-check"

    def steps_for(self, sha: str) -> list[str]:
        steps = list(self.profile.gate.steps)
        default = self.git.remote_ref(self.profile.default_branch)
        playbook_dir = self.profile.deploy.playbook_dir.strip("/") + "/"
        try:
            changed = self.git.changed_paths(default, sha) if self.git.ref_exists(default) else []
        except Exception:
            changed = []
        if any(p.startswith(playbook_dir) for p in changed):
            steps.append(INFRA_STEP)
        return steps

    def run(self, sha: str, subject: str, ref: str = "", report: bool = True) -> GateResult:
        stamp = self.clock.now().strftime("%Y%m%dT%H%M%S")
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
                started_at=iso(self.clock.now()),
                subject=subject,
                sha=sha,
                steps_json=json.dumps([asdict(s) for s in steps]),
                result="success" if passed else "failed",
                summary=summary,
                log_path=str(log_path),
            ),
        )
        self._status(report, sha, "success" if passed else "failed", name, summary, ref)
        return result

    def _status(self, report: bool, sha: str, state: str, name: str, text: str, ref: str) -> None:
        if not report or self.gitlab is None:
            return
        try:
            self.gitlab.set_status(sha, state, name, text, ref=ref)
        except GitLabError as exc:
            log_file = self.log_dir / "agentkit-gitlab-errors.log"
            log_file.parent.mkdir(parents=True, exist_ok=True)
            with log_file.open("a", encoding="utf-8") as handle:
                handle.write(f"{iso(self.clock.now())} status {state} for {sha}: {exc}\n")

    def _run_steps(self, sha: str, log_path: Path) -> tuple[StepResult, ...]:
        deadline = time.monotonic() + self.profile.gate.timeout_minutes * 60
        workdir = Path(tempfile.mkdtemp(prefix="agentkit-gate-"))
        checkout = workdir / "src"
        results: list[StepResult] = []
        try:
            self.git.worktree_add_detached(checkout, sha)
            for step in ["install", *self.steps_for(sha)]:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    results.append(StepResult(step, False, 0.0, timed_out=True, tail="gate timeout exhausted"))
                    break
                result = self._run_step(step, checkout, log_path, remaining)
                results.append(result)
                if not result.ok:
                    break
        finally:
            self.git.worktree_remove(checkout)
            shutil.rmtree(workdir, ignore_errors=True)
        return tuple(r for r in results if r.name != "install" or not r.ok) or tuple(results)

    def _run_step(self, step: str, checkout: Path, log_path: Path, timeout: float) -> StepResult:
        if step == INFRA_STEP:
            argv = [self.infra_check_bin, "--dir", str(checkout / self.profile.deploy.playbook_dir)]
        else:
            argv = ["bash", "-c", self.profile.command(step)]
        started = time.monotonic()
        result = self.runner.run(argv, cwd=checkout, timeout=timeout, log_file=log_path)
        tail = "\n".join(result.output.splitlines()[-TAIL_LINES:])
        return StepResult(
            name=step,
            ok=result.ok,
            duration_s=round(time.monotonic() - started, 2),
            timed_out=result.timed_out,
            failed_tests=() if result.ok else failed_test_names(result.output),
            tail="" if result.ok else tail,
        )
