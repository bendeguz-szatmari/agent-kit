"""Fixtures for agentkit-deploy / secrets / profile dry-run tests: a real git project with a bare origin."""

from __future__ import annotations

import copy
import os
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import yaml

from agentkit import db
from agentkit.manifest import build_manifest, hash_tree, write_manifest

REPO_ROOT = Path(__file__).resolve().parents[2]
TEMPLATES_ANSIBLE = REPO_ROOT / "templates" / "ansible"
AGENT_EMAIL = "agent@example.com"
HUMAN_EMAIL = "human@example.com"
NOW = "2026-12-01T00:00:00+00:00"

BASE_PROFILE: dict[str, Any] = {
    "project": {"name": "demo", "description": "A demo project.", "repo_default_branch": "main"},
    "forge": "gitlab",
    "gitlab": {
        "offering": "gitlab.com",
        "host": "gitlab.com",
        "tier": "free",
        "auth_mode": "bot_user",
        "bot_username": "demo-bot",
        "project_path": "group/demo",
        "human_reviewer": "human",
    },
    "git": {"agent_name": "agent-kit", "agent_email": AGENT_EMAIL},
    "stack": {
        "languages": ["python"],
        "backend": {"framework": "none"},
        "frontend": {"framework": "none"},
        "database": {"engine": "none", "orm_or_driver": "none", "migrations": "none"},
        "build_tool": "make",
        "testing": {"unit": "pytest", "e2e": "none"},
        "commands": {"install": "true", "build": "true", "lint": "true", "test_unit": "true"},
    },
    "gate": {"steps": ["lint", "test_unit"]},
    "build": {"command": "true", "artifacts": [{"path": "dist/app.txt", "name": "app.txt"}]},
    "deploy": {
        "playbook_dir": "deploy/ansible",
        "playbooks": {
            "deploy": "test/dummy-test.yml",
            "rollback": "test/rollback-dummy.yml",
            "provision": "provision.yml",
        },
        "environments": {
            "staging": {
                "inventory": "test/inventory.yml",
                "approval": "auto",
                "smoke_check": "test -L {target}/current",
            },
            "production": {
                "inventory": "test/inventory.yml",
                "approval": "human",
                "smoke_check": "test -L {target}/current",
            },
        },
        "targets": {"os": "ubuntu-24.04", "hosts": {}, "tls": "none"},
        "vault_password_file": "/nonexistent/vault-pass",
        "ssh_user": "deploy",
        "deploy_os_user": "deploy",
    },
    "notifications": {"channel": "none"},
}


def make_profile(**sections: dict[str, Any]) -> dict[str, Any]:
    """A valid profile dict; each keyword shallow-merges into that top-level section."""
    data = copy.deepcopy(BASE_PROFILE)
    for name, values in sections.items():
        data[name] = {**data.get(name, {}), **values}
    return data


def git(cwd: Path, *args: str, email: str = HUMAN_EMAIL) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Someone",
        "GIT_AUTHOR_EMAIL": email,
        "GIT_COMMITTER_NAME": "Someone",
        "GIT_COMMITTER_EMAIL": email,
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    done = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=True)
    return done.stdout.strip()


def pin_dummy_target(playbook_dir: Path, target: Path) -> None:
    """agentkit-deploy passes no caller env to ansible, so the dummy inventory gets a literal target dir."""
    inventory = playbook_dir / "test" / "inventory.yml"
    text = inventory.read_text(encoding="utf-8")
    pinned = text.replace("\"{{ lookup('ansible.builtin.env', 'AGENTKIT_DUMMY_TARGET_DIR') }}\"", f'"{target}"')
    assert pinned != text, "dummy inventory format changed"
    inventory.write_text(pinned, encoding="utf-8")


@dataclass(frozen=True)
class DeployProject:
    root: Path
    origin: Path
    target: Path
    vault_pass: Path
    state: Path

    @property
    def artifacts(self) -> Path:
        return self.root / ".agents" / "artifacts"

    @property
    def staged(self) -> Path:
        return self.state / "artifacts"

    @property
    def playbooks(self) -> Path:
        return self.root / "deploy" / "ansible"

    def commit_and_push(self, message: str, *paths: str, email: str = HUMAN_EMAIL) -> None:
        git(self.root, "add", "--", *(paths or (".",)))
        git(self.root, "commit", "-q", "-m", message, email=email)
        git(self.root, "push", "-q", "origin", "HEAD:refs/heads/main", email=email)
        git(self.root, "fetch", "-q", "origin")

    def tag(self, version: str) -> None:
        git(self.root, "tag", "-a", f"v{version}", "-m", f"release {version}")
        git(self.root, "push", "-q", "origin", f"refs/tags/v{version}")

    def build_artifact(self, version: str, content: str | None = None) -> Path:
        """Artifact dir + manifest (agentkit.manifest) + releases row (agentkit.db), like the build step."""
        artifact = self.root / ".agents" / "artifacts" / version
        artifact.mkdir(parents=True)
        (artifact / "app.txt").write_text(content or f"app {version}\n", encoding="utf-8")
        sha = git(self.root, "rev-parse", f"v{version}^{{commit}}")
        manifest = build_manifest(version, f"v{version}", sha, NOW, {"python": "3.12"}, hash_tree(artifact))
        manifest_sha = write_manifest(artifact, manifest)
        conn = db.open_db(self.root / ".agents" / "state" / "pipeline.db")
        db.save_release(
            conn,
            db.ReleaseRow(
                version=version,
                milestone="m1",
                step="built",
                created_at=NOW,
                updated_at=NOW,
                tag_sha=sha,
                artifact_dir=str(artifact),
                artifact_manifest_sha256=manifest_sha,
            ),
        )
        conn.commit()
        conn.close()
        return artifact

    def approve(self, version: str, email: str = HUMAN_EMAIL, environment: str = "production") -> None:
        path = self.root / "releases" / "approvals" / f"{version}-{environment}"
        path.parent.mkdir(parents=True, exist_ok=True)
        previous = path.read_text(encoding="utf-8") if path.is_file() else ""
        path.write_text(previous + f"approved by {email}\n", encoding="utf-8")
        self.commit_and_push(f"approve {version}", str(path.relative_to(self.root)), email=email)

    def current_release(self) -> str:
        return (self.target / "current").resolve().name


@pytest.fixture
def make_profile_data() -> Callable[..., dict[str, Any]]:
    return make_profile


@pytest.fixture
def deploy_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> DeployProject:
    """Project repo with the reference ansible set, tags v1.0.0 and v1.1.0 and built artifacts for both."""
    root, origin, target = tmp_path / "project", tmp_path / "origin.git", tmp_path / "target"
    state = tmp_path / "deploy-state"
    target.mkdir()
    vault_pass = tmp_path / "vault-pass"
    vault_pass.write_text("test-vault-password\n", encoding="utf-8")
    vault_pass.chmod(0o600)
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    git(tmp_path, "init", "-q", "-b", "main", str(root))
    git(root, "remote", "add", "origin", str(origin))

    # requirements.yml is dropped: the dummy playbooks need no collections, and keeping it would make every
    # deploy run `ansible-galaxy` against the network (that path is covered by the infra-check tests).
    shutil.copytree(
        TEMPLATES_ANSIBLE, root / "deploy" / "ansible", ignore=shutil.ignore_patterns("requirements.yml")
    )
    pin_dummy_target(root / "deploy" / "ansible", target)
    environments = {
        name: {**env, "smoke_check": env["smoke_check"].format(target=target)}
        for name, env in BASE_PROFILE["deploy"]["environments"].items()
    }
    profile = make_profile(
        deploy={**BASE_PROFILE["deploy"], "vault_password_file": str(vault_pass), "environments": environments}
    )
    (root / ".agents").mkdir()
    (root / ".agents" / "profile.yaml").write_text(yaml.safe_dump(profile, sort_keys=False), encoding="utf-8")
    (root / ".gitignore").write_text(".agents/*\n!.agents/profile.yaml\n", encoding="utf-8")
    (root / "VERSION").write_text("1.0.0\n", encoding="utf-8")
    project = DeployProject(root, origin, target, vault_pass, state)
    project.commit_and_push("initial")
    project.tag("1.0.0")
    (root / "VERSION").write_text("1.1.0\n", encoding="utf-8")
    project.commit_and_push("bump")
    project.tag("1.1.0")
    project.build_artifact("1.0.0")
    project.build_artifact("1.1.0")

    config = tmp_path / "deploy.yaml"
    config.write_text(
        yaml.safe_dump({"project_root": str(root), "remote_url": str(origin), "state_dir": str(state)}),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENTKIT_DEPLOY_CONFIG", str(config))
    monkeypatch.delenv("SUDO_USER", raising=False)
    monkeypatch.delenv("AGENTKIT_DRY_RUN", raising=False)
    monkeypatch.delenv("AGENTKIT_PROJECT", raising=False)
    monkeypatch.chdir(tmp_path)
    return project


@dataclass(frozen=True)
class AdminRepo:
    """Admin repo mode: the admin repo (profile, approvals) next to the deploy_project code repo."""

    root: Path
    hub: Path

    def commit_and_push(self, message: str, *paths: str, email: str = HUMAN_EMAIL) -> None:
        git(self.root, "add", "--", *(paths or (".",)))
        git(self.root, "commit", "-q", "-m", message, email=email)
        git(self.root, "push", "-q", "origin", "HEAD:refs/heads/main", email=email)

    def approve(self, version: str, email: str = HUMAN_EMAIL, environment: str = "production") -> None:
        path = self.root / "releases" / "approvals" / f"{version}-{environment}"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"approved by {email}\n", encoding="utf-8")
        self.commit_and_push(f"approve {version}", str(path.relative_to(self.root)), email=email)

    def edit_profile(self, email: str, **sections: dict[str, Any]) -> None:
        path = self.root / ".agents" / "profile.yaml"
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        for name, values in sections.items():
            data[name] = {**data.get(name, {}), **values}
        path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
        self.commit_and_push("profile edit", ".agents/profile.yaml", email=email)


@pytest.fixture
def admin_repo(deploy_project: DeployProject, tmp_path: Path) -> AdminRepo:
    """The deploy_project's profile moved to an admin repo (hub + checkout); the deploy config names both
    remotes. Approvals and the profile then only count from the admin repo."""
    hub, root = tmp_path / "admin.git", tmp_path / "admin"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(hub))
    git(tmp_path, "clone", "-q", str(hub), str(root))
    data = yaml.safe_load((deploy_project.root / ".agents" / "profile.yaml").read_text(encoding="utf-8"))
    data["admin_repo"] = {"code_remote_url": str(deploy_project.origin), "default_branch": "main"}
    (root / ".agents").mkdir()
    (root / ".agents" / "profile.yaml").write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    admin = AdminRepo(root, hub)
    admin.commit_and_push("initial admin repo")
    config = Path(os.environ["AGENTKIT_DEPLOY_CONFIG"])
    settings = yaml.safe_load(config.read_text(encoding="utf-8"))
    config.write_text(yaml.safe_dump({**settings, "admin_remote_url": str(hub)}), encoding="utf-8")
    return admin
