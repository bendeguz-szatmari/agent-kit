"""`agentkit-deploy`: the ONLY way Ansible runs against real hosts.

Hardening (see README "Security model"):
- Under sudo the project root comes from the root-owned /etc/agentkit/deploy.yaml, never from cwd/env.
- Profile, playbooks and inventories are read from the release tag (`git archive`), never the work tree.
- The ansible-playbook argv is built here; only `app_version` and `artifact_dir` extra vars are passed.
- Artifacts are verified against their manifest; production must get the exact manifest staging got.
- Deploy history (for rollback and same-artifact checks) lives in .agents/deploy-results/, owned by the
  deploy user; the orchestrator ingests it into SQLite but never writes it.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import yaml

from agentkit import EXIT_CONFIG, EXIT_FAILURE, EXIT_OK
from agentkit.approvals import approval_path, check_approval
from agentkit.build import tag_for
from agentkit.gitops import Git
from agentkit.manifest import verify_artifact
from agentkit.paths import ProjectPaths, find_project_root
from agentkit.procs import Runner, SubprocessRunner, dry_run_enabled
from agentkit.profile import Profile, ProfileError, parse_profile

SYSTEM_CONFIG = Path("/etc/agentkit/deploy.yaml")
CONFIG_ENV = "AGENTKIT_DEPLOY_CONFIG"
VERSION_RE = re.compile(r"^v?\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")
ENV_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
SECRET_LINE_RE = re.compile(r"(?i)((?:password|passwd|secret|token|api[_-]?key)\S*\s*[:=]\s*)(\S+)")
ANSIBLE_TIMEOUT = 3600
SMOKE_ATTEMPTS = 5
SMOKE_DELAY_SECONDS = 5
PROFILE_PATH = ".agents/profile.yaml"


class DeployError(Exception):
    def __init__(self, message: str, code: int = EXIT_FAILURE) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class DeployConfig:
    project_root: Path
    verify_remote: bool = False


def load_config() -> DeployConfig:
    under_sudo = "SUDO_USER" in os.environ
    path = SYSTEM_CONFIG if under_sudo else Path(os.environ.get(CONFIG_ENV, str(SYSTEM_CONFIG)))
    if path.is_file():
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        return DeployConfig(Path(data["project_root"]).resolve(), bool(data.get("verify_remote", False)))
    if under_sudo:
        raise DeployError(f"{SYSTEM_CONFIG} is required when running through sudo", EXIT_CONFIG)
    return DeployConfig(find_project_root())


@dataclass(frozen=True)
class Deployer:
    config: DeployConfig
    runner: Runner
    dry_run: bool = False

    @property
    def paths(self) -> ProjectPaths:
        return ProjectPaths(self.config.project_root)

    @property
    def git(self) -> Git:
        return Git(self.runner, self.config.project_root)

    # --- trusted inputs ------------------------------------------------------------------------------

    def profile_at(self, ref: str) -> Profile:
        text = self.git.show_file(ref, PROFILE_PATH)
        if text is None:
            raise DeployError(f"{PROFILE_PATH} not found at {ref}", EXIT_CONFIG)
        try:
            return parse_profile(yaml.safe_load(text))
        except ProfileError as exc:
            raise DeployError(f"profile at {ref} is invalid: {exc}", EXIT_CONFIG) from exc

    def default_ref(self) -> str:
        raw = self.git.show_file("HEAD", PROFILE_PATH) or ""
        branch = (
            (yaml.safe_load(raw) or {}).get("project", {}).get("repo_default_branch", "main") if raw else "main"
        )
        ref = self.git.remote_ref(str(branch))
        self._verify_remote_ref(f"refs/heads/{branch}", ref)
        return ref

    def tag_sha(self, version: str) -> str:
        tag = tag_for(version)
        sha = self.git.tag_commit(tag)
        self._verify_remote_ref(f"refs/tags/{tag}^{{}}", sha)
        return sha

    def _verify_remote_ref(self, remote_ref: str, local: str) -> None:
        if not self.config.verify_remote:
            return
        local_sha = self.git.rev_parse(local) if not re.fullmatch(r"[0-9a-f]{40}", local) else local
        result = self.runner.run(
            ["git", "ls-remote", "origin", remote_ref], cwd=self.config.project_root, timeout=60
        )
        remote_sha = result.stdout.split()[0] if result.ok and result.stdout.strip() else ""
        if remote_sha != local_sha:
            raise DeployError(
                f"{remote_ref} differs from origin (local {local_sha[:10]}, remote {remote_sha[:10]})"
            )

    # --- history (deploy-owned) ----------------------------------------------------------------------

    def history(self, environment: str) -> list[dict[str, Any]]:
        directory = self.paths.deploy_results
        records = []
        for path in sorted(directory.glob(f"*-{environment}-*.json")) if directory.is_dir() else []:
            try:
                records.append(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, json.JSONDecodeError):
                continue
        return [r for r in records if r.get("environment") == environment]

    def successful_versions(self, environment: str) -> list[str]:
        return [r["version"] for r in self.history(environment) if r.get("result") == "success"]

    def record(self, environment: str, version: str, action: str, result: str, manifest_sha: str) -> Path:
        directory = self.paths.deploy_results
        directory.mkdir(parents=True, exist_ok=True)
        now = datetime.now(UTC)
        record = {
            "environment": environment,
            "version": version,
            "action": action,
            "result": result,
            "manifest_sha256": manifest_sha,
            "at": now.isoformat(timespec="seconds"),
        }
        path = directory / f"{now.strftime('%Y%m%dT%H%M%S%f')}-{environment}-{version}-{action}.json"
        path.write_text(json.dumps(record, sort_keys=True) + "\n", encoding="utf-8")
        return path

    # --- checks ---------------------------------------------------------------------------------------

    def validate_target(self, profile: Profile, environment: str, version: str) -> None:
        if not ENV_RE.match(environment) or environment not in profile.deploy.environments:
            raise DeployError(f"unknown environment: {environment}", EXIT_CONFIG)
        if not VERSION_RE.match(version):
            raise DeployError(f"invalid version: {version}", EXIT_CONFIG)

    def verified_artifact(self, version: str) -> tuple[Path, str]:
        artifact_dir = self.paths.artifacts / version
        expected = self._expected_manifest_sha(version)
        verification = verify_artifact(artifact_dir, expected, version)
        if not verification.ok:
            raise DeployError("artifact verification failed: " + "; ".join(verification.problems))
        return artifact_dir.resolve(), expected

    def _expected_manifest_sha(self, version: str) -> str:
        """Once a version was deployed anywhere, the deploy-owned record pins its manifest checksum;
        before that, the build's checksum recorded in SQLite is used."""
        for record in self._all_history():
            if record.get("version") == version and record.get("manifest_sha256"):
                return str(record["manifest_sha256"])
        try:
            conn = sqlite3.connect(f"file:{self.paths.db}?mode=ro", uri=True)
            row = conn.execute(
                "SELECT artifact_manifest_sha256 FROM releases WHERE version = ?", (version,)
            ).fetchone()
            conn.close()
        except sqlite3.Error:
            row = None
        if not row or not row[0]:
            raise DeployError(f"no built artifact recorded for version {version}")
        return str(row[0])

    def _all_history(self) -> list[dict[str, Any]]:
        directory = self.paths.deploy_results
        if not directory.is_dir():
            return []
        out = []
        for path in sorted(directory.glob("*.json")):
            try:
                out.append(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, json.JSONDecodeError):
                continue
        return out

    def require_approval(self, profile: Profile, environment: str, version: str) -> None:
        if profile.deploy.environments[environment].approval != "human":
            return
        ref = self.default_ref()
        path = approval_path(version, environment)
        exists = self.git.show_file(ref, path) is not None
        result = check_approval(exists, self.git.path_identities(ref, path), profile.git.agent_email)
        if not result.approved:
            raise DeployError(f"{environment} deploy of {version} not approved: {result.reason}")
        staged = self.successful_versions("staging") if "staging" in profile.deploy.environments else []
        if staged and version not in staged:
            raise DeployError(f"{version} was never deployed successfully to staging")

    # --- ansible ---------------------------------------------------------------------------------------

    def ansible(
        self, profile: Profile, ref: str, playbook: str, environment: str, extra: dict[str, str], check: bool
    ) -> bool:
        workdir = Path(tempfile.mkdtemp(prefix="agentkit-deploy-"))
        try:
            playbook_root = self.git.export_dir(ref, profile.deploy.playbook_dir, workdir / "tree")
            self._overlay_vaults(profile, playbook_root)
            collections = self._install_collections(playbook_root, workdir)
            argv = [
                "ansible-playbook",
                "-i",
                str(playbook_root / profile.deploy.environments[environment].inventory),
                str(playbook_root / playbook),
                "--vault-password-file",
                profile.deploy.vault_password_file,
            ]
            for key, value in extra.items():
                argv += ["--extra-vars", f"{key}={value}"]
            if check:
                argv += ["--check", "--diff"]
            env = {
                "ANSIBLE_CONFIG": str(playbook_root / "ansible.cfg"),
                "ANSIBLE_NOCOLOR": "1",
                "ANSIBLE_RETRY_FILES_ENABLED": "0",
                "ANSIBLE_COLLECTIONS_PATH": collections,
            }
            log_path = self._log_path(environment, extra.get("app_version", "provision"))
            if self.dry_run:
                print("dry-run:", " ".join(argv))
                return True
            result = self.runner.run(argv, cwd=playbook_root, env=env, timeout=ANSIBLE_TIMEOUT)
            masked = mask_secrets(result.output)
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_path.write_text(f"$ {' '.join(argv)}\n{masked}\n[exit {result.returncode}]\n", encoding="utf-8")
            print(masked[-6000:])
            print(f"log: {log_path}")
            return result.ok
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

    def _overlay_vaults(self, profile: Profile, playbook_root: Path) -> None:
        """Playbooks come from the tag, but encrypted vault files (human-written environment state) come
        from the default branch, so secrets set after tagging reach the deploy."""
        base = profile.deploy.playbook_dir.strip("/")
        ref = self.default_ref()
        for env in profile.deploy.environments:
            for name in ("vault.yml", "vault.index"):
                content = self.git.show_file(ref, f"{base}/group_vars/{env}/{name}")
                if content is None:
                    continue
                target = playbook_root / "group_vars" / env / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")

    def _install_collections(self, playbook_root: Path, workdir: Path) -> str:
        requirements = playbook_root / "requirements.yml"
        target = workdir / "collections"
        existing = os.environ.get("ANSIBLE_COLLECTIONS_PATH", "")
        if not requirements.is_file() or self.dry_run:
            return existing or str(target)
        result = self.runner.run(
            ["ansible-galaxy", "collection", "install", "-r", str(requirements), "-p", str(target)],
            timeout=900,
        )
        if not result.ok:
            raise DeployError(f"ansible-galaxy failed: {result.output[-500:]}")
        return ":".join(p for p in (str(target), existing) if p)

    def _log_path(self, environment: str, version: str) -> Path:
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
        return self.paths.deploy_results / "logs" / f"deploy-{environment}-{version}-{stamp}.log"

    # --- subcommands -----------------------------------------------------------------------------------

    def deploy(self, environment: str, version: str, check: bool) -> int:
        sha = self.tag_sha(version)
        profile = self.profile_at(sha)
        self.validate_target(profile, environment, version)
        artifact_dir, manifest_sha = self.verified_artifact(version)
        if not check:
            self.require_approval(profile, environment, version)
        extra = {"app_version": version, "artifact_dir": str(artifact_dir)}
        ok = self.ansible(profile, sha, profile.deploy.playbooks.deploy, environment, extra, check)
        if not check and not self.dry_run:
            self.record(environment, version, "run", "success" if ok else "failed", manifest_sha)
        return EXIT_OK if ok else EXIT_FAILURE

    def smoke(self, environment: str) -> int:
        profile = self.profile_at(self.default_ref())
        if environment not in profile.deploy.environments:
            raise DeployError(f"unknown environment: {environment}", EXIT_CONFIG)
        check = profile.deploy.environments[environment].smoke_check
        ok = run_smoke(self.runner, check, self.dry_run)
        print(f"smoke {environment}: {'OK' if ok else 'FAILED'} ({check})")
        return EXIT_OK if ok else EXIT_FAILURE

    def rollback(self, environment: str) -> int:
        versions = list(dict.fromkeys(reversed(self.successful_versions(environment))))
        current = self.history(environment)[-1]["version"] if self.history(environment) else None
        candidates = [v for v in versions if v != current]
        if not candidates:
            raise DeployError(f"no previous successful version to roll back to on {environment}")
        previous = candidates[0]
        sha = self.tag_sha(previous)
        profile = self.profile_at(sha)
        artifact_dir, manifest_sha = self.verified_artifact(previous)
        # Defense in depth (spec §7f): a production rollback re-checks that the target version is approved.
        self.require_approval(profile, environment, previous)
        extra = {"app_version": previous, "artifact_dir": str(artifact_dir)}
        ok = self.ansible(profile, sha, profile.deploy.playbooks.rollback, environment, extra, check=False)
        if not self.dry_run:
            self.record(environment, previous, "rollback", "success" if ok else "failed", manifest_sha)
        print(f"rollback {environment} -> {previous}: {'OK' if ok else 'FAILED'}")
        return EXIT_OK if ok else EXIT_FAILURE

    def provision(self, environment: str, ref: str, check: bool) -> int:
        # The agent's sudoers rule does not include `provision`; only the human reaches this via agentctl.
        sha = self.git.rev_parse(ref)
        default = self.default_ref()
        if not self.git.is_ancestor(sha, default):
            raise DeployError(f"{ref} is not on the default branch")
        profile = self.profile_at(sha)
        if environment not in profile.deploy.environments:
            raise DeployError(f"unknown environment: {environment}", EXIT_CONFIG)
        ok = self.ansible(profile, sha, profile.deploy.playbooks.provision, environment, {}, check)
        return EXIT_OK if ok else EXIT_FAILURE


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
            ok = runner.run(["bash", "-c", check], timeout=120).ok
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
        p.add_argument("environment")
        p.add_argument("version")
    sub.add_parser("smoke").add_argument("environment")
    sub.add_parser("rollback").add_argument("environment")
    prov = sub.add_parser("provision")
    prov.add_argument("environment")
    prov.add_argument("ref")
    prov.add_argument("--check", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)  # argparse rejects unknown/extra arguments (exit 2)
    try:
        dry_run = dry_run_enabled(args.dry_run)
        deployer = Deployer(load_config(), SubprocessRunner(), dry_run=dry_run)
        if args.command in ("check", "run"):
            return deployer.deploy(args.environment, args.version, check=args.command == "check")
        if args.command == "smoke":
            return deployer.smoke(args.environment)
        if args.command == "rollback":
            return deployer.rollback(args.environment)
        return deployer.provision(args.environment, args.ref, args.check)
    except DeployError as exc:
        print(f"agentkit-deploy: {exc}", file=sys.stderr)
        return exc.code
    except Exception as exc:
        print(f"agentkit-deploy: unexpected error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_FAILURE


if __name__ == "__main__":
    sys.exit(main())
