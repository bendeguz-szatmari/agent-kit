"""`agentkit-deploy`: the ONLY way Ansible runs against real hosts.

Hardening (see docs/security.md):
- Under sudo the configuration (project root, remote URL, state dir) comes from the root-owned
  `<etc_dir>/deploy.d/<project>.yaml` (agentkit.syslayout), never from cwd/env.
- All git reads go to a deploy-owned bare mirror of the remote (`<state_dir>/mirror.git`); the project's
  `.git` (refs, tags, config) is never used. Tags, profile, playbooks, vault overlay and approvals all
  come from the mirror. In admin repo mode (`admin_remote_url` in the config) the profile and approvals
  come from a second mirror of the admin repo (`<state_dir>/admin-mirror.git`), and the profile is used
  only if every commit that touched it is a human's on the default branch's first-parent chain.
- The ansible-playbook argv is built here; only `app_version` and `artifact_dir` extra vars are passed.
- Subprocesses get a from-scratch environment and a temp cwd; ANSIBLE_CONFIG is pinned.
- Artifacts are copied (no symlinks) into the deploy-owned state dir and the COPY is verified and
  deployed; human-approved environments only ever get a copy staged by an earlier auto-env deploy.
- Deploy records and logs live in the deploy-owned state dir; the orchestrator only reads the records.
- The caller (the runner user, via sudo) never sees raw Ansible output, which can carry secrets: check/run/
  rollback print only a summary (task names with changed/failed per host, PLAY RECAP, exit code). The full
  masked output goes to logs/ (0700, files 0600, deploy user only). Only `provision` (the human's path
  through agentctl) prints full output and runs check mode with --diff.
- check/run/rollback hold an exclusive lock on <state_dir>/deploy.lock; a `started` record is written
  before Ansible runs, the final record after, so an interrupted deploy stays visible.
- A human-approved environment never moves backwards through `run`; `rollback` is the only way back.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import sqlite3
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import yaml

from agentkit import EXIT_CONFIG, EXIT_FAILURE, EXIT_OK, ansibleout
from agentkit.approvals import approval_path, check_approval, check_human_history
from agentkit.artifactstore import ArtifactError, ArtifactStore, StagedArtifact
from agentkit.build import tag_for
from agentkit.deployenv import git_env, isolated, sync_mirror
from agentkit.deploystate import (
    DeployConfig,
    DeployConfigError,
    config_from_data,
    config_path,
    dev_config,
    read_config_file,
    under_sudo,
)
from agentkit.gitops import Git
from agentkit.locks import LockBusyError, exclusive
from agentkit.manifest import verify_artifact
from agentkit.paths import ProjectPaths, find_project_root
from agentkit.procs import CommandError, Runner, SubprocessRunner, dry_run_enabled
from agentkit.profile import Profile, ProfileError, parse_profile
from agentkit.syslayout import LayoutError
from agentkit.versioncmp import VersionError, is_older

VERSION_RE = re.compile(r"^v?\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")
ENV_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
SECRET_LINE_RE = re.compile(r"(?i)((?:password|passwd|secret|token|api[_-]?key)\S*\s*[:=]\s*)(\S+)")
ANSIBLE_TIMEOUT = 3600
GALAXY_TIMEOUT = 900
SMOKE_TIMEOUT = 120
SMOKE_ATTEMPTS = 5
SMOKE_DELAY_SECONDS = 5
PROFILE_PATH = ".agents/profile.yaml"
FALLBACK_BRANCH = "main"
RECORD_MODE = 0o644
DIR_MODE = 0o755
LOG_MODE = 0o600
LOG_DIR_MODE = 0o700
LOCK_NAME = "deploy.lock"
PROJECT_HELP = "the project's name: its root directory's name"
LOCKED_COMMANDS = ("check", "run", "rollback")
STARTED = "started"


class DeployError(Exception):
    def __init__(self, message: str, code: int = EXIT_FAILURE) -> None:
        super().__init__(message)
        self.code = code


def load_config(project: str) -> DeployConfig:
    """The config of `project`; one that pins a project root of another name is refused."""
    sudo = under_sudo()
    try:
        path = config_path(project)
        data = read_config_file(path)
        config = config_from_data(data, sudo) if data is not None else None
    except (OSError, yaml.YAMLError, DeployConfigError, LayoutError) as exc:
        raise DeployError(f"invalid deploy config: {exc}", EXIT_CONFIG) from exc
    if config is None and sudo:
        raise DeployError(
            f"deploy is not set up for project {project!r}: {path} is required when running through sudo",
            EXIT_CONFIG,
        )
    config = config or dev_config(find_project_root())
    if config.project_root.name != project:
        raise DeployError(f"the deploy config is for {config.project_root.name!r}, not {project!r}", EXIT_CONFIG)
    return config


@dataclass(frozen=True)
class Deployer:
    config: DeployConfig
    runner: Runner  # isolated: minimal env, temp cwd
    git: Git  # bound to the deploy-owned mirror
    workdir: Path
    dry_run: bool = False
    admin_git: Git | None = None  # admin repo mode: bound to the deploy-owned mirror of the admin repo

    @property
    def paths(self) -> ProjectPaths:
        return ProjectPaths(self.config.project_root)

    # --- trusted inputs (all from the mirror) ----------------------------------------------------------

    def profile_at(self, ref: str) -> Profile:
        """The profile at `ref` of the code repo; in admin repo mode always the admin repo's (see
        admin_profile): the code repo has none."""
        if self.admin_git is not None:
            return self.admin_profile()
        text = self.git.show_file(ref, PROFILE_PATH)
        if text is None:
            raise DeployError(
                f"{PROFILE_PATH} not found at {ref} (admin repo mode needs admin_remote_url in the deploy config)",
                EXIT_CONFIG,
            )
        try:
            profile = parse_profile(yaml.safe_load(text))
        except ProfileError as exc:
            raise DeployError(f"profile at {ref} is invalid: {exc}", EXIT_CONFIG) from exc
        if not profile.deploy_enabled:
            raise DeployError(f"deploy is off in the profile at {ref} (no build and deploy sections)", EXIT_CONFIG)
        return profile

    @property
    def admin(self) -> Git:
        if self.admin_git is None:
            raise DeployError("not in admin repo mode (no admin_remote_url in the deploy config)", EXIT_CONFIG)
        return self.admin_git

    def admin_ref(self) -> str:
        """The admin repo's default branch in its mirror."""
        head = self.admin.head_branch() or FALLBACK_BRANCH
        raw = self.admin.show_file(f"refs/heads/{head}", PROFILE_PATH)
        data = (yaml.safe_load(raw) or {}) if raw else {}
        branch = str((data.get("admin_repo") or {}).get("default_branch") or head)
        return f"refs/heads/{branch}"

    def admin_profile(self) -> Profile:
        """Admin repo mode: the profile on the admin repo's default branch, trusted only when every commit
        that ever touched it is a human's on that branch's first-parent chain (agents commit to the admin
        repo too, but never the profile)."""
        ref = self.admin_ref()
        text = self.admin.show_file(ref, PROFILE_PATH)
        if text is None:
            raise DeployError(f"{PROFILE_PATH} not found on {ref} of the admin repo", EXIT_CONFIG)
        try:
            profile = parse_profile(yaml.safe_load(text))
        except ProfileError as exc:
            raise DeployError(f"profile in the admin repo is invalid: {exc}", EXIT_CONFIG) from exc
        trust = check_human_history(
            "profile",
            self.admin.path_identities(ref, PROFILE_PATH),
            profile.git.agent_email,
            self.admin.first_parent_shas(ref),
        )
        if not trust.approved:
            raise DeployError(f"profile in the admin repo is not trusted: {trust.reason}", EXIT_CONFIG)
        if not profile.deploy_enabled:
            raise DeployError(
                "deploy is off in the admin repo's profile (no build and deploy sections)", EXIT_CONFIG
            )
        return profile

    def default_ref(self) -> str:
        """The code repo's default branch in its mirror."""
        if self.admin_git is not None:
            return f"refs/heads/{self.admin_profile().default_branch}"
        head = self.git.head_branch() or FALLBACK_BRANCH
        raw = self.git.show_file(f"refs/heads/{head}", PROFILE_PATH)
        data = (yaml.safe_load(raw) or {}) if raw else {}
        branch = str((data.get("project") or {}).get("repo_default_branch") or head)
        return f"refs/heads/{branch}"

    def tag_sha(self, version: str) -> str:
        try:
            return self.git.tag_commit(tag_for(version))
        except CommandError as exc:
            raise DeployError(f"tag {tag_for(version)} not found on the remote") from exc

    # --- history (deploy-owned) ----------------------------------------------------------------------

    def _records(self, pattern: str) -> list[dict[str, Any]]:
        directory = self.config.state_dir
        out = []
        for path in sorted(directory.glob(pattern)) if directory.is_dir() else []:
            try:
                out.append(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, json.JSONDecodeError):
                continue
        return out

    def history(self, environment: str) -> list[dict[str, Any]]:
        """Final records (success/failed) of an environment, oldest first; `started` markers excluded."""
        records = self._records(f"*-{environment}-*.json")
        return [r for r in records if r.get("environment") == environment and r.get("result") != STARTED]

    def successful_versions(self, environment: str) -> list[str]:
        return [r["version"] for r in self.history(environment) if r.get("result") == "success"]

    def current_version(self, environment: str) -> str | None:
        """The version the last successful run/rollback put on the environment."""
        successes = self.successful_versions(environment)
        return successes[-1] if successes else None

    def record(
        self, environment: str, version: str, action: str, result: str, manifest_sha: str, deploy_id: str = ""
    ) -> Path:
        directory = self.config.state_dir
        _ensure_dir(directory)
        now = datetime.now(UTC)
        record = {
            "environment": environment,
            "version": version,
            "action": action,
            "result": result,
            "manifest_sha256": manifest_sha,
            "at": now.isoformat(timespec="seconds"),
            "deploy_id": deploy_id,
        }
        if self.admin_git is not None:  # which profile and approvals this deploy used
            record["admin_commit"] = self.admin_git.rev_parse(self.admin_ref())
        suffix = f"-{STARTED}" if result == STARTED else ""
        path = directory / f"{now.strftime('%Y%m%dT%H%M%S%f')}-{environment}-{version}-{action}{suffix}.json"
        path.write_text(json.dumps(record, sort_keys=True) + "\n", encoding="utf-8")
        path.chmod(RECORD_MODE)
        return path

    # --- checks ---------------------------------------------------------------------------------------

    def validate_env(self, profile: Profile, environment: str) -> None:
        if not ENV_RE.match(environment) or environment not in profile.deploy_section.environments:
            raise DeployError(f"unknown environment: {environment}", EXIT_CONFIG)

    def require_not_older(self, profile: Profile, environment: str, version: str) -> None:
        """`run` on a human-approved environment never goes back to an older version (replay of an old
        approval); `rollback` is the only way back."""
        if profile.deploy_section.environments[environment].approval != "human":
            return
        current = self.current_version(environment)
        if current is None:
            return
        try:
            older = is_older(version, current)
        except VersionError as exc:
            raise DeployError(f"cannot compare {version} with the deployed {current}: {exc}") from exc
        if older:
            raise DeployError(
                f"{version} is older than {current}, currently deployed on {environment}; use `rollback` "
                "to go back to the previous version"
            )

    def validate_target(self, profile: Profile, environment: str, version: str) -> None:
        self.validate_env(profile, environment)
        if not VERSION_RE.match(version):
            raise DeployError(f"invalid version: {version}", EXIT_CONFIG)

    def staged_artifact(self, profile: Profile, environment: str, version: str) -> StagedArtifact:
        """The deploy-owned, verified copy of the artifact. Only auto-approved environments may create it."""
        store = ArtifactStore(self.config.artifacts)
        staged = store.get(version)
        if staged is None:
            staged = self._stage(profile, environment, version, store)
        verification = verify_artifact(staged.path, staged.manifest_sha, version)
        if not verification.ok:
            raise DeployError("artifact verification failed: " + "; ".join(verification.problems))
        return staged

    def _stage(self, profile: Profile, environment: str, version: str, store: ArtifactStore) -> StagedArtifact:
        if profile.deploy_section.environments[environment].approval != "auto":
            raise DeployError(
                f"{environment} deploys only the artifact copy staged by an earlier successful deploy to an "
                f"auto-approved environment; {version} has none"
            )
        expected = self._built_manifest_sha(version)
        source = self.paths.artifacts / version
        if self.dry_run:
            return StagedArtifact(source, expected)
        try:
            return store.stage(source, version, expected)
        except (ArtifactError, OSError) as exc:
            raise DeployError(str(exc)) from exc

    def _built_manifest_sha(self, version: str) -> str:
        """The build's checksum from SQLite (agent-produced; the human approves what staging got).

        The database is in WAL mode and lives in an agent-owned directory where the deploy user cannot
        create the `-shm` file a read-only open needs, so read a private snapshot copy instead."""
        with tempfile.TemporaryDirectory(prefix="agentkit-db-") as tmp:
            snapshot = Path(tmp) / "pipeline.db"
            try:
                for suffix in ("", "-wal"):
                    source = Path(f"{self.paths.db}{suffix}")
                    if source.is_file():
                        shutil.copyfile(source, f"{snapshot}{suffix}")
                conn = sqlite3.connect(snapshot)
                try:
                    row = conn.execute(
                        "SELECT artifact_manifest_sha256 FROM releases WHERE version = ?", (version,)
                    ).fetchone()
                finally:
                    conn.close()
            except (OSError, sqlite3.Error) as exc:
                raise DeployError(f"cannot read the build record for {version}: {exc}") from exc
        if not row or not row[0]:
            raise DeployError(f"no built artifact recorded for version {version}")
        return str(row[0])

    def require_approval(self, profile: Profile, environment: str, version: str) -> None:
        environments = profile.deploy_section.environments
        if environments[environment].approval != "human":
            return
        # Approvals are human commits in the repo holding agent-kit's files: the admin repo in admin repo mode.
        git, ref = (
            (self.admin_git, self.admin_ref()) if self.admin_git is not None else (self.git, self.default_ref())
        )
        path = approval_path(version, environment)
        exists = git.show_file(ref, path) is not None
        result = check_approval(
            exists, git.path_identities(ref, path), profile.git.agent_email, git.first_parent_shas(ref)
        )
        if not result.approved:
            raise DeployError(f"{environment} deploy of {version} not approved: {result.reason}")
        auto = [name for name, env in environments.items() if env.approval == "auto"]
        if auto and not any(version in self.successful_versions(name) for name in auto):
            raise DeployError(f"{version} was never deployed successfully to {' or '.join(auto)}")

    # --- ansible ---------------------------------------------------------------------------------------

    def ansible(
        self,
        profile: Profile,
        ref: str,
        playbook: str,
        environment: str,
        extra: dict[str, str],
        check: bool,
        full_output: bool = False,
    ) -> bool:
        """Run ansible-playbook. The caller sees only a sanitized summary unless full_output (provision,
        the human's path), which also adds --diff to check mode."""
        tree = Path(tempfile.mkdtemp(prefix="tree-", dir=self.workdir))
        try:
            playbook_root = self.git.export_dir(ref, profile.deploy_section.playbook_dir, tree)
            self._overlay_vaults(profile, playbook_root)
            env = self._ansible_env(playbook_root, tree, environment)
            argv = ansible_argv(profile, playbook_root, playbook, environment, extra, check, diff=full_output)
            if self.dry_run:
                print("dry-run:", " ".join(argv))
                return True
            result = self.runner.run(argv, cwd=playbook_root, env=env, timeout=ANSIBLE_TIMEOUT)
            label = f"deploy-{environment}-{extra.get('app_version', 'provision')}"
            log_path = self._write_log(label, argv, result.output, result.returncode)
            if full_output:
                print(mask_secrets(result.output)[-6000:])
            else:
                print(ansibleout.summarize(result.output, result.returncode))
            print(f"log (deploy user only): {log_path}")
            return result.ok
        finally:
            shutil.rmtree(tree, ignore_errors=True)

    def _ansible_env(self, playbook_root: Path, tree: Path, environment: str) -> dict[str, str]:
        return {
            "ANSIBLE_CONFIG": ansible_config(playbook_root),
            "ANSIBLE_NOCOLOR": "1",
            "ANSIBLE_RETRY_FILES_ENABLED": "0",
            "ANSIBLE_COLLECTIONS_PATH": self._install_collections(playbook_root, tree, environment),
        }

    def _write_log(self, label: str, argv: Sequence[str], output: str, code: int) -> Path:
        """Full masked output, readable only by the deploy user (logs/ 0700, file 0600)."""
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%f")
        _ensure_dir(self.config.state_dir)
        logs = self.config.logs
        logs.mkdir(mode=LOG_DIR_MODE, parents=True, exist_ok=True)
        logs.chmod(LOG_DIR_MODE)  # also tightens a logs/ dir created 0755 by older versions
        log_path = logs / f"{label}-{stamp}.log"
        fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, LOG_MODE)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(f"$ {' '.join(argv)}\n{mask_secrets(output)}\n[exit {code}]\n")
        log_path.chmod(LOG_MODE)
        return log_path

    def _overlay_vaults(self, profile: Profile, playbook_root: Path) -> None:
        """Playbooks come from the tag, but encrypted vault files (human-written environment state) come
        from the default branch, so secrets set after tagging reach the deploy."""
        base = profile.deploy_section.playbook_dir.strip("/")
        ref = self.default_ref()
        for env in profile.deploy_section.environments:
            for name in ("vault.yml", "vault.index"):
                content = self.git.show_file(ref, f"{base}/group_vars/{env}/{name}")
                if content is None:
                    continue
                target = playbook_root / "group_vars" / env / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.unlink(missing_ok=True)
                target.write_text(content, encoding="utf-8")

    def _install_collections(self, playbook_root: Path, tree: Path, environment: str) -> str:
        requirements = playbook_root / "requirements.yml"
        target = tree / "collections"
        if not requirements.is_file() or self.dry_run:
            return str(target)
        result = self.runner.run(
            ["ansible-galaxy", "collection", "install", "-r", str(requirements), "-p", str(target)],
            env={"ANSIBLE_CONFIG": ansible_config(playbook_root)},
            timeout=GALAXY_TIMEOUT,
        )
        if not result.ok:
            log_path = self._write_log(f"galaxy-{environment}", result.argv, result.output, result.returncode)
            raise DeployError(
                f"ansible-galaxy failed (exit {result.returncode}); log (deploy user only): {log_path}"
            )
        return str(target)

    # --- subcommands -----------------------------------------------------------------------------------

    def deploy(self, environment: str, version: str, check: bool) -> int:
        sha = self.tag_sha(version)
        profile = self.profile_at(sha)
        self.validate_target(profile, environment, version)
        if not check:
            self.require_approval(profile, environment, version)
            self.require_not_older(profile, environment, version)
        staged = self.staged_artifact(profile, environment, version)
        extra = {"app_version": version, "artifact_dir": str(staged.path.resolve())}
        playbook = profile.deploy_section.playbooks.deploy
        if check or self.dry_run:
            ok = self.ansible(profile, sha, playbook, environment, extra, check)
        else:
            ok = self._recorded(environment, version, "run", staged.manifest_sha,
                                lambda: self.ansible(profile, sha, playbook, environment, extra, check=False))  # fmt: skip
        return EXIT_OK if ok else EXIT_FAILURE

    def _recorded(
        self, environment: str, version: str, action: str, manifest_sha: str, run: Callable[[], bool]
    ) -> bool:
        """`started` record, then run, then the final record (also when run raises)."""
        deploy_id = secrets.token_hex(8)
        self.record(environment, version, action, STARTED, manifest_sha, deploy_id)
        ok = False
        try:
            ok = run()
        finally:
            self.record(environment, version, action, "success" if ok else "failed", manifest_sha, deploy_id)
        return ok

    def smoke(self, environment: str) -> int:
        profile = self.profile_at(self.default_ref())
        self.validate_env(profile, environment)
        check = profile.deploy_section.environments[environment].smoke_check
        ok = run_smoke(self.runner, check, self.dry_run)
        print(f"smoke {environment}: {'OK' if ok else 'FAILED'} ({check})")
        return EXIT_OK if ok else EXIT_FAILURE

    def rollback(self, environment: str) -> int:
        self.validate_env(self.profile_at(self.default_ref()), environment)
        history = self.history(environment)
        current = history[-1]["version"] if history else None
        versions = list(dict.fromkeys(reversed(self.successful_versions(environment))))
        candidates = [v for v in versions if v != current]
        if not candidates:
            raise DeployError(f"no previous successful version to roll back to on {environment}")
        previous = candidates[0]
        sha = self.tag_sha(previous)
        profile = self.profile_at(sha)
        self.validate_env(profile, environment)
        # Defense in depth (spec §7f): a production rollback re-checks that the target version is approved.
        self.require_approval(profile, environment, previous)
        staged = self.staged_artifact(profile, environment, previous)
        extra = {"app_version": previous, "artifact_dir": str(staged.path.resolve())}
        playbook = profile.deploy_section.playbooks.rollback
        if self.dry_run:
            ok = self.ansible(profile, sha, playbook, environment, extra, check=False)
        else:
            ok = self._recorded(environment, previous, "rollback", staged.manifest_sha,
                                lambda: self.ansible(profile, sha, playbook, environment, extra, check=False))  # fmt: skip
        print(f"rollback {environment} -> {previous}: {'OK' if ok else 'FAILED'}")
        return EXIT_OK if ok else EXIT_FAILURE

    def provision(self, environment: str, ref: str, check: bool) -> int:
        # The agent's sudoers rule does not include `provision`; only the human reaches this via agentctl.
        try:
            sha = self.git.rev_parse(ref)
        except CommandError as exc:
            raise DeployError(f"{ref} not found on the remote") from exc
        if not self.git.is_ancestor(sha, self.default_ref()):
            raise DeployError(f"{ref} is not on the default branch")
        profile = self.profile_at(sha)
        self.validate_env(profile, environment)
        ok = self.ansible(
            profile, sha, profile.deploy_section.playbooks.provision, environment, {}, check, full_output=True
        )
        return EXIT_OK if ok else EXIT_FAILURE


def _ensure_dir(path: Path) -> None:
    if not path.is_dir():
        path.mkdir(parents=True, exist_ok=True)
        path.chmod(DIR_MODE)


def ansible_config(playbook_root: Path) -> str:
    """The tag's ansible.cfg, or /dev/null: never one from the cwd, $HOME or the caller's env."""
    config = playbook_root / "ansible.cfg"
    return str(config) if config.is_file() and not config.is_symlink() else os.devnull


def ansible_argv(
    profile: Profile,
    playbook_root: Path,
    playbook: str,
    environment: str,
    extra: dict[str, str],
    check: bool,
    diff: bool = False,
) -> list[str]:
    argv = [
        "ansible-playbook",
        "-i",
        str(playbook_root / profile.deploy_section.environments[environment].inventory),
        str(playbook_root / playbook),
        "--vault-password-file",
        profile.deploy_section.vault_password_file,
    ]
    for key, value in extra.items():
        argv += ["--extra-vars", f"{key}={value}"]
    return argv + (["--check"] if check else []) + (["--diff"] if check and diff else [])


@contextmanager
def session(config: DeployConfig, runner: Runner | None = None, dry_run: bool = False) -> Iterator[Deployer]:
    """A Deployer with a fresh temp workdir, an isolated runner and a freshly synced mirror."""
    inner = runner or SubprocessRunner(inherit_env=False)
    with tempfile.TemporaryDirectory(prefix="agentkit-deploy-") as tmp:
        workdir = Path(tmp)
        _ensure_dir(config.state_dir)
        try:
            git = sync_mirror(isolated(inner, workdir, git_env(config)), config)
        except (CommandError, OSError, ValueError) as exc:
            raise DeployError(f"cannot sync the deploy mirror of {config.remote_url!r}: {exc}") from exc
        admin_git = None
        if config.admin_remote_url:
            mirror, url = config.admin_mirror, config.admin_remote_url
            try:
                admin_git = sync_mirror(
                    isolated(inner, workdir, git_env(config, mirror, url)), config, mirror, url
                )
            except (CommandError, OSError, ValueError) as exc:
                raise DeployError(f"cannot sync the deploy mirror of the admin repo {url!r}: {exc}") from exc
        yield Deployer(config, isolated(inner, workdir), git, workdir, dry_run, admin_git)


def mask_secrets(text: str) -> str:
    return SECRET_LINE_RE.sub(r"\1********", text)


def run_smoke(runner: Runner, check: str, dry_run: bool = False) -> bool:
    if dry_run:
        print(f"dry-run: smoke check {check}")
        return True
    for attempt in range(1, SMOKE_ATTEMPTS + 1):
        if check.startswith(("http://", "https://")):
            try:
                ok = httpx.get(check, timeout=30, follow_redirects=True).is_success
            except httpx.HTTPError:
                ok = False
        else:
            ok = runner.run(["bash", "-c", check], timeout=SMOKE_TIMEOUT).ok
        if ok:
            return True
        if attempt < SMOKE_ATTEMPTS:
            time.sleep(SMOKE_DELAY_SECONDS)
    return False


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="agentkit-deploy", description="Ansible wrapper (deploy user only)")
    parser.add_argument("--dry-run", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("check", "run"):
        p = sub.add_parser(name)
        p.add_argument("project", help=PROJECT_HELP)
        p.add_argument("environment")
        p.add_argument("version")
    for name in ("smoke", "rollback"):
        p = sub.add_parser(name)
        p.add_argument("project", help=PROJECT_HELP)
        p.add_argument("environment")
    prov = sub.add_parser("provision")
    prov.add_argument("project", help=PROJECT_HELP)
    prov.add_argument("environment")
    prov.add_argument("ref")
    prov.add_argument("--check", action="store_true")
    return parser.parse_args(argv)


def dispatch(deployer: Deployer, args: argparse.Namespace) -> int:
    if args.command in ("check", "run"):
        return deployer.deploy(args.environment, args.version, check=args.command == "check")
    if args.command == "smoke":
        return deployer.smoke(args.environment)
    if args.command == "rollback":
        return deployer.rollback(args.environment)
    return deployer.provision(args.environment, args.ref, args.check)


@contextmanager
def deploy_lock(config: DeployConfig, command: str) -> Iterator[None]:
    """Exclusive, non-blocking lock for check/run/rollback; other subcommands run unlocked."""
    if command not in LOCKED_COMMANDS:
        yield
        return
    _ensure_dir(config.state_dir)
    try:
        with exclusive(config.state_dir / LOCK_NAME):
            yield
    except LockBusyError as exc:
        raise DeployError("another check/run/rollback is in progress; try again when it has finished") from exc


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)  # argparse rejects unknown/extra arguments (exit 2)
    try:
        config = load_config(args.project)
        with deploy_lock(config, args.command), session(config, dry_run=dry_run_enabled(args.dry_run)) as deployer:
            return dispatch(deployer, args)
    except DeployError as exc:
        print(f"agentkit-deploy: {exc}", file=sys.stderr)
        return exc.code
    except Exception as exc:
        print(f"agentkit-deploy: unexpected error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_FAILURE


if __name__ == "__main__":
    sys.exit(main())
