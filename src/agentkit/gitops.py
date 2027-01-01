"""Git operations: worktrees, branches, rebase, push, history inspection (all via argv, no shell)."""

from __future__ import annotations

import io
import os
import shutil
import tarfile
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from agentkit.approvals import CommitIdentity
from agentkit.procs import CommandError, Result, Runner

GIT_TIMEOUT = 300
ASKPASS_BIN = "agentkit-askpass"
# Bundles come from the runner user: verify every object and never follow submodules.
BUNDLE_FETCH_CONFIG = (
    "-c",
    "transfer.fsckObjects=true",
    "-c",
    "fetch.fsckObjects=true",
    "-c",
    "fetch.recurseSubmodules=false",
)


@dataclass(frozen=True)
class Identity:
    name: str
    email: str

    def env(self) -> dict[str, str]:
        return {
            "GIT_AUTHOR_NAME": self.name,
            "GIT_AUTHOR_EMAIL": self.email,
            "GIT_COMMITTER_NAME": self.name,
            "GIT_COMMITTER_EMAIL": self.email,
        }


@dataclass(frozen=True)
class RebaseOutcome:
    ok: bool
    output: str


@dataclass(frozen=True)
class MergeOutcome:
    ok: bool
    problem: str = ""


@dataclass(frozen=True)
class Git:
    runner: Runner
    repo: Path
    remote: str = "origin"
    push_env: tuple[tuple[str, str], ...] = ()

    def _run(
        self,
        *args: str,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        check: bool = True,
        stdin: str | None = None,
    ) -> Result:
        full_env = {"GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C", **(env or {})}
        return self.runner.run(
            ["git", *args], cwd=cwd or self.repo, env=full_env, timeout=GIT_TIMEOUT, check=check, stdin=stdin
        )

    def out(self, *args: str, cwd: Path | None = None) -> str:
        return self._run(*args, cwd=cwd).stdout.strip()

    # --- refs & content ---------------------------------------------------------------------------

    def fetch(self) -> None:
        self._run("fetch", "--prune", "--tags", self.remote, env=dict(self.push_env))

    def remote_ref(self, branch: str) -> str:
        return f"{self.remote}/{branch}"

    def rev_parse(self, ref: str, cwd: Path | None = None) -> str:
        return self.out("rev-parse", "--verify", f"{ref}^{{commit}}", cwd=cwd)

    def ref_exists(self, ref: str) -> bool:
        return self._run("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False).ok

    def show_file(self, ref: str, path: str) -> str | None:
        result = self._run("show", f"{ref}:{path}", check=False)
        return result.stdout if result.ok else None

    def show_bytes(self, ref: str, path: str) -> bytes | None:
        """A file's exact bytes at ref (binary-safe, unlike show_file), or None when it does not exist."""
        with tempfile.TemporaryDirectory(prefix="agentkit-blob-") as tmp:
            archive = Path(tmp) / "blob.tar"
            if not self._run("archive", "--format=tar", f"--output={archive}", ref, "--", path, check=False).ok:
                return None
            with tarfile.open(archive) as tar:
                member = next((m for m in tar.getmembers() if m.isfile() and m.name == path), None)
                handle = tar.extractfile(member) if member is not None else None
                return handle.read() if handle is not None else None

    def blob_sha(self, ref: str, path: str) -> str:
        result = self._run("rev-parse", "--verify", "--quiet", f"{ref}:{path}", check=False)
        return result.stdout.strip() if result.ok else ""

    def list_dir(self, ref: str, directory: str) -> list[str]:
        result = self._run("ls-tree", "--name-only", f"{ref}:{directory}", check=False)
        return [line for line in result.stdout.splitlines() if line] if result.ok else []

    def read_dir(self, ref: str, directory: str, suffix: str = ".md") -> dict[str, str]:
        files: dict[str, str] = {}
        for name in self.list_dir(ref, directory):
            if name.endswith(suffix):
                content = self.show_file(ref, f"{directory}/{name}")
                if content is not None:
                    files[name] = content
        return files

    def path_identities(self, ref: str, path: str) -> list[CommitIdentity]:
        """Every commit reachable from ref that touched path (newest first), following renames."""
        result = self._run("log", "--format=%H%x1f%ae%x1f%ce", "--follow", ref, "--", path, check=False)
        return [_identity(line) for line in result.stdout.splitlines() if line.count("\x1f") == 2]

    def first_parent_shas(self, ref: str) -> frozenset[str]:
        """Commits on ref's first-parent chain (direct commits and merge/squash commits, not merged-in ones)."""
        result = self._run("rev-list", "--first-parent", ref, check=False)
        return frozenset(line for line in result.stdout.split() if line) if result.ok else frozenset()

    def commits_touching_since(self, ref: str, path: str, since_iso: str) -> list[CommitIdentity]:
        result = self._run(
            "log", "--format=%H%x1f%ae%x1f%ce", f"--since={since_iso}", ref, "--", path, check=False
        )
        return [_identity(line) for line in result.stdout.splitlines() if line.count("\x1f") == 2]

    def commits_touching_after_blob(self, ref: str, path: str, blob: str) -> list[CommitIdentity]:
        """Commits on ref that touched path after it last had content `blob` (newest first).

        Unlike a `--since` date filter this has no clock-granularity or clock-skew edge cases.
        """
        result = self._run("log", "--format=%H%x1f%ae%x1f%ce", ref, "--", path, check=False)
        commits: list[CommitIdentity] = []
        for line in result.stdout.splitlines():
            if line.count("\x1f") != 2:
                continue
            commit = _identity(line)
            if self.blob_sha(commit.sha, path) == blob:
                break
            commits.append(commit)
        return commits

    def branch_identities(self, base: str, head: str) -> list[CommitIdentity]:
        result = self._run("log", "--format=%H%x1f%ae%x1f%ce", f"{base}..{head}", check=False)
        return [_identity(line) for line in result.stdout.splitlines() if line.count("\x1f") == 2]

    def changed_paths(self, base: str, head: str) -> list[str]:
        merge_base = self.merge_base(base, head)
        return [p for p in self.out("diff", "--name-only", merge_base, head).splitlines() if p]

    def merge_base(self, a: str, b: str) -> str:
        return self.out("merge-base", a, b)

    def is_ancestor(self, ancestor: str, descendant: str) -> bool:
        return self._run("merge-base", "--is-ancestor", ancestor, descendant, check=False).ok

    def head_branch(self) -> str:
        """Short name of the branch HEAD points to ('' when detached or unknown)."""
        return self._run("symbolic-ref", "--quiet", "--short", "HEAD", check=False).stdout.strip()

    def tag_commit(self, tag: str) -> str:
        return self.rev_parse(f"refs/tags/{tag}")

    # --- branches & bundles (the orchestrator never checks out agent work) -----------------------------

    def set_branch(self, branch: str, start: str) -> None:
        self._run("branch", "-f", branch, start)

    def move_branch(self, old: str, new: str) -> None:
        self._run("branch", "-M", old, new)

    def update_ref(self, ref: str, sha: str) -> None:
        self._run("update-ref", ref, sha)

    def delete_ref(self, ref: str) -> None:
        self._run("update-ref", "-d", ref, check=False)

    def local_branches(self, pattern: str) -> list[str]:
        out = self.out("for-each-ref", "--format=%(refname:short)", f"refs/heads/{pattern}")
        return [line for line in out.splitlines() if line]

    def bundle_create(self, path: Path, refs: tuple[str, ...]) -> None:
        self._run("bundle", "create", "-q", str(path), *refs)

    def fetch_bundle(self, path: Path, refspec: str) -> None:
        """Fetch one refspec from a bundle file: data only, nothing in it is executed."""
        self._run(*BUNDLE_FETCH_CONFIG, "fetch", "-q", "--no-tags", "--no-write-fetch-head", str(path), refspec)

    def commit_file(self, branch: str, path: str, content: str, message: str, identity: Identity) -> str:
        """Commit one file onto a branch without a checkout (temporary index + plumbing)."""
        parent = self.rev_parse(f"refs/heads/{branch}")
        with tempfile.TemporaryDirectory(prefix="agentkit-index-") as tmp:
            env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
            self._run("read-tree", parent, env=env)
            blob = self._run("hash-object", "-w", "--stdin", stdin=content).stdout.strip()
            self._run("update-index", "--add", "--cacheinfo", f"100644,{blob},{path}", env=env)
            tree = self._run("write-tree", env=env).stdout.strip()
        sha = self._run("commit-tree", tree, "-p", parent, "-m", message, env=identity.env()).stdout.strip()
        self._run("update-ref", f"refs/heads/{branch}", sha, parent)
        return sha

    def commit_tree_with(
        self, parent: str, files: Mapping[str, str | bytes | None], message: str, identity: Identity
    ) -> str | None:
        """A commit of `parent` with `files` written (None: deleted), without a checkout or moving any ref.
        None when the tree would not change."""
        with tempfile.TemporaryDirectory(prefix="agentkit-index-") as tmp:
            env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
            self._run("read-tree", parent, env=env)
            for path, content in files.items():
                if content is None:
                    self._run("update-index", "--force-remove", "--", path, env=env)
                    continue
                blob_file = Path(tmp) / "blob"
                blob_file.write_bytes(content.encode("utf-8") if isinstance(content, str) else content)
                blob = self.out("hash-object", "-w", "--", str(blob_file))
                self._run("update-index", "--add", "--cacheinfo", f"100644,{blob},{path}", env=env)
            tree = self._run("write-tree", env=env).stdout.strip()
        if tree == self.out("rev-parse", f"{parent}^{{tree}}"):
            return None
        return self._run("commit-tree", tree, "-p", parent, "-m", message, env=identity.env()).stdout.strip()

    def merge_into(self, branch: str, other: str, message: str, identity: Identity) -> MergeOutcome:
        """Merge `other` into a local branch without a checkout. The branch moves only when the merge is clean."""
        ours, theirs = self.rev_parse(f"refs/heads/{branch}"), self.rev_parse(other)
        if self.is_ancestor(theirs, ours):
            return MergeOutcome(True)
        result = self._run("merge-tree", "--write-tree", "--name-only", "--no-messages", ours, theirs, check=False)
        tree, *files = result.stdout.splitlines() or [""]
        if result.returncode == 1 and files:
            return MergeOutcome(False, f"conflicts in {', '.join(files[:10])}")
        if not result.ok:  # e.g. git older than 2.38, which has no `merge-tree --write-tree`
            return MergeOutcome(
                False, f"git merge-tree failed (it needs git 2.38 or newer): {result.output[-300:]}"
            )
        commit = self._run(
            "commit-tree", tree, "-p", ours, "-p", theirs, "-m", message, env=identity.env()
        ).stdout.strip()
        self._run("update-ref", f"refs/heads/{branch}", commit, ours)
        return MergeOutcome(True)

    def push_branch(self, branch: str, force_with_lease_sha: str | None = None) -> None:
        args = ["push", self.remote, f"refs/heads/{branch}:refs/heads/{branch}"]
        if force_with_lease_sha is not None:
            args.insert(1, f"--force-with-lease=refs/heads/{branch}:{force_with_lease_sha}")
        self._run(*args, env=dict(self.push_env))

    # --- worktrees -------------------------------------------------------------------------------

    def worktree_add(self, path: Path, branch: str, start: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._run("worktree", "add", "-B", branch, str(path), start)

    def worktree_add_existing(self, path: Path, branch: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._run("worktree", "add", str(path), branch)

    def worktree_add_detached(self, path: Path, ref: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._run("worktree", "add", "--detach", str(path), ref)

    def worktree_remove(self, path: Path) -> None:
        if path.exists():
            self._run("worktree", "remove", "--force", str(path), check=False)
        if path.exists():
            shutil.rmtree(path, ignore_errors=True)
        self._run("worktree", "prune", check=False)

    def delete_branch(self, branch: str) -> None:
        self._run("branch", "-D", branch, check=False)

    def rename_branch(self, worktree: Path, new: str) -> None:
        self._run("branch", "-M", new, cwd=worktree)

    # --- commits ----------------------------------------------------------------------------------

    def commit_all(self, worktree: Path, message: str, identity: Identity, paths: tuple[str, ...] = ()) -> bool:
        """Stage (all or given paths) and commit; returns False when there was nothing to commit."""
        self._run("add", "-A", *(["--", *paths] if paths else []), cwd=worktree)
        if self._run("diff", "--cached", "--quiet", cwd=worktree, check=False).ok:
            return False
        self._run("commit", "--no-verify", "-m", message, cwd=worktree, env=identity.env())
        return True

    def head(self, worktree: Path) -> str:
        return self.rev_parse("HEAD", cwd=worktree)

    def current_branch(self, worktree: Path) -> str:
        return self.out("rev-parse", "--abbrev-ref", "HEAD", cwd=worktree)

    def is_clean(self, worktree: Path) -> bool:
        return not self.out("status", "--porcelain", cwd=worktree)

    def reset_hard(self, worktree: Path, ref: str) -> None:
        self._run("reset", "--hard", ref, cwd=worktree)
        self._run("clean", "-fdq", cwd=worktree)

    # --- rebase / push ----------------------------------------------------------------------------

    def rebase(self, worktree: Path, onto: str, identity: Identity) -> RebaseOutcome:
        result = self._run("rebase", onto, cwd=worktree, env=identity.env(), check=False)
        if result.ok:
            return RebaseOutcome(True, result.output)
        return RebaseOutcome(False, result.output)

    def rebase_abort(self, worktree: Path) -> None:
        self._run("rebase", "--abort", cwd=worktree, check=False)

    def rebase_in_progress(self, worktree: Path) -> bool:
        git_dir = Path(self.out("rev-parse", "--git-dir", cwd=worktree))
        git_dir = git_dir if git_dir.is_absolute() else worktree / git_dir
        return (git_dir / "rebase-merge").exists() or (git_dir / "rebase-apply").exists()

    def push(self, worktree: Path, branch: str, force_with_lease_sha: str | None = None) -> None:
        args = ["push", self.remote, f"HEAD:refs/heads/{branch}"]
        if force_with_lease_sha is not None:
            args.insert(1, f"--force-with-lease=refs/heads/{branch}:{force_with_lease_sha}")
        self._run(*args, cwd=worktree, env=dict(self.push_env))

    def push_ref(self, refspec: str, env: dict[str, str] | None = None) -> None:
        self._run("push", self.remote, refspec, env={**dict(self.push_env), **(env or {})})

    def create_annotated_tag(self, tag: str, sha: str, message: str, identity: Identity | None) -> None:
        self._run("tag", "-a", tag, sha, "-m", message, env=identity.env() if identity else None)

    # --- export -------------------------------------------------------------------------------------

    def export_dir(self, ref: str, directory: str, dest: Path) -> Path:
        """Extract `directory` at `ref` into dest (via git archive), returning dest/directory."""
        dest.mkdir(parents=True, exist_ok=True)
        tar_path = dest / ".export.tar"
        result = self.runner.run(
            ["git", "archive", "--format=tar", "-o", str(tar_path), ref, "--", directory],
            cwd=self.repo,
            timeout=GIT_TIMEOUT,
        )
        if not result.ok:
            raise CommandError(result)
        try:
            _safe_extract(tar_path.read_bytes(), dest)
        finally:
            tar_path.unlink(missing_ok=True)
        return dest / directory


def _identity(line: str) -> CommitIdentity:
    sha, author, committer = line.split("\x1f")
    return CommitIdentity(sha=sha, author_email=author, committer_email=committer)


def _safe_extract(data: bytes, dest: Path) -> None:
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        archive.extractall(dest, filter="data")


def askpass_env(token_env: str, username: str = "oauth2") -> dict[str, str]:
    """Env for HTTPS pushes: git asks agentkit-askpass, which answers `username` and the token from token_env."""
    askpass = shutil.which(ASKPASS_BIN) or ASKPASS_BIN
    return {
        "GIT_ASKPASS": askpass,
        "AGENTKIT_TOKEN_ENV": token_env,
        "AGENTKIT_GIT_USERNAME": username,
        "GIT_TERMINAL_PROMPT": "0",
    } | ({token_env: os.environ[token_env]} if token_env in os.environ else {})
