"""`agentctl secrets ...`: vault management run only by the human.

Values are typed without echo, passed to `ansible-vault` (as the deploy user, via sudo) on stdin, and never
printed or logged. Because the orchestrator (agent OS user) cannot decrypt vaults, `set` also maintains a
names-only index `group_vars/<env>/vault.index` next to the encrypted file; `check` reads that index.
"""

from __future__ import annotations

import getpass
import hashlib
import os
import pwd
from dataclasses import dataclass
from pathlib import Path

import yaml

from agentkit.gitops import Git
from agentkit.procs import CommandError, Runner
from agentkit.profile import Profile

INDEX_NAME = "vault.index"
VAULT_NAME = "vault.yml"


@dataclass(frozen=True)
class SecretSpec:
    name: str
    description: str
    environments: tuple[str, ...]


def parse_schema(text: str | None) -> list[SecretSpec]:
    data = yaml.safe_load(text or "") or {}
    specs = []
    for entry in data.get("secrets") or []:
        if isinstance(entry, dict) and entry.get("name"):
            envs = tuple(str(e) for e in entry.get("environments") or ())
            specs.append(SecretSpec(str(entry["name"]), str(entry.get("description", "")), envs))
    return specs


def required_for(specs: list[SecretSpec], environment: str) -> list[str]:
    return sorted(s.name for s in specs if not s.environments or environment in s.environments)


def parse_index(text: str | None) -> set[str]:
    return {line.strip() for line in (text or "").splitlines() if line.strip() and not line.startswith("#")}


def missing_secrets(
    git: Git, profile: Profile, ref: str, environment: str, values_ref: str | None = None
) -> list[str]:
    """Secrets required by the schema at `ref` (the release tag) that are absent from the vault index at
    `values_ref` (default: same ref). Vault values are environment state, so releases check them on the
    default branch: `agentctl secrets set` after tagging unblocks a held release."""
    base = profile.deploy_section.playbook_dir.strip("/")
    specs = parse_schema(git.show_file(ref, f"{base}/secrets.schema.yml"))
    index_ref = values_ref or ref
    present = parse_index(git.show_file(index_ref, f"{base}/group_vars/{environment}/{INDEX_NAME}"))
    return [name for name in required_for(specs, environment) if name not in present]


def provision_fingerprint(git: Git, profile: Profile, ref: str) -> str:
    """Hash of everything provisioning depends on (provision playbook, roles, inventories, group_vars)."""
    base = profile.deploy_section.playbook_dir.strip("/")
    parts = [f"{base}/{profile.deploy_section.playbooks.provision}", f"{base}/roles", f"{base}/inventories"]
    listing = git.out("ls-tree", "-r", ref, "--", *parts)
    return hashlib.sha256(listing.encode()).hexdigest()


def _as_deploy_user(profile: Profile, argv: list[str]) -> list[str]:
    user = profile.deploy_section.deploy_os_user
    if pwd.getpwuid(os.getuid()).pw_name == user:
        return argv
    return ["sudo", "-u", user, *argv]


@dataclass(frozen=True)
class SecretStore:
    profile: Profile
    runner: Runner
    worktree: Path  # the human's checkout of the default branch

    def vault_file(self, environment: str) -> Path:
        return self.worktree / self.profile.deploy_section.playbook_dir / "group_vars" / environment / VAULT_NAME

    def index_file(self, environment: str) -> Path:
        return self.vault_file(environment).with_name(INDEX_NAME)

    def _decrypt(self, environment: str) -> dict[str, str]:
        vault = self.vault_file(environment)
        if not vault.is_file():
            return {}
        argv = _as_deploy_user(
            self.profile,
            [
                "ansible-vault",
                "view",
                "--vault-password-file",
                self.profile.deploy_section.vault_password_file,
                "-",
            ],
        )
        result = self.runner.run(argv, stdin=vault.read_text(encoding="utf-8"), timeout=120)
        if not result.ok:
            raise CommandError(result.__class__(result.argv, result.returncode, "", "ansible-vault view failed"))
        data = yaml.safe_load(result.stdout) or {}
        return {str(k): str(v) for k, v in data.items()}

    def _encrypt(self, environment: str, values: dict[str, str]) -> None:
        argv = _as_deploy_user(
            self.profile,
            [
                "ansible-vault",
                "encrypt",
                "--vault-password-file",
                self.profile.deploy_section.vault_password_file,
                "--output",
                "-",
                "-",
            ],
        )
        result = self.runner.run(argv, stdin=yaml.safe_dump(values, sort_keys=True), timeout=120)
        if not result.ok:
            raise CommandError(
                result.__class__(result.argv, result.returncode, "", "ansible-vault encrypt failed")
            )
        vault = self.vault_file(environment)
        vault.parent.mkdir(parents=True, exist_ok=True)
        vault.write_text(result.stdout, encoding="utf-8")
        self.index_file(environment).write_text(
            "# names only, maintained by `agentctl secrets set`\n" + "\n".join(sorted(values)) + "\n",
            encoding="utf-8",
        )

    def store(self, environment: str, name: str, value: str | None = None) -> None:
        secret = value if value is not None else getpass.getpass(f"Value for {name} ({environment}): ")
        if not secret:
            raise ValueError("empty value refused")
        values = self._decrypt(environment)
        self._encrypt(environment, {**values, name: secret})

    def names(self, environment: str) -> set[str]:
        return (
            parse_index(self.index_file(environment).read_text(encoding="utf-8"))
            if self.index_file(environment).is_file()
            else set()
        )
