"""`agentkit-runner-exec <agent|exec|rebase|cleanup|sweep>`: the only code the orchestrator runs as the runner user.

Started by the orchestrator through `sudo -n -u agentkit-runner` (env_reset), with one JSON request on
stdin. Configuration comes only from the root-owned `<etc_dir>/runner.yaml` (agentkit.syslayout). Works only inside
`<runner_root>/<project>/`; reads only named bundles from `<exchange_root>/<project>/`. Streams the
agent's stream-json lines on stdout and ends with one `AGENTKIT-RUNNER-RESULT <json>` line.
Exit 0 = processed (see the result), 1 = runner failure, 2 = invalid request or configuration.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import signal
import socket
import subprocess
import sys
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from agentkit import EXIT_CONFIG, EXIT_FAILURE, EXIT_OK
from agentkit.agents import LIMITED, AgentRequest, AgentRunner, agents_definition, build_command
from agentkit.artifactstore import ArtifactError, copy_file_nofollow
from agentkit.runnerconfig import RunnerConfigError, child_env, load_runner_config, read_env_file
from agentkit.runnerproto import (
    ADMIN_DIR,
    MAX_REQUEST_BYTES,
    MAX_SWEEP_FAILURES,
    SUBCOMMANDS,
    AgentCall,
    AgentReply,
    CleanupCall,
    CleanupReply,
    ExecCall,
    ExecReply,
    Layout,
    ProjectCall,
    RebaseCall,
    RebaseReply,
    RequestError,
    SweepCall,
    SweepReply,
    parse_call,
    result_line,
)
from agentkit.runnerwork import (
    RunnerWorkError,
    Workspace,
    checkout_commit,
    collect_artifacts,
    collect_reports,
    remove_paths,
    remove_tree,
    run_steps,
    run_temp_dir,
    tail,
)
from agentkit.syslayout import load_layout

log = logging.getLogger(__name__)
Emit = Callable[[str], None]
DOCKER_PING_TIMEOUT_S = 10.0
MAX_COMMAND_TIMEOUT_S = 1800.0


class AgentBackend(Protocol):
    def run(self, request: AgentRequest, emit: Emit) -> bool:
        """Run the agent, emit its stream-json lines; return True when it was killed by the timeout."""
        ...


@dataclass(frozen=True)
class ClaudeBackend:
    """`claude -p ...` exactly as agents.build_command builds it, with the request env only."""

    def run(self, request: AgentRequest, emit: Emit) -> bool:
        try:
            process = subprocess.Popen(
                build_command(request),
                cwd=request.cwd,
                env=dict(request.env),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                text=True,
                errors="replace",
                bufsize=1,
                start_new_session=True,
            )
        except FileNotFoundError:
            emit(_result_event("STATUS: FAIL - claude CLI not found", error=True))
            return False
        killed = threading.Event()

        def kill() -> None:
            killed.set()
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)

        timer = threading.Timer(request.timeout_s, kill)
        timer.start()
        try:
            assert process.stdout is not None  # noqa: S101 - guaranteed by PIPE
            for line in process.stdout:
                emit(line.rstrip("\n"))
            process.wait()
        finally:
            timer.cancel()
        return killed.is_set()


@dataclass(frozen=True)
class ResultBackend:
    """Adapts an in-process AgentRunner (tests, other runtimes) to the stream protocol."""

    runner: AgentRunner

    def run(self, request: AgentRequest, emit: Emit) -> bool:
        result = self.runner.run(request)
        lines = [result.text] if result.text else []
        if result.selected:
            lines.append(f"SELECTED: {result.selected}")
        if result.status == LIMITED:
            until = result.rate_limited_until
            info = {"status": "rejected", "resetsAt": int(until.timestamp()) if until else None}
            emit(json.dumps({"type": "rate_limit_event", "rate_limit_info": info}))
        else:
            lines.append(f"STATUS: {result.status} - {result.reason}")
        emit(_result_event("\n".join(lines), cost=result.cost_usd))
        return False


def _result_event(text: str, error: bool = False, cost: float = 0.0) -> str:
    subtype = "error_during_execution" if error else "success"
    return json.dumps(
        {"type": "result", "subtype": subtype, "is_error": error, "total_cost_usd": cost, "result": text}
    )


@dataclass(frozen=True)
class Runtime:
    layout_for: Callable[[str], Layout]
    env: Mapping[str, str]
    backend: AgentBackend = field(default_factory=ClaudeBackend)

    def workspace(self, project: str) -> Workspace:
        ws = Workspace(self.layout_for(project), self.env)
        ws.prepare()
        return ws


# --- operations ------------------------------------------------------------------------------------------


def foreground_env(timeout_s: float) -> dict[str, str]:
    """Commands run in the foreground for up to 30 minutes. By default Claude Code moves a command to the
    background after 2 (at most 10) minutes, and the agent then polls its output with its whole context."""
    limit = str(int(min(MAX_COMMAND_TIMEOUT_S, timeout_s) * 1000))
    return {
        "BASH_DEFAULT_TIMEOUT_MS": limit,
        "BASH_MAX_TIMEOUT_MS": limit,
        "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1",
    }


def do_agent(rt: Runtime, call: AgentCall, emit: Emit) -> AgentReply:
    ws = rt.workspace(call.project)
    if call.bundle is not None:
        clone = ws.sync_clone(call.workspace, call.bundle, call.branch)
    else:
        clone = ws.existing_clone(call.workspace)
    remove_paths(clone, call.remove_paths)
    env = {
        **foreground_env(call.timeout_s),
        **rt.env,  # the runner's env_file may override the limits
        **call.identity.env(),
        "AGENTKIT_ROLE": call.role,
        "AGENTKIT_TASK": call.task,
        "AGENTKIT_PROJECT": str(clone),
        "AGENTKIT_WORKTREE": str(clone),
        "AGENTKIT_PROJECT_NAME": call.project,
        "CLAUDE_CODE_DISABLE_UNCHECKED_ACTIONS_ERROR": "1",
    }
    agents_file = settings_file = None
    if call.admin_bundle is not None and call.admin_ref is not None:
        admin = ws.materialize_admin(clone, call.workspace, call.admin_bundle, call.admin_ref)
        agents_file, settings_file = admin_claude_files(ws, call.workspace, admin)
        env["AGENTKIT_ADMIN_DIR"] = ADMIN_DIR
    try:
        return _run_agent(rt, ws, call, clone, env, emit, agents_file, settings_file)
    finally:
        ws.remove_admin(clone)  # never left for a commit, a bundle or the next run


def admin_claude_files(ws: Workspace, workspace: str, admin: Path) -> tuple[Path, Path | None]:
    """The kit's agents (as `claude --agents` JSON) and settings from the admin snapshot, copied next to the
    clone so the agent cannot change them during its run."""
    agents_file = ws.admin_file(workspace, "agents.json")
    agents_file.write_text(json.dumps(agents_definition(admin / ".claude" / "agents")), encoding="utf-8")
    source = admin / ".claude" / "settings.json"
    if source.is_symlink() or not source.is_file():
        return agents_file, None
    settings_file = ws.admin_file(workspace, "settings.json")
    settings_file.unlink(missing_ok=True)
    copy_file_nofollow(source, settings_file)
    return agents_file, settings_file


def _run_agent(
    rt: Runtime,
    ws: Workspace,
    call: AgentCall,
    clone: Path,
    env: dict[str, str],
    emit: Emit,
    agents_file: Path | None,
    settings_file: Path | None,
) -> AgentReply:
    request = AgentRequest(
        role=call.role,
        task=call.task,
        prompt=call.prompt,
        model=call.model,
        cwd=clone,
        log_path=Path(os.devnull),
        timeout_s=call.timeout_s,
        max_turns=call.max_turns,
        env=tuple(env.items()),
        agents_file=agents_file,
        settings_file=settings_file,
    )
    timed_out = rt.backend.run(request, emit)
    reports = collect_reports(clone / ADMIN_DIR if call.admin_bundle is not None else clone)
    specs_outbox, specs_changed, specs_deleted = (
        ws.export_specs(clone, call.workspace) if call.admin_bundle is not None else (None, (), ())
    )
    specs = {"specs_outbox": specs_outbox, "specs_changed": specs_changed, "specs_deleted": specs_deleted}
    if ws.rebase_in_progress(clone):
        return AgentReply(bundle=None, rebase_in_progress=True, timed_out=timed_out, reports=reports, **specs)
    ws.remove_admin(clone)
    ws.commit_leftovers(clone, call.identity, call.commit_message)
    bundle = ws.write_bundle(clone, call.branch, f"{call.workspace}-{call.role}.bundle")
    return AgentReply(bundle=bundle, rebase_in_progress=False, timed_out=timed_out, reports=reports, **specs)


def docker_problem(env: Mapping[str, str], timeout_s: float = DOCKER_PING_TIMEOUT_S) -> str:
    """Empty when DOCKER_HOST is unset, not a unix socket, or answers Docker's /_ping; else what is wrong.

    Without this check a stopped daemon looks like failing tests, and the task would go back to the developer.
    """
    host = env.get("DOCKER_HOST", "")
    if not host.startswith("unix://"):
        return ""
    path = host.removeprefix("unix://")
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout_s)
            sock.connect(path)
            sock.sendall(b"GET /_ping HTTP/1.0\r\nHost: docker\r\n\r\n")
            answer = sock.recv(256)
    except OSError as exc:
        return f"docker unreachable at {path}: {exc.strerror or exc}"
    status = answer.split(b"\r\n", 1)[0].decode("ascii", "replace")
    if not status.startswith("HTTP/1.") or status.split(" ")[1:2] != ["200"]:
        return f"docker at {path} answered {status!r} to /_ping"
    return ""


def do_exec(rt: Runtime, call: ExecCall, emit: Emit) -> ExecReply:
    env = {**rt.env, **call.env}
    problem = docker_problem(env)
    if problem:
        raise RunnerWorkError(problem)
    ws = rt.workspace(call.project)
    checkout = checkout_commit(ws, call.bundle, call.ref, call.commit)
    try:
        steps = run_steps(call.steps, checkout, env, call.timeout_s)
        required_ok = all(s.ok for s, spec in zip(steps, call.steps, strict=False) if not spec.optional)
        if not call.artifacts or call.outbox_name is None or not required_ok:
            return ExecReply(steps=steps)
        name = f"{call.workspace}-{call.outbox_name}"
        try:
            collect_artifacts(checkout, call.artifacts, ws.layout.outbox / name)
        except (ArtifactError, OSError) as exc:
            return ExecReply(steps=steps, artifacts_error=tail(str(exc), 4000))
        return ExecReply(steps=steps, outbox=name)
    finally:
        remove_tree(checkout)


def do_rebase(rt: Runtime, call: RebaseCall, emit: Emit) -> RebaseReply:
    ws = rt.workspace(call.project)
    clone = ws.sync_clone(call.workspace, call.bundle, call.branch, extra_refs=(call.onto_ref,))
    outcome = ws.git(clone, "rebase", call.onto_ref, extra_env=call.identity.env(), check=False)
    if not outcome.ok:
        return RebaseReply(clean=False, output=tail(outcome.output), bundle=None)
    bundle = ws.write_bundle(clone, call.branch, f"{call.workspace}-rebase.bundle")
    return RebaseReply(clean=True, output=tail(outcome.output), bundle=bundle)


def do_cleanup(rt: Runtime, call: CleanupCall, emit: Emit) -> CleanupReply:
    return CleanupReply(removed=rt.workspace(call.project).cleanup(call.workspace))


def do_sweep(rt: Runtime, call: SweepCall, emit: Emit) -> SweepReply:
    removed, failed = rt.workspace(call.project).sweep(call.keep)
    return SweepReply(removed=removed, failed=failed[:MAX_SWEEP_FAILURES])


def handle(rt: Runtime, subcommand: str, raw: str | bytes, emit: Emit) -> None:
    """Validate and run one request; emits the result line last. Raises RequestError / RunnerWorkError."""
    call: ProjectCall = parse_call(subcommand, raw)
    if isinstance(call, AgentCall):
        reply: AgentReply | ExecReply | RebaseReply | CleanupReply | SweepReply = do_agent(rt, call, emit)
    elif isinstance(call, ExecCall):
        reply = do_exec(rt, call, emit)
    elif isinstance(call, RebaseCall):
        reply = do_rebase(rt, call, emit)
    elif isinstance(call, CleanupCall):
        reply = do_cleanup(rt, call, emit)
    elif isinstance(call, SweepCall):
        reply = do_sweep(rt, call, emit)
    else:  # pragma: no cover - parse_call only returns the models above
        raise RequestError(f"unsupported request {type(call).__name__}")
    emit(result_line(reply))


def handle_safely(rt: Runtime, subcommand: str, raw: str | bytes, emit: Emit) -> tuple[int, str]:
    """handle() mapped to (exit code, error text); BaseException (e.g. KeyboardInterrupt) propagates."""
    try:
        handle(rt, subcommand, raw, emit)
    except RequestError as exc:
        return EXIT_CONFIG, f"invalid request: {exc}"
    except (RunnerWorkError, ArtifactError, OSError) as exc:
        log.warning("runner %s failed: %s", subcommand, exc)
        return EXIT_FAILURE, f"runner failure: {exc}"
    return EXIT_OK, ""


def _emit_stdout(line: str) -> None:
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1 or args[0] not in SUBCOMMANDS:
        print(f"usage: agentkit-runner-exec {{{'|'.join(SUBCOMMANDS)}}} < request.json", file=sys.stderr)
        return EXIT_CONFIG
    try:
        config = load_runner_config()
        if config is None:
            raise RunnerConfigError(f"{load_layout().runner_config} is missing (run install.sh --system)")
        extra = read_env_file(config.env_file, os.getuid()) if config.env_file else {}
    except RunnerConfigError as exc:
        print(f"agentkit-runner-exec: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    raw = sys.stdin.buffer.read(MAX_REQUEST_BYTES + 1)
    os.umask(0o022)
    try:
        with run_temp_dir(config.runner_root, child_env(os.environ, extra)) as env:
            rt = Runtime(layout_for=config.layout, env=env)
            code, error = handle_safely(rt, args[0], raw, _emit_stdout)
    except OSError as exc:  # no temp dir, e.g. the disk is full
        code, error = EXIT_FAILURE, f"runner failure: {exc}"
    if error:
        print(f"agentkit-runner-exec: {error}", file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
