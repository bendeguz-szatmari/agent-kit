"""Local release build from a tag: gate first, then build, collect artifacts, write manifest, prune."""

from __future__ import annotations

import glob
import os
import shutil
import sqlite3
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path

from agentkit import db
from agentkit.clock import Clock, iso
from agentkit.gate import Gate
from agentkit.gitops import Git
from agentkit.manifest import build_manifest, hash_tree, irregular_entries, write_manifest
from agentkit.procs import Runner
from agentkit.profile import Profile

TOOLCHAIN_PROBES: dict[str, list[str]] = {
    "gradle": ["./gradlew", "--version"],
    "maven": ["mvn", "-v"],
    "npm": ["npm", "--version"],
    "pnpm": ["pnpm", "--version"],
    "yarn": ["yarn", "--version"],
    "node": ["node", "--version"],
    "java": ["java", "-version"],
    "uv": ["uv", "--version"],
    "python": ["python3", "--version"],
    "go": ["go", "version"],
    "cargo": ["cargo", "--version"],
}


class BuildError(RuntimeError):
    pass


@dataclass(frozen=True)
class BuildResult:
    version: str
    artifact_dir: Path
    manifest_sha256: str
    files: dict[str, str]


def tag_for(version: str) -> str:
    return version if version.startswith("v") else f"v{version}"


def collect_artifacts(profile: Profile, checkout: Path, dest: Path) -> list[str]:
    """Copy each build.artifacts entry into dest/<name>; every glob must match at least one path."""
    dest.mkdir(parents=True, exist_ok=True)
    collected: list[str] = []
    for spec in profile.build.artifacts:
        matches = sorted(glob.glob(str(checkout / spec.path), recursive=True))  # noqa: PTH207
        if not matches:
            raise BuildError(f"artifact glob matched nothing: {spec.path}")
        target = dest / spec.name
        if len(matches) == 1 and Path(matches[0]).is_file():
            shutil.copy2(matches[0], target)
        else:
            target.mkdir(parents=True, exist_ok=True)
            for match in matches:
                source = Path(match)
                if source.is_dir():
                    shutil.copytree(
                        source, target / source.name if len(matches) > 1 else target, dirs_exist_ok=True
                    )
                else:
                    shutil.copy2(source, target / source.name)
        collected.append(spec.name)
    return collected


def detect_toolchain(runner: Runner, profile: Profile, cwd: Path) -> dict[str, str]:
    wanted = {profile.stack.build_tool.lower(), *(lang.lower() for lang in profile.stack.languages)}
    versions: dict[str, str] = {}
    for name, argv in TOOLCHAIN_PROBES.items():
        if not any(name in w or w in name for w in wanted):
            continue
        result = runner.run(argv, cwd=cwd, timeout=60)
        if result.ok:
            first = next((line for line in result.output.splitlines() if line.strip()), "")
            versions[name] = first.strip()[:200]
    return versions


def make_read_only(root: Path) -> None:
    for path in [*root.rglob("*"), root]:
        mode = path.stat().st_mode
        path.chmod(mode & ~(stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))


def make_writable(root: Path) -> None:
    for path in [root, *root.rglob("*")]:
        if not path.is_symlink():
            path.chmod(path.stat().st_mode | stat.S_IWUSR)


@dataclass(frozen=True)
class Builder:
    profile: Profile
    git: Git
    runner: Runner
    gate: Gate
    conn: sqlite3.Connection
    clock: Clock
    artifacts_root: Path
    log_dir: Path

    def _run_build(self, checkout: Path, version: str, log_path: Path) -> None:
        command = self.profile.build.command.replace("{version}", version)
        env = {**self.profile.build.env, "AGENTKIT_VERSION": version}
        result = self.runner.run(
            ["bash", "-c", command],
            cwd=checkout,
            env=env,
            timeout=self.profile.build.timeout_minutes * 60,
            log_file=log_path,
        )
        if not result.ok:
            reason = "timed out" if result.timed_out else f"exit {result.returncode}"
            raise BuildError(f"build command {reason}; see {log_path}")

    def build_release(self, version: str) -> BuildResult:
        tag = tag_for(version)
        sha = self.git.tag_commit(tag)
        gate = self.gate.run(sha, subject=f"release:{version}", ref=tag)
        if not gate.passed:
            raise BuildError(f"gate failed on {tag}: {gate.summary}")
        stamp = self.clock.now().strftime("%Y%m%dT%H%M%S")
        log_path = self.log_dir / f"build-{version}-{stamp}.log"
        dest = self.artifacts_root / version
        if dest.exists():
            make_writable(dest)
            shutil.rmtree(dest)
        with tempfile.TemporaryDirectory(prefix="agentkit-build-") as tmp:
            checkout = Path(tmp) / "src"
            self.git.worktree_add_detached(checkout, sha)
            try:
                self._run_build(checkout, version, log_path)
                staging = Path(tmp) / "out"
                collect_artifacts(self.profile, checkout, staging)
                toolchain = detect_toolchain(self.runner, self.profile, checkout)
            finally:
                self.git.worktree_remove(checkout)
            shutil.copytree(staging, dest)
        irregular = irregular_entries(dest)
        if irregular:
            raise BuildError(f"artifacts contain symlinks or special files: {', '.join(irregular)}")
        files = hash_tree(dest)
        manifest = build_manifest(version, tag, sha, iso(self.clock.now()), toolchain, files)
        manifest_sha = write_manifest(dest, manifest)
        make_read_only(dest)
        self.prune()
        return BuildResult(version, dest, manifest_sha, files)

    def trial(self, ref: str) -> tuple[Path, list[str]]:
        """Build ref into a temp dir and list collected artifacts; stores nothing."""
        sha = self.git.rev_parse(ref)
        out = Path(tempfile.mkdtemp(prefix="agentkit-trial-"))
        checkout = out / "src"
        self.git.worktree_add_detached(checkout, sha)
        try:
            self._run_build(checkout, "0.0.0-trial", self.log_dir / f"build-trial-{sha[:12]}.log")
            collect_artifacts(self.profile, checkout, out / "artifacts")
        finally:
            self.git.worktree_remove(checkout)
        listing = sorted(
            f"{p.relative_to(out / 'artifacts')} ({p.stat().st_size} bytes)"
            for p in (out / "artifacts").rglob("*")
            if p.is_file()
        )
        return out / "artifacts", listing

    def protected_versions(self) -> set[str]:
        """Versions currently deployed anywhere plus each environment's rollback target."""
        protected: set[str] = set()
        for env in self.profile.deploy.environments:
            successes = [d.version for d in db.deployments(self.conn, env) if d.result == "success"]
            distinct = list(dict.fromkeys(reversed(successes)))
            protected.update(distinct[:2])
        return protected

    def prune(self) -> list[str]:
        if not self.artifacts_root.is_dir():
            return []
        versions = sorted(
            (p for p in self.artifacts_root.iterdir() if p.is_dir()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        keep = {p.name for p in versions[: self.profile.build.keep_last]} | self.protected_versions()
        removed: list[str] = []
        for path in versions:
            if path.name not in keep:
                make_writable(path)
                shutil.rmtree(path)
                removed.append(path.name)
        return removed


def artifact_dir_for(artifacts_root: Path, version: str) -> Path:
    return Path(os.path.realpath(artifacts_root / version))
