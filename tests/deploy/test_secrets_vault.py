"""agentkit.secrets with the real ansible-vault: stdin-only encrypt/view, names index, missing_secrets."""

from __future__ import annotations

import getpass
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from agentkit.gitops import Git
from agentkit.procs import SubprocessRunner
from agentkit.profile import Profile, parse_profile
from agentkit.secrets import SecretStore, missing_secrets

from .conftest import git

pytestmark = [
    pytest.mark.ansible,
    pytest.mark.skipif(shutil.which("ansible-vault") is None, reason="ansible-vault not installed"),
]

SCHEMA = """\
secrets:
  - name: vault_db_password
    description: db
    environments: [staging, production]
  - name: vault_api_key
    description: api
    environments: [production]
  - name: vault_everywhere
    description: no environments means every environment
"""


@pytest.fixture
def profile(tmp_path: Path, make_profile_data: Callable[..., dict[str, Any]]) -> Profile:
    password = tmp_path / "vault-pass"
    password.write_text("s3cret-vault-pass\n", encoding="utf-8")
    password.chmod(0o600)
    data = make_profile_data()
    data["deploy"] = {**data["deploy"], "vault_password_file": str(password), "deploy_os_user": getpass.getuser()}
    return parse_profile(data)


def vault_view(profile: Profile, path: Path) -> str:
    done = subprocess.run(
        ["ansible-vault", "view", "--vault-password-file", profile.deploy.vault_password_file, str(path)],
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout


def test_store_encrypts_via_stdin_and_keeps_names_index(tmp_path: Path, profile: Profile) -> None:
    worktree = tmp_path / "wt"
    store = SecretStore(profile, SubprocessRunner(), worktree)

    store.store("staging", "vault_db_password", "first-value-123")
    store.store("staging", "vault_api_key", "second-value-456")
    store.store("staging", "vault_db_password", "rotated-value-789")

    vault = store.vault_file("staging")
    raw = vault.read_text(encoding="utf-8")
    assert raw.startswith("$ANSIBLE_VAULT;1.1;AES256")
    assert "value" not in raw
    plain = vault_view(profile, vault)
    assert "vault_db_password: rotated-value-789" in plain
    assert "vault_api_key: second-value-456" in plain
    assert store.names("staging") == {"vault_db_password", "vault_api_key"}
    index = store.index_file("staging").read_text(encoding="utf-8")
    assert "value" not in index.split("\n", 1)[1]
    assert store.names("production") == set()


def test_store_refuses_empty_value(tmp_path: Path, profile: Profile) -> None:
    store = SecretStore(profile, SubprocessRunner(), tmp_path)
    with pytest.raises(ValueError, match="empty"):
        store.store("staging", "vault_db_password", "")
    assert not store.vault_file("staging").exists()


def test_wrong_vault_password_fails_without_leaking(tmp_path: Path, profile: Profile) -> None:
    store = SecretStore(profile, SubprocessRunner(), tmp_path)
    store.store("staging", "vault_db_password", "first-value-123")
    Path(profile.deploy.vault_password_file).write_text("another-password\n", encoding="utf-8")

    with pytest.raises(Exception, match="ansible-vault view failed") as exc:
        store.store("staging", "vault_api_key", "x-value-000")
    assert "first-value-123" not in str(exc.value)


def test_missing_secrets_reads_schema_and_index_at_ref(tmp_path: Path, profile: Profile) -> None:
    repo = tmp_path / "repo"
    git(tmp_path, "init", "-q", "-b", "main", str(repo))
    base = repo / "deploy" / "ansible"
    base.mkdir(parents=True)
    (base / "secrets.schema.yml").write_text(SCHEMA, encoding="utf-8")
    store = SecretStore(profile, SubprocessRunner(), repo)
    store.store("staging", "vault_db_password", "value-for-staging")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "schema + staging index")
    gitops = Git(SubprocessRunner(), repo)

    assert missing_secrets(gitops, profile, "HEAD", "staging") == ["vault_everywhere"]
    assert missing_secrets(gitops, profile, "HEAD", "production") == [
        "vault_api_key",
        "vault_db_password",
        "vault_everywhere",
    ]

    store.store("staging", "vault_everywhere", "value-everywhere")
    assert missing_secrets(gitops, profile, "HEAD", "staging") == ["vault_everywhere"]  # not committed yet
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "more")
    assert missing_secrets(gitops, profile, "HEAD", "staging") == []
