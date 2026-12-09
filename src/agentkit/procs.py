"""Subprocess wrapper: argv lists only, explicit timeouts, captured output, dry-run support."""

from __future__ import annotations

import logging
import os
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

DRY_RUN_ENV = "AGENTKIT_DRY_RUN"
DEFAULT_TIMEOUT_SECONDS = 600

log = logging.getLogger(__name__)


def dry_run_enabled(flag: bool = False) -> bool:
    return flag or os.environ.get(DRY_RUN_ENV, "") not in ("", "0", "false")


@dataclass(frozen=True)
class Result:
    argv: tuple[str, ...]
    returncode: int
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out

    @property
    def output(self) -> str:
        return (self.stdout + ("\n" if self.stdout and self.stderr else "") + self.stderr).strip()


class CommandError(RuntimeError):
    def __init__(self, result: Result) -> None:
        tail = result.output[-2000:]
        super().__init__(f"command failed ({result.returncode}): {' '.join(result.argv)}\n{tail}")
        self.result = result


class Runner(Protocol):
    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        stdin: str | None = None,
        log_file: Path | None = None,
        check: bool = False,
    ) -> Result: ...


def merged_env(extra: Mapping[str, str] | None) -> dict[str, str]:
    env = dict(os.environ)
    if extra:
        env.update(extra)
    return env


@dataclass
class SubprocessRunner:
    """Real runner. `mutating_dry_run=True` makes every call a no-op that only logs."""

    dry_run: bool = False
    executed: list[tuple[str, ...]] = field(default_factory=list)
    inherit_env: bool = True  # False: the child gets exactly `env` (agentkit-deploy builds it from scratch)

    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        stdin: str | None = None,
        log_file: Path | None = None,
        check: bool = False,
    ) -> Result:
        args = tuple(str(a) for a in argv)
        if self.dry_run:
            log.info("dry-run: would run %s (cwd=%s)", " ".join(args), cwd)
            return Result(args, 0)
        self.executed.append(args)
        try:
            completed = subprocess.run(
                args,
                cwd=cwd,
                env=merged_env(env) if self.inherit_env else dict(env or {}),
                input=stdin,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            result = Result(args, completed.returncode, completed.stdout, completed.stderr)
        except subprocess.TimeoutExpired as exc:
            result = Result(args, 124, _text(exc.stdout), _text(exc.stderr), timed_out=True)
        except FileNotFoundError as exc:
            result = Result(args, 127, "", f"executable not found: {exc.filename}")
        if log_file is not None:
            _append_log(log_file, result)
        if check and not result.ok:
            raise CommandError(result)
        return result


def _text(value: bytes | str | None) -> str:
    if value is None:
        return ""
    return value.decode(errors="replace") if isinstance(value, bytes) else value


def _append_log(log_file: Path, result: Result) -> None:
    log_file.parent.mkdir(parents=True, exist_ok=True)
    with log_file.open("a", encoding="utf-8") as handle:
        handle.write(f"$ {' '.join(result.argv)}\n")
        handle.write(result.output + "\n")
        status = "TIMEOUT" if result.timed_out else f"exit {result.returncode}"
        handle.write(f"[{status}]\n\n")
