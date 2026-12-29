"""Orchestrator side of the runner exchange: bundles out, bundles and artifacts back, nothing executed.

O writes `git bundle`s of the refs a request needs into the exchange dir (0755, files 0644). R's results
come back only as (a) validated JSON on stdout and (b) files in R's outbox, which O copies without
following symlinks (regular files only) and then `git fetch`es as data. O never checks out, reads or
runs anything from R's clones.
"""

from __future__ import annotations

import logging
import os
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from pydantic import BaseModel, ValidationError

from agentkit.agents import LIMITED, AgentResult, interpret, summarize_stream
from agentkit.artifactstore import ArtifactError, copy_file_at, copy_tree_from_fd, open_beneath
from agentkit.clock import Clock
from agentkit.gitops import Git, Identity
from agentkit.runner import OnLine, RunnerTransport
from agentkit.runnerproto import (
    BUNDLE_RE,
    NAME_RE,
    AgentCall,
    AgentReply,
    ArtifactGlob,
    CleanupCall,
    CleanupReply,
    ExecCall,
    ExecReply,
    GitIdentity,
    Layout,
    RebaseCall,
    RebaseReply,
    StepSpec,
    SweepCall,
    SweepReply,
)

log = logging.getLogger(__name__)
EXCHANGE_DIR_MODE = 0o755
EXCHANGE_FILE_MODE = 0o644
GIT_MARGIN_SECONDS = 900  # clone/fetch/bundle time on top of the work's own timeout


class RunnerError(RuntimeError):
    pass


@dataclass(frozen=True)
class AgentRun:
    result: AgentResult
    rebase_in_progress: bool = False
    reports: tuple[tuple[str, str], ...] = ()
    # Admin repo mode: the agent's spec changes (specs/... path, content; None = deleted).
    specs: tuple[tuple[str, bytes | None], ...] = ()


def git_identity(identity: Identity) -> GitIdentity:
    return GitIdentity(name=identity.name, email=identity.email)


def _discard(_line: str) -> None:
    return None


@dataclass(frozen=True)
class RunnerClient:
    transport: RunnerTransport
    git: Git
    project: str
    clock: Clock

    @property
    def layout(self) -> Layout:
        return self.transport.layout(self.project)

    # --- exchange -----------------------------------------------------------------------------------

    def _exchange(self) -> Path:
        directory = self.layout.exchange
        directory.mkdir(mode=EXCHANGE_DIR_MODE, parents=True, exist_ok=True)
        directory.chmod(EXCHANGE_DIR_MODE)
        return directory

    def bundle(self, label: str, refs: Sequence[str], git: Git | None = None) -> str:
        """A bundle of `refs` (from the code repository, or `git`) in the exchange dir for the runner."""
        name = f"{label}.bundle"
        if not BUNDLE_RE.match(name):
            raise RunnerError(f"invalid bundle label: {label!r}")
        path = self._exchange() / name
        path.unlink(missing_ok=True)
        (git or self.git).bundle_create(path, tuple(refs))
        path.chmod(EXCHANGE_FILE_MODE)
        return name

    def _drop(self, bundle: str) -> None:
        (self.layout.exchange / bundle).unlink(missing_ok=True)

    def _outbox_fd(self) -> int:
        root = self.layout.workspace_root
        return open_beneath(root.parent, (root.name, "outbox"))

    def fetch(self, outbox_bundle: str, src_ref: str, dest_ref: str) -> None:
        """Copy R's outbox bundle (regular file, no symlinks anywhere, at most `max_bundle_bytes`) and fetch
        one ref from the copy (objects fsck-checked)."""
        if not BUNDLE_RE.match(outbox_bundle):
            raise RunnerError(f"runner returned an invalid bundle name: {outbox_bundle!r}")
        copy = self._exchange() / f"incoming-{outbox_bundle}"
        copy.unlink(missing_ok=True)
        try:
            fd = self._outbox_fd()
            try:
                copy_file_at(fd, outbox_bundle, copy, outbox_bundle, self.layout.max_bundle_bytes)
            finally:
                os.close(fd)
            self.git.fetch_bundle(copy, f"+{src_ref}:{dest_ref}")
        except ArtifactError as exc:
            raise RunnerError(str(exc)) from exc
        finally:
            copy.unlink(missing_ok=True)

    def import_dir(self, outbox_name: str, dest: Path) -> None:
        """Copy an outbox directory (build artifacts) to dest: regular files and dirs only."""
        if not NAME_RE.match(outbox_name):
            raise RunnerError(f"runner returned an invalid outbox name: {outbox_name!r}")
        fd = self._outbox_fd()
        try:
            sub = os.open(outbox_name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
        except OSError as exc:
            raise ArtifactError(f"outbox {outbox_name} is not a plain directory: {exc.strerror}") from exc
        finally:
            os.close(fd)
        try:
            copy_tree_from_fd(sub, dest, outbox_name)
        finally:
            os.close(sub)

    # --- calls ------------------------------------------------------------------------------------------

    def _call(self, subcommand: str, call: BaseModel, timeout_s: float, on_line: OnLine = _discard) -> str:
        invocation = self.transport.invoke(
            subcommand,
            call.model_dump_json(),
            on_line,
            timeout_s + GIT_MARGIN_SECONDS,
        )
        if invocation.timed_out:
            raise RunnerError(f"runner {subcommand} timed out")
        if invocation.returncode != 0 or invocation.result is None:
            raise RunnerError(
                f"runner {subcommand} failed (exit {invocation.returncode}): {invocation.stderr[-1500:]}"
            )
        return invocation.result

    def agent(self, call: AgentCall, log_path: Path) -> AgentRun:
        """Run one agent as R; stream its log; fetch the committed branch back. Failures become FAIL."""
        log_path.parent.mkdir(parents=True, exist_ok=True)
        lines: list[str] = []
        started = time.monotonic()
        with log_path.open("w", encoding="utf-8") as handle:

            def on_line(line: str) -> None:
                handle.write(line + "\n")
                handle.flush()
                lines.append(line)

            try:
                reply = AgentReply.model_validate_json(self._call("agent", call, call.timeout_s, on_line))
            except (RunnerError, ValidationError) as exc:
                log.warning("runner agent %s/%s failed: %s", call.task, call.role, exc)
                failed = interpret(summarize_stream(lines), time.monotonic() - started, self.clock.now())
                return AgentRun(replace(failed, status="FAIL", reason=f"runner failed: {str(exc)[:400]}"))
            finally:
                for bundle in (call.bundle, call.admin_bundle):
                    if bundle:
                        self._drop(bundle)
        result = interpret(summarize_stream(lines), time.monotonic() - started, self.clock.now())
        if reply.timed_out and result.status != LIMITED:
            result = replace(result, status="FAIL", reason=f"timed out after {call.timeout_s:.0f}s")
        if reply.bundle:
            try:
                self.fetch(reply.bundle, f"refs/heads/{call.branch}", f"refs/heads/{call.branch}")
            except RunnerError as exc:
                return AgentRun(
                    replace(result, status="FAIL", reason=f"could not fetch the agent's branch: {exc}")
                )
        try:
            specs = self._import_specs(reply)
        except (ArtifactError, RunnerError) as exc:
            return AgentRun(
                replace(result, status="FAIL", reason=f"could not import the agent's spec files: {exc}")
            )
        return AgentRun(result, reply.rebase_in_progress, tuple(sorted(reply.reports.items())), specs)

    def _import_specs(self, reply: AgentReply) -> tuple[tuple[str, bytes | None], ...]:
        deleted: list[tuple[str, bytes | None]] = [(rel, None) for rel in reply.specs_deleted]
        if reply.specs_outbox is None:
            return tuple(deleted)
        with tempfile.TemporaryDirectory(prefix="agentkit-specs-") as tmp:
            dest = Path(tmp) / "specs-in"
            self.import_dir(reply.specs_outbox, dest)
            changed: list[tuple[str, bytes | None]] = []
            for rel in reply.specs_changed:
                path = dest / rel
                if path.is_file() and not path.is_symlink():
                    changed.append((rel, path.read_bytes()))
        return tuple(changed + deleted)

    def exec(
        self,
        workspace: str,
        sha: str,
        steps: Sequence[StepSpec],
        timeout_s: float,
        log_path: Path,
        *,
        env: dict[str, str] | None = None,
        artifacts: Sequence[ArtifactGlob] = (),
        outbox_name: str | None = None,
    ) -> ExecReply:
        """Run trusted command strings in a fresh checkout of `sha` as R; append their output to log_path."""
        label = f"exec-{workspace}-{sha[:12]}"
        ref = f"refs/agentkit/exec/{label}"
        self.git.update_ref(ref, sha)
        try:
            bundle = self.bundle(label, (ref,))
            call = ExecCall(
                project=self.project,
                workspace=workspace,
                commit=sha,
                ref=ref,
                bundle=bundle,
                steps=tuple(steps),
                timeout_s=timeout_s,
                env=env or {},
                artifacts=tuple(artifacts),
                outbox_name=outbox_name,
            )
            try:
                reply = ExecReply.model_validate_json(self._call("exec", call, timeout_s))
            except ValidationError as exc:
                raise RunnerError(f"invalid exec reply: {exc}") from exc
            finally:
                self._drop(bundle)
        finally:
            self.git.delete_ref(ref)
        _append_log(log_path, reply)
        return reply

    def rebase(self, workspace: str, branch: str, onto_ref: str, identity: Identity) -> RebaseReply:
        bundle = self.bundle(f"rebase-{workspace}", (f"refs/heads/{branch}", onto_ref))
        call = RebaseCall(
            project=self.project,
            workspace=workspace,
            branch=branch,
            onto_ref=onto_ref,
            bundle=bundle,
            identity=git_identity(identity),
        )
        try:
            reply = RebaseReply.model_validate_json(self._call("rebase", call, call.timeout_s))
        except ValidationError as exc:
            raise RunnerError(f"invalid rebase reply: {exc}") from exc
        finally:
            self._drop(bundle)
        if reply.clean and reply.bundle:
            self.fetch(reply.bundle, f"refs/heads/{branch}", f"refs/heads/{branch}")
        return reply

    def cleanup(self, workspace: str) -> None:
        """Forget R's clone and outbox entries for a workspace; failures are logged, never fatal."""
        try:
            CleanupReply.model_validate_json(
                self._call("cleanup", CleanupCall(project=self.project, workspace=workspace), 60)
            )
        except (RunnerError, ValidationError) as exc:
            log.warning("runner cleanup of %s failed: %s", workspace, exc)

    def sweep(self, keep: Sequence[str]) -> None:
        """Remove R's old workspaces and outbox entries that belong to none of `keep`; never fatal."""
        try:
            call = SweepCall(project=self.project, keep=tuple(keep))
            reply = SweepReply.model_validate_json(self._call("sweep", call, 600))
        except (RunnerError, ValidationError) as exc:
            log.warning("runner sweep failed: %s", exc)
            return
        if reply.removed:
            log.info("removed %d leftover(s) from the runner's work area", reply.removed)
        if reply.failed:
            log.warning(
                "could not remove all of these leftovers in %s: %s",
                self.layout.workspace_root,
                ", ".join(repr(name) for name in reply.failed),
            )


def _append_log(log_path: Path, reply: ExecReply) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as handle:
        for step in reply.steps:
            status = "TIMEOUT" if step.timed_out else f"exit {step.returncode}"
            handle.write(f"$ [{step.name}] (as the runner user)\n{step.output}\n[{status}]\n\n")
        if reply.artifacts_error:
            handle.write(f"artifacts: {reply.artifacts_error}\n\n")
