"""agentkit-infra-check (spec §7g / §11.5a): reference roles pass; each forbidden pattern fails clearly."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from agentkit import EXIT_FAILURE, EXIT_OK, infracheck
from agentkit.infracheck import Finding, make_dummy_vaults, parse_lint_output, run_checks
from agentkit.procs import SubprocessRunner

pytestmark = [
    pytest.mark.ansible,
    pytest.mark.skipif(shutil.which("ansible-playbook") is None, reason="ansible-playbook not installed"),
]

FIXTURES = Path(__file__).parent / "fixtures"
TEMPLATES_ANSIBLE = Path(__file__).resolve().parents[2] / "templates" / "ansible"
ALLOWLIST = frozenset({"github.com"})

# fixture overlay -> (rule id, message fragment, file the finding points at)
RULE_CASES = {
    "check_mode_false": ("check-mode-false", "check_mode: false", "bad.yml"),
    "delegate_to_localhost": ("local-execution", "delegate_to: localhost", "bad.yml"),
    "local_action": ("local-execution", "local_action", "bad.yml"),
    "connection_local": ("local-execution", "connection: local", "bad.yml"),
    "hosts_localhost": ("local-execution", "hosts: localhost", "bad.yml"),
    "pipe_to_shell": ("pipe-to-shell", "pipes a download into a shell", "bad.yml"),
    "url_not_allowlisted": ("url-allowlist", "evil.example.org is not in deploy.download_allowlist", "bad.yml"),
    "vault_without_no_log": ("vault-no-log", "vault_db_password without no_log", "bad.yml"),
    "ignore_errors": ("ignore-errors", "ignore_errors: true", "bad.yml"),
    "state_latest": ("package-latest", "state: latest", "bad.yml"),
    "plaintext_secret": ("plaintext-secret", "credential outside the vault", "group_vars/all/main.yml"),
    "undeclared_secret": ("secret-undeclared", "vault_api_token is used but not declared", "secrets.schema.yml"),
    "unused_secret": ("secret-unused", "vault_smtp_password is declared but never used", "secrets.schema.yml"),
    "unpinned_collection": ("galaxy", "community.general must pin an exact version", "requirements.yml"),
}


def tree(tmp_path: Path, overlay: str | None = None) -> Path:
    root = tmp_path / "ansible"
    shutil.copytree(FIXTURES / "base", root)
    if overlay is not None:
        shutil.copytree(FIXTURES / overlay, root, dirs_exist_ok=True)
    return root


def check(root: Path) -> list[Finding]:
    return run_checks(SubprocessRunner(), root, ALLOWLIST, skip_lint=True)


def test_base_fixture_is_clean(tmp_path: Path) -> None:
    assert check(tree(tmp_path)) == []


def test_dummy_test_playbook_marker_allows_local_connection(tmp_path: Path) -> None:
    assert check(tree(tmp_path, "dummy_marker_allows_local")) == []


@pytest.mark.parametrize("overlay", sorted(RULE_CASES))
def test_each_policy_rule_fails_with_clear_message(tmp_path: Path, overlay: str) -> None:
    rule, fragment, file = RULE_CASES[overlay]

    findings = check(tree(tmp_path, overlay))

    assert [f.rule for f in findings] == [rule], [f.render() for f in findings]
    [finding] = findings
    assert fragment in finding.message
    assert finding.file == file
    if file == "bad.yml":
        assert finding.line > 0
    assert finding.render().startswith(f"FAIL [{rule}] {file}:")


def test_cli_reports_findings_and_exit_code(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = tree(tmp_path, "pipe_to_shell")
    assert infracheck.main(["--dir", str(root), "--skip-lint", "--allow-host", "github.com"]) == EXIT_FAILURE
    out = capsys.readouterr().out
    assert "1 problem(s)" in out
    assert "FAIL [pipe-to-shell] bad.yml:" in out

    clean = tree(tmp_path / "clean")
    assert infracheck.main(["--dir", str(clean), "--skip-lint", "--allow-host", "github.com"]) == EXIT_OK
    out = capsys.readouterr().out
    assert "agentkit-infra-check: OK" in out
    assert "WARNING: container idempotency run skipped" in out


def test_syntax_error_is_reported(tmp_path: Path) -> None:
    root = tree(tmp_path)
    (root / "broken.yml").write_text(
        "---\n- name: Broken\n  hosts: app\n  tasks:\n    - name: X\n      no_such_keyword_here: 1\n",
        encoding="utf-8",
    )
    assert [f.rule for f in check(root)] == ["syntax"]


def test_dummy_vault_is_encrypted_and_readable_with_throwaway_password(tmp_path: Path) -> None:
    """The syntax check's dummy vault really is an ansible-vault file holding every schema name."""
    copy = tmp_path / "copy"
    copy.mkdir()
    password = tmp_path / "pass"
    password.write_text("throwaway\n", encoding="utf-8")
    schema = [{"name": "vault_a", "environments": ["staging"]}, {"name": "vault_b", "environments": ["prod"]}]

    assert make_dummy_vaults(SubprocessRunner(), copy, schema, password) == []

    staging = copy / "group_vars" / "staging" / "vault.yml"
    assert staging.read_text(encoding="utf-8").startswith("$ANSIBLE_VAULT;")
    shown = subprocess.run(
        ["ansible-vault", "view", "--vault-password-file", str(password), str(staging)],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert set(yaml.safe_load(shown)) == {"vault_a"}


def test_encrypted_vars_files_resolve_with_dummy_vault(tmp_path: Path) -> None:
    """Encrypted vars_files load (not just parse) with the dummy vault on the installed Ansible version."""
    copy = tmp_path / "copy"
    copy.mkdir()
    password = tmp_path / "pass"
    password.write_text("throwaway\n", encoding="utf-8")
    make_dummy_vaults(SubprocessRunner(), copy, [{"name": "vault_x", "environments": ["staging"]}], password)
    (copy / "probe.yml").write_text(
        "---\n- name: Probe\n  hosts: localhost\n  gather_facts: false\n"
        "  vars_files: [group_vars/staging/vault.yml]\n  tasks:\n"
        "    - name: Show\n      ansible.builtin.assert:\n        that: vault_x is match('^dummy-')\n",
        encoding="utf-8",
    )
    done = subprocess.run(
        [
            "ansible-playbook",
            "-i",
            "localhost,",
            "-c",
            "local",
            "--vault-password-file",
            str(password),
            "probe.yml",
        ],
        cwd=copy,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr


def test_parse_lint_output_pairs_rule_and_location() -> None:
    output = (
        "WARNING  /venv/lib/ansible/_ssh_agent.py:18 CryptographyDeprecationWarning DSA is deprecated\n"
        "syntax-check[unknown-module]: couldn't resolve module/action 'community.general.ufw'.\n"
        "roles/common/tasks/main.yml:11:3\n"
        "\n"
        "risky-file-permissions: File permissions unset or incorrect.\n"
        "deploy.yml:20\n"
    )
    assert parse_lint_output(output) == [
        Finding(
            "ansible-lint",
            "roles/common/tasks/main.yml",
            11,
            "syntax-check[unknown-module]: couldn't resolve module/action 'community.general.ufw'.",
        ),
        Finding("ansible-lint", "deploy.yml", 20, "risky-file-permissions: File permissions unset or incorrect."),
    ]


@pytest.mark.skipif(shutil.which("ansible-lint") is None, reason="ansible-lint not installed")
def test_reference_roles_pass_full_check_with_lint(tmp_path: Path) -> None:
    """Full run (galaxy install from the network + lint + syntax + policy) on templates/ansible."""
    findings = run_checks(SubprocessRunner(), TEMPLATES_ANSIBLE, frozenset())
    galaxy = [f for f in findings if f.rule == "galaxy"]
    if galaxy and all("pin an exact version" not in f.message for f in galaxy):
        pytest.skip(f"ansible-galaxy could not install collections (offline?): {galaxy[0].message[-200:]}")
    assert findings == [], "\n".join(f.render() for f in findings)
