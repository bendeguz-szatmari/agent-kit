"""Release build from a tag: gate first, then build as the runner user, import artifacts, manifest, prune."""

from __future__ import annotations

import os
import shutil
import sqlite3
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path

from agentkit import db
from agentkit.artifactstore import ArtifactError
from agentkit.clock import Clock, iso
from agentkit.gate import Gate
from agentkit.gitops import Git
from agentkit.manifest import build_manifest, hash_tree, irregular_entries, write_manifest
from agentkit.profile import Profile
from agentkit.runnerclient import RunnerClient, RunnerError
from agentkit.runnerproto import ArtifactGlob, ExecReply, StepSpec

TOOLCHAIN_PROBES: dict[str, str] = {
    "gradle": "./gradlew --version",
    "maven": "mvn -v",
    "npm": "npm --version",
    "pnpm": "pnpm --version",
    "yarn": "yarn --version",
    "node": "node --version",
    "java": "java -version",
    "uv": "uv --version",
    "python": "python3 --version",
    "go": "go version",
    "cargo": "cargo --version",
}
BUILD_STEP = "build"
PROBE_PREFIX = "probe-"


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


def probe_steps(profile: Profile) -> list[StepSpec]:
    wanted = {profile.stack.build_tool.lower(), *(lang.lower() for lang in profile.stack.languages)}
    return [
        StepSpec(name=f"{PROBE_PREFIX}{name}", command=command, optional=True)
        for name, command in TOOLCHAIN_PROBES.items()
        if any(name in w or w in name for w in wanted)
    ]


def toolchain_from(reply: ExecReply) -> dict[str, str]:
    versions: dict[str, str] = {}
    for step in reply.steps:
        if step.name.startswith(PROBE_PREFIX) and step.ok:
            first = next((line for line in step.output.splitlines() if line.strip()), "")
            versions[step.name.removeprefix(PROBE_PREFIX)] = first.strip()[:200]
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
    client: RunnerClient
    gate: Gate
    conn: sqlite3.Connection
    clock: Clock
    artifacts_root: Path
    log_dir: Path

    def _build(self, sha: str, version: str, log_path: Path, outbox: str, dest: Path) -> ExecReply:
        """Build sha as the runner user and copy the declared artifacts (no symlinks) into dest."""
        steps = [
            StepSpec(name=BUILD_STEP, command=self.profile.build_section.command.replace("{version}", version)),
            *probe_steps(self.profile),
        ]
        artifacts = [ArtifactGlob(path=a.path, name=a.name) for a in self.profile.build_section.artifacts]
        try:
            reply = self.client.exec(
                "build",
                sha,
                steps,
                self.profile.build_section.timeout_minutes * 60,
                log_path,
                env={**self.profile.build_section.env, "AGENTKIT_VERSION": version},
                artifacts=artifacts,
                outbox_name=outbox,
            )
        except RunnerError as exc:
            raise BuildError(f"build runner failed: {exc}") from exc
        build = next((s for s in reply.steps if s.name == BUILD_STEP), None)
        if build is None or not build.ok:
            reason = "timed out" if build and build.timed_out else f"exit {build.returncode if build else '?'}"
            raise BuildError(f"build command {reason}; see {log_path}")
        if reply.artifacts_error or reply.outbox is None:
            raise BuildError(reply.artifacts_error or "the runner returned no artifacts")
        try:
            self.client.import_dir(reply.outbox, dest)
        except ArtifactError as exc:
            raise BuildError(f"artifacts rejected: {exc}") from exc
        return reply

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
        self.artifacts_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".build-", dir=self.artifacts_root) as tmp:
            staging = Path(tmp) / "out"
            reply = self._build(sha, version, log_path, f"build-{version}", staging)
            staging.rename(dest)
        irregular = irregular_entries(dest)
        if irregular:
            raise BuildError(f"artifacts contain symlinks or special files: {', '.join(irregular)}")
        files = hash_tree(dest)
        manifest = build_manifest(version, tag, sha, iso(self.clock.now()), toolchain_from(reply), files)
        manifest_sha = write_manifest(dest, manifest)
        make_read_only(dest)
        self.prune()
        return BuildResult(version, dest, manifest_sha, files)

    def trial(self, ref: str) -> tuple[Path, list[str]]:
        """Build ref into a temp dir and list collected artifacts; stores nothing."""
        sha = self.git.rev_parse(ref)
        out = Path(tempfile.mkdtemp(prefix="agentkit-trial-"))
        log_path = self.log_dir / f"build-trial-{sha[:12]}.log"
        self._build(sha, "0.0.0-trial", log_path, f"trial-{sha[:12]}", out / "artifacts")
        listing = sorted(
            f"{p.relative_to(out / 'artifacts')} ({p.stat().st_size} bytes)"
            for p in (out / "artifacts").rglob("*")
            if p.is_file()
        )
        return out / "artifacts", listing

    def protected_versions(self) -> set[str]:
        """Versions currently deployed anywhere plus each environment's rollback target."""
        protected: set[str] = set()
        for env in self.profile.deploy_section.environments:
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
        keep = {p.name for p in versions[: self.profile.build_section.keep_last]} | self.protected_versions()
        removed: list[str] = []
        for path in versions:
            if path.name not in keep:
                make_writable(path)
                shutil.rmtree(path)
                removed.append(path.name)
        return removed


def artifact_dir_for(artifacts_root: Path, version: str) -> Path:
    return Path(os.path.realpath(artifacts_root / version))
