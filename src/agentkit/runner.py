"""RunnerTransport: how the orchestrator (O) reaches `agentkit-runner-exec` (the runner user R).

- SudoRunnerTransport: `sudo -n -u <runner_user> <bin_dir>/agentkit-runner-exec <sub>`, request on
  stdin, no environment passed through (sudoers resets it). Selected when `<etc_dir>/runner.yaml` exists
  (locations from agentkit.syslayout).
- LocalRunnerTransport: the same runner logic in-process as the current user. No isolation: dev/tests.
"""

from __future__ import annotations

import functools
import logging
import os
import subprocess
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from agentkit.runnerconfig import (
    RunnerConfig,
    child_env,
    load_runner_config,
    local_layout,
)
from agentkit.runnerexec import AgentBackend, ClaudeBackend, Runtime, handle_safely
from agentkit.runnerproto import RESULT_PREFIX, Layout
from agentkit.syslayout import load_layout

log = logging.getLogger(__name__)
KILL_GRACE_SECONDS = 10
STDERR_TAIL = 4000
OnLine = Callable[[str], None]


@dataclass(frozen=True)
class Invocation:
    returncode: int
    result: str | None  # JSON after RESULT_PREFIX on the LAST stdout line, else None
    stderr: str = ""
    timed_out: bool = False


class RunnerTransport(Protocol):
    @property
    def isolated(self) -> bool: ...

    def layout(self, project: str) -> Layout: ...

    def invoke(self, subcommand: str, payload: str, on_line: OnLine, timeout_s: float) -> Invocation: ...


class _LineSplitter:
    """Forwards every line except the last; the last one is the result if it carries the prefix."""

    def __init__(self, on_line: OnLine) -> None:
        self._on_line = on_line
        self._pending: str | None = None

    def __call__(self, line: str) -> None:
        if self._pending is not None:
            self._on_line(self._pending)
        self._pending = line

    def finish(self) -> str | None:
        last, self._pending = self._pending, None
        if last is not None and last.startswith(RESULT_PREFIX):
            return last[len(RESULT_PREFIX) :]
        if last is not None:
            self._on_line(last)
        return None


@dataclass(frozen=True)
class SudoRunnerTransport:
    config: RunnerConfig
    exec_bin: str = field(default_factory=lambda: load_layout().runner_exec_bin)

    @property
    def isolated(self) -> bool:
        return True

    def layout(self, project: str) -> Layout:
        return self.config.layout(project)

    def argv(self, subcommand: str) -> list[str]:
        return ["sudo", "-n", "-u", self.config.runner_user, self.exec_bin, subcommand]

    def env(self) -> dict[str, str]:
        """sudo itself gets nothing of O's environment (env_reset also applies on the sudoers side)."""
        return {"PATH": load_layout().safe_path, "LANG": "C.UTF-8"}

    def invoke(self, subcommand: str, payload: str, on_line: OnLine, timeout_s: float) -> Invocation:
        splitter = _LineSplitter(on_line)
        with tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as stderr:
            process = subprocess.Popen(
                self.argv(subcommand),
                cwd="/",
                env=self.env(),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=stderr,
                text=True,
                errors="replace",
                bufsize=1,
                start_new_session=True,
            )
            timed_out = threading.Event()
            timer = threading.Timer(timeout_s, _terminate, (process, timed_out))
            timer.start()
            try:
                assert process.stdin is not None and process.stdout is not None  # noqa: S101 - PIPEs
                try:
                    process.stdin.write(payload)
                    process.stdin.close()
                except BrokenPipeError:
                    pass
                for line in process.stdout:
                    splitter(line.rstrip("\n"))
                process.wait()
            finally:
                timer.cancel()
            stderr.seek(0)
            err = stderr.read()[-STDERR_TAIL:]
        return Invocation(process.returncode, splitter.finish(), err, timed_out.is_set())


def _terminate(process: subprocess.Popen[str], flag: threading.Event) -> None:
    flag.set()
    process.terminate()  # sudo relays SIGTERM to agentkit-runner-exec
    try:
        process.wait(timeout=KILL_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        process.kill()


@functools.cache
def _warn_isolation_off(root: str) -> None:
    log.warning(
        "runner isolation is OFF: agents and repo code run as the orchestrator's own OS user "
        "(no %s; LocalRunnerTransport is for development and tests only) [%s]",
        load_layout().runner_config,
        root,
    )


@dataclass(frozen=True)
class LocalRunnerTransport:
    """Runs agentkit-runner-exec's logic in-process. Children still get the from-scratch env."""

    local: Layout
    backend: AgentBackend = field(default_factory=ClaudeBackend)

    @property
    def isolated(self) -> bool:
        return False

    def layout(self, project: str) -> Layout:
        return self.local

    def invoke(self, subcommand: str, payload: str, on_line: OnLine, timeout_s: float) -> Invocation:
        _warn_isolation_off(str(self.local.workspace_root))
        runtime = Runtime(layout_for=self.layout, env=child_env(os.environ), backend=self.backend)
        splitter = _LineSplitter(on_line)
        code, error = handle_safely(runtime, subcommand, payload, splitter)
        return Invocation(code, splitter.finish(), error)


def select_transport(
    project_root: Path,
    *,
    config_path: Path | None = None,
    trusted_uid: int = 0,
    backend: AgentBackend | None = None,
) -> RunnerTransport:
    """runner.yaml present → sudo transport; absent → local transport (with a warning on first use)."""
    config = load_runner_config(config_path, trusted_uid)
    if config is not None:
        return SudoRunnerTransport(config)
    return LocalRunnerTransport(local_layout(project_root), backend or ClaudeBackend())
