"""Runner-side work (runs as the runner user R): clones fed from bundles, command steps, artifact outbox.

Everything here lives in R's own area (`Layout.workspace_root`). The only thing read outside it is a
bundle file inside the exchange dir, named (never given as a path) by the request.

The wrapper's own commands (git, and the `bash` that starts each step) are resolved once from a fixed
system PATH, never from R's PATH (R can write ~/.local/bin). The wrapper's git ignores global/system
config and hooks; R's ~/.local/bin is only on the PATH the steps and agents themselves get.
"""

from __future__ import annotations

import contextlib
import functools
import glob
import logging
import os
import secrets
import shutil
import signal
import stat
import subprocess
import tempfile
import time
from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from agentkit.artifactstore import ArtifactError, copy_file_nofollow, copy_tree_nofollow
from agentkit.guard import QA_LOGS
from agentkit.runnerproto import (
    ADMIN_DIR,
    MAX_OUTPUT_CHARS,
    MAX_REPORT_BYTES,
    MAX_SPEC_FILE_BYTES,
    MAX_SPEC_FILES,
    REPORT_RE,
    ArtifactGlob,
    GitIdentity,
    Layout,
    RequestError,
    StepReply,
    StepSpec,
)

log = logging.getLogger(__name__)
GIT_TIMEOUT = 600
KILL_GRACE_SECONDS = 5
DIR_MODES = {"root": 0o711, "work": 0o700, "outbox": 0o755}
MAX_REPORTS = 20
# Below the runner root, next to the project directories (a project name never starts with a dot).
TEMP_DIR = ".tmp"
STALE_AGE_SECONDS = 2 * 24 * 3600  # longer than any run
INCOMING_REF = "refs/agentkit/incoming"
ADMIN_REF = "refs/agentkit/admin"
SPECS_PREFIX = "specs/"
ADMIN_GIT_SUFFIX = ".admin.git"
ADMIN_FILES = ("agents.json", "settings.json")
SYSTEM_PATH = "/usr/bin:/bin"
WRAPPER_GIT_ENV = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", "PATH": SYSTEM_PATH}
WRAPPER_GIT_CONFIG = ("-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false")


@functools.cache
def system_binary(name: str) -> str:
    """Absolute path of a system tool from SYSTEM_PATH (falls back to /usr/bin/<name>, which then fails
    with "executable not found" instead of running something from R's PATH)."""
    return shutil.which(name, path=SYSTEM_PATH) or f"/usr/bin/{name}"


class RunnerWorkError(RuntimeError):
    """A git or file operation in R's area failed (reported as a runner failure, exit 1)."""


@dataclass(frozen=True)
class Completed:
    returncode: int
    output: str
    timed_out: bool

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out


def run_command(argv: Sequence[str], cwd: Path, env: Mapping[str, str], timeout: float) -> Completed:
    """Run argv in its own session; on timeout kill the whole process group."""
    try:
        process = subprocess.Popen(
            list(argv),
            cwd=cwd,
            env=dict(env),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            start_new_session=True,
        )
    except FileNotFoundError as exc:
        return Completed(127, f"executable not found: {exc.filename}", False)
    try:
        output, _ = process.communicate(timeout=max(timeout, 0.1))
        return Completed(process.returncode, output, False)
    except subprocess.TimeoutExpired:
        _kill_group(process)
        try:
            output, _ = process.communicate(timeout=KILL_GRACE_SECONDS)
        except subprocess.TimeoutExpired:  # a daemonized grandchild still holds the pipe
            process.kill()
            output = ""
        return Completed(124, output, True)


def _kill_group(process: subprocess.Popen[str]) -> None:
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGKILL)


def tail(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    return text if len(text) <= limit else text[-limit:]


def remove_tree(path: Path) -> None:
    """rmtree that also removes read-only directories (build tools like to create them)."""
    if path.is_symlink() or path.is_file():
        path.unlink()
        return
    if not path.exists():
        return
    path.chmod(stat.S_IRWXU)
    for dirpath, dirnames, _files in os.walk(path):
        for name in dirnames:
            child = Path(dirpath) / name
            if not child.is_symlink():
                child.chmod(stat.S_IRWXU)
    shutil.rmtree(path)


def remove_what_is_possible(path: Path) -> bool:
    """remove_tree that skips what this user may not delete (containers may leave files that only their own
    users can delete) instead of stopping there; True when nothing is left."""
    if not stat.S_ISDIR(path.lstat().st_mode):
        path.unlink()
        return True
    with contextlib.suppress(OSError):
        path.chmod(stat.S_IRWXU)
    for dirpath, dirnames, _files in os.walk(path):
        for name in dirnames:
            child = Path(dirpath) / name
            if not child.is_symlink():
                with contextlib.suppress(OSError):
                    child.chmod(stat.S_IRWXU)
    shutil.rmtree(path, ignore_errors=True)
    return not path.exists()


@contextlib.contextmanager
def run_temp_dir(runner_root: Path, env: Mapping[str, str]) -> Iterator[dict[str, str]]:
    """`env` with a temp dir of this run's own below the runner root, removed at the end.

    Agents and builds download and unpack a lot: that belongs on the disk chosen for the runner root, not in
    /tmp on the system disk. A TMPDIR that is set already (the admin's env_file) wins. Cleaning up never fails
    the run: containers may leave files that only their own users can delete.
    """
    if "TMPDIR" in env:
        yield dict(env)
        return
    parent = runner_root / TEMP_DIR
    parent.mkdir(mode=0o700, exist_ok=True)
    _remove_stale_temp_dirs(parent)
    path = Path(tempfile.mkdtemp(prefix="run-", dir=parent))
    try:
        yield {**env, "TMPDIR": str(path), "CLAUDE_CODE_TMPDIR": env.get("CLAUDE_CODE_TMPDIR", str(path))}
    finally:
        _remove_temp_dir(path)


def _remove_stale_temp_dirs(parent: Path) -> None:
    """What killed runs left behind."""
    limit = time.time() - STALE_AGE_SECONDS
    for path in parent.glob("run-*"):
        with contextlib.suppress(FileNotFoundError):
            if path.lstat().st_mtime < limit:
                _remove_temp_dir(path)


def _remove_temp_dir(path: Path) -> None:
    try:
        remove_tree(path)
    except OSError as exc:
        log.warning("could not remove all of the temp dir %s: %s", path, exc)


@dataclass(frozen=True)
class Workspace:
    layout: Layout
    env: Mapping[str, str]  # from-scratch base env for every child

    def prepare(self) -> None:
        for key, path in (("root", self.layout.workspace_root), ("work", self.layout.work)):
            path.mkdir(mode=DIR_MODES[key], parents=key == "root", exist_ok=True)
            path.chmod(DIR_MODES[key])
        self.layout.outbox.mkdir(mode=DIR_MODES["outbox"], exist_ok=True)
        self.layout.outbox.chmod(DIR_MODES["outbox"])

    def git(
        self, cwd: Path, *args: str, extra_env: Mapping[str, str] | None = None, check: bool = True
    ) -> Completed:
        env = {**self.env, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C", **(extra_env or {}), **WRAPPER_GIT_ENV}
        result = run_command([system_binary("git"), *WRAPPER_GIT_CONFIG, *args], cwd, env, GIT_TIMEOUT)
        if check and not result.ok:
            raise RunnerWorkError(
                f"git {' '.join(args[:3])} failed ({result.returncode}): {result.output[-2000:]}"
            )
        return result

    def bundle_path(self, name: str) -> Path:
        """The named bundle in the exchange dir; must be a regular file, not a symlink."""
        path = self.layout.exchange / name
        try:
            info = path.lstat()
        except OSError as exc:
            raise RequestError(f"bundle {name} not found in the exchange dir") from exc
        if not stat.S_ISREG(info.st_mode):
            raise RequestError(f"bundle {name} is not a regular file")
        return path

    def sync_clone(self, workspace: str, bundle: str, branch: str, extra_refs: tuple[str, ...] = ()) -> Path:
        """Point the workspace clone's branch at the bundle's tip (creating the clone on first use)."""
        source = self.bundle_path(bundle)
        clone = self.layout.clone(workspace)
        if not (clone / ".git").is_dir():
            remove_tree(clone)
            self.git(self.layout.work, "init", "-q", str(clone))
        os.utime(clone)  # in use again: not a leftover for sweep()
        self.git(clone, "rebase", "--abort", check=False)
        refspecs = [f"+refs/heads/{branch}:{INCOMING_REF}", *(f"+{ref}:{ref}" for ref in extra_refs)]
        self.git(clone, "fetch", "-q", "--no-tags", "--update-head-ok", str(source), *refspecs)
        self.git(clone, "checkout", "-q", "-f", "-B", branch, INCOMING_REF)
        self.git(clone, "clean", "-fdq")
        self.prepare_qa_logs(clone)
        return clone

    def prepare_qa_logs(self, clone: Path) -> None:
        """QA's logs stay out of git, and none is left from an earlier run. A tracked file is the project's own."""
        exclude_from_git(clone, *sorted(QA_LOGS))
        tracked = self.git(clone, "ls-files", "--", *sorted(QA_LOGS)).output.split()
        for name in QA_LOGS.difference(tracked):
            if (clone / name).is_symlink() or (clone / name).is_file():
                (clone / name).unlink()

    def existing_clone(self, workspace: str) -> Path:
        clone = self.layout.clone(workspace)
        if not (clone / ".git").is_dir():
            raise RequestError(f"no clone for workspace {workspace} (send a bundle first)")
        return clone

    def rebase_in_progress(self, clone: Path) -> bool:
        git_dir = clone / ".git"
        return (git_dir / "rebase-merge").exists() or (git_dir / "rebase-apply").exists()

    def commit_leftovers(self, clone: Path, identity: GitIdentity, message: str) -> None:
        self.git(clone, "add", "-A")
        if self.git(clone, "diff", "--cached", "--quiet", check=False).ok:
            return
        self.git(clone, "commit", "-q", "--no-verify", "-m", message, extra_env=identity.env())

    def write_bundle(self, clone: Path, branch: str, name: str) -> str:
        target = self.layout.outbox / name
        target.unlink(missing_ok=True)
        self.git(clone, "bundle", "create", "-q", str(target), f"refs/heads/{branch}")
        target.chmod(0o644)
        return name

    # --- admin repo mode -----------------------------------------------------------------------------

    def admin_git_dir(self, workspace: str) -> Path:
        return self.layout.work / f"{workspace}{ADMIN_GIT_SUFFIX}"

    def admin_file(self, workspace: str, name: str) -> Path:
        """Per-workspace files next to (never inside) the clone: the agents and settings for claude."""
        return self.layout.work / f"{workspace}.{name}"

    def _admin_git(self, workspace: str, clone: Path, *args: str, check: bool = True) -> Completed:
        git_dir = self.admin_git_dir(workspace)
        work_tree = clone / ADMIN_DIR
        return self.git(
            clone, "-c", "core.bare=false", f"--git-dir={git_dir}", f"--work-tree={work_tree}", *args, check=check
        )

    def materialize_admin(self, clone: Path, workspace: str, bundle: str, ref: str) -> Path:
        """Check the admin snapshot out into <clone>/.agentkit (its git dir lives outside the clone) and keep
        that folder out of the clone's git status."""
        source = self.bundle_path(bundle)
        git_dir = self.admin_git_dir(workspace)
        remove_tree(git_dir)
        self.git(self.layout.work, "init", "-q", "--bare", str(git_dir))
        self.git(git_dir, "fetch", "-q", "--no-tags", str(source), f"+{ref}:{ADMIN_REF}")
        self.git(git_dir, "symbolic-ref", "HEAD", ADMIN_REF)
        target = clone / ADMIN_DIR
        remove_tree(target)
        target.mkdir(mode=0o700)
        self._admin_git(workspace, clone, "read-tree", ADMIN_REF)
        self._admin_git(workspace, clone, "checkout-index", "-a", "-f")
        exclude_from_git(clone, f"/{ADMIN_DIR}/")
        return target

    def export_specs(self, clone: Path, workspace: str) -> tuple[str | None, tuple[str, ...], tuple[str, ...]]:
        """What the agent changed under .agentkit/specs/: changed regular files are copied to the outbox dir
        <workspace>-specs/ (at their specs/... paths); returns (outbox name, changed, deleted). Anything else
        under .agentkit/ is ignored, as are symlinks, special files and files over the size cap."""
        status = self._admin_git(
            workspace, clone, "status", "--porcelain", "-z", "--untracked-files=all", "--no-renames", "--", "specs"
        ).output
        name = f"{workspace}-specs"
        outbox = self.layout.outbox / name
        remove_tree(outbox)
        source_root = clone / ADMIN_DIR
        changed: list[str] = []
        deleted: list[str] = []
        for entry in status.split("\0"):
            if len(entry) < 4 or len(changed) + len(deleted) >= MAX_SPEC_FILES:
                continue
            code, rel = entry[:2], entry[3:]
            if not rel.startswith(SPECS_PREFIX) or ".." in Path(rel).parts:
                continue
            if code[1] == "D":
                deleted.append(rel)
                continue
            source = source_root / rel
            info = source.lstat()
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_size > MAX_SPEC_FILE_BYTES
                or not inside(source, source_root)
            ):
                continue
            target = outbox / rel
            target.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
            copy_file_nofollow(source, target)
            changed.append(rel)
        if not changed:
            remove_tree(outbox)
        return (name if changed else None), tuple(changed), tuple(deleted)

    def remove_admin(self, clone: Path) -> None:
        remove_tree(clone / ADMIN_DIR)

    def cleanup(self, workspace: str) -> bool:
        clone = self.layout.clone(workspace)
        existed = clone.exists()
        remove_tree(clone)
        remove_tree(self.admin_git_dir(workspace))
        for name in ADMIN_FILES:
            self.admin_file(workspace, name).unlink(missing_ok=True)
        for entry in self.layout.outbox.glob(f"{workspace}-*"):
            remove_tree(entry)
        return existed

    def sweep(self, keep: Collection[str]) -> tuple[int, tuple[str, ...]]:
        """Remove what failed cleanups and killed runs left in work/ and outbox/: entries that belong to no
        workspace in `keep` and are older than any run (`agentctl` may be using a newer one right now).
        Returns how many entries were removed, and the ones that are still (partly) there."""
        kept = frozenset(keep)
        prefixes = tuple(f"{name}-" for name in kept)
        entries = [p for p in _entries(self.layout.work) if _workspace_of(p.name) not in kept]
        entries += [p for p in _entries(self.layout.outbox) if not p.name.startswith(prefixes)]
        limit = time.time() - STALE_AGE_SECONDS
        removed = 0
        failed: list[str] = []
        for path in entries:
            name = os.fsencode(path.relative_to(self.layout.workspace_root)).decode("utf-8", "replace")
            try:
                info = path.lstat()
                if info.st_mtime >= limit:
                    continue
                gone = remove_what_is_possible(path)
                if not gone:  # removing a part made it look new: keep its age, so the next run tries again
                    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
            except FileNotFoundError:
                continue
            except OSError as exc:
                log.warning("could not remove the leftover %s: %s", path, exc)
                failed.append(name)
                continue
            if gone:
                removed += 1
            else:
                failed.append(name)
        return removed, tuple(failed)


def _entries(directory: Path) -> list[Path]:
    return sorted(directory.iterdir()) if directory.is_dir() else []


def _workspace_of(name: str) -> str:
    """The workspace an entry of work/ belongs to: its clone, or a file or git dir next to the clone."""
    for suffix in (ADMIN_GIT_SUFFIX, *(f".{file}" for file in ADMIN_FILES)):
        if name.endswith(suffix):
            return name.removesuffix(suffix)
    return name


def inside(path: Path, root: Path) -> bool:
    """path (resolved, following symlinks) stays within root."""
    return path.resolve().is_relative_to(root.resolve())


def exclude_from_git(clone: Path, *patterns: str) -> None:
    """Keep the patterns out of the clone's git status, without changing the repository's own .gitignore."""
    exclude = clone / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    text = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
    missing = [p for p in patterns if p not in text.splitlines()]
    if missing:
        separator = "" if not text or text.endswith("\n") else "\n"
        exclude.write_text(text + separator + "".join(f"{p}\n" for p in missing), encoding="utf-8")


def remove_paths(clone: Path, paths: Sequence[str]) -> None:
    for rel in paths:
        target = clone / rel
        if not inside(target.parent, clone):
            continue
        if target.is_symlink() or target.is_file():
            target.unlink()


def collect_reports(clone: Path) -> dict[str, str]:  # clone: or its .agentkit/ in admin repo mode
    """Small regular `.agents/reports/*.md` files written by the agent (the deployer's report), removed
    after reading so a later run does not resend them."""
    directory = clone / ".agents" / "reports"
    if directory.is_symlink() or not directory.is_dir() or not inside(directory, clone):
        return {}
    reports: dict[str, str] = {}
    for path in sorted(directory.iterdir()):
        if len(reports) >= MAX_REPORTS or not REPORT_RE.match(path.name):
            continue
        info = path.lstat()
        if stat.S_ISDIR(info.st_mode):
            continue
        if stat.S_ISREG(info.st_mode) and info.st_size <= MAX_REPORT_BYTES:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
            with os.fdopen(fd, "rb") as handle:
                reports[path.name] = handle.read(MAX_REPORT_BYTES).decode("utf-8", errors="replace")
        path.unlink()
    return reports


# --- exec ------------------------------------------------------------------------------------------------


def checkout_commit(ws: Workspace, bundle: str, ref: str, commit: str) -> Path:
    checkout = ws.layout.work / f"exec-{secrets.token_hex(6)}"
    ws.git(ws.layout.work, "init", "-q", str(checkout))
    ws.git(checkout, "fetch", "-q", "--no-tags", str(ws.bundle_path(bundle)), f"+{ref}:{INCOMING_REF}")
    head = ws.git(checkout, "rev-parse", "--verify", f"{INCOMING_REF}^{{commit}}").output.strip()
    if head != commit:
        raise RequestError(f"bundle ref {ref} is {head}, not the requested commit {commit}")
    ws.git(checkout, "checkout", "-q", "--detach", commit)
    return checkout


def run_steps(
    steps: Sequence[StepSpec], checkout: Path, env: Mapping[str, str], timeout_s: float
) -> tuple[StepReply, ...]:
    """Run steps in order via `bash -c`; stop at the first failing non-optional step or the deadline."""
    deadline = time.monotonic() + timeout_s
    replies: list[StepReply] = []
    for step in steps:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            replies.append(StepReply(name=step.name, returncode=124, timed_out=True, duration_s=0.0,
                                     output="timeout exhausted"))  # fmt: skip
            break
        started = time.monotonic()
        result = run_command([system_binary("bash"), "-c", step.command], checkout, env, remaining)
        reply = StepReply(
            name=step.name,
            returncode=result.returncode,
            timed_out=result.timed_out,
            duration_s=round(time.monotonic() - started, 2),
            output=tail(result.output),
        )
        replies.append(reply)
        if not reply.ok and not step.optional:
            break
    return tuple(replies)


def collect_artifacts(checkout: Path, specs: Sequence[ArtifactGlob], dest: Path) -> None:
    """Copy each glob's matches into dest/<name>: regular files and directories only, never through a
    symlink and never from outside the checkout. Every glob must match."""
    root = checkout.resolve()
    remove_tree(dest)
    dest.mkdir(mode=0o755)
    for spec in specs:
        matches = sorted(glob.glob(str(checkout / spec.path), recursive=True))  # noqa: PTH207
        if not matches:
            raise ArtifactError(f"artifact glob matched nothing: {spec.path}")
        sources = [_inside(Path(m), root) for m in matches]
        target = dest / spec.name
        if len(sources) == 1:
            _copy_entry(sources[0], target)
            continue
        target.mkdir(mode=0o755)
        for source in sources:
            if not (target / source.name).exists():
                _copy_entry(source, target / source.name)


def _inside(path: Path, root: Path) -> Path:
    if path.is_symlink():
        raise ArtifactError(f"artifact {path.name} is a symlink")
    if not inside(path, root):
        raise ArtifactError(f"artifact {path} resolves outside the checkout")
    return path


def _copy_entry(source: Path, target: Path) -> None:
    mode = source.lstat().st_mode
    if stat.S_ISDIR(mode):
        copy_tree_nofollow(source, target)
    elif stat.S_ISREG(mode):
        copy_file_nofollow(source, target)
    else:
        raise ArtifactError(f"artifact {source.name} is not a regular file or directory")
