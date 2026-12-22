"""Tests for agentkit.branchpaths and the MR description sections that use it."""

from __future__ import annotations

from agentkit.branchpaths import build_config_changes, deploy_requirements_path, protected_changes
from agentkit.mrdesc import GATE_BANNER, release_mr_description, task_mr_description


def test_protected_changes_match_approvals_and_vaults_at_any_depth() -> None:
    paths = [
        "releases/approvals/1.0.0-production",
        "releases/notes.md",
        "deploy/ansible/group_vars/production/vault.yml",
        "deploy/ansible/group_vars/staging/vault.index",
        "deploy/ansible/group_vars/staging/vault.yml.example",
        "vault.yml",
        "src/app.py",
    ]

    assert protected_changes(paths) == [
        "releases/approvals/1.0.0-production",
        "deploy/ansible/group_vars/production/vault.yml",
        "deploy/ansible/group_vars/staging/vault.index",
        "vault.yml",
    ]


def test_protected_changes_match_github_actions_workflows_and_actions() -> None:
    paths = [
        ".github/workflows/ci.yml",
        ".github/actions/setup/action.yml",
        ".github/CODEOWNERS",
        ".github/dependabot.yml",
        "docs/.github/workflows/example.yml",
    ]

    assert protected_changes(paths) == [".github/workflows/ci.yml", ".github/actions/setup/action.yml"]


def test_protected_changes_match_design_material_at_the_root_only() -> None:
    paths = ["design/T-0001/form.html", "design/README.md", "src/design/button.tsx", "designs/x.html"]

    assert protected_changes(paths) == ["design/T-0001/form.html", "design/README.md"]


def test_build_config_changes_match_common_names_and_extra_paths() -> None:
    # Arrange
    paths = [
        "package.json",
        "web/pnpm-lock.yaml",
        "app/build.gradle.kts",
        "gradle/wrapper/gradle-wrapper.properties",
        "pom.xml",
        "pyproject.toml",
        "tests/conftest.py",
        "Makefile",
        "web/vite.config.ts",
        "web/vitest.config.mts",
        "playwright.config.ts",
        ".agents/profile.yaml",
        "deploy/ansible/requirements.yml",
        "requirements.yml",
        "src/main.py",
        "README.md",
    ]

    # Act
    hits = build_config_changes(paths, (deploy_requirements_path("deploy/ansible/"),))

    # Assert
    assert hits == paths[:13]


def test_task_description_has_banner_and_build_config_section() -> None:
    text = task_mr_description(lambda _name: None, "T-0001", "lint ✓", "url", "alice", ["package.json"])

    assert GATE_BANNER in text
    assert "## ⚠️ Build/test configuration changed" in text
    assert "- `package.json`" in text


def test_task_description_without_build_config_changes_has_no_section() -> None:
    text = task_mr_description(lambda _name: None, "T-0001", "lint ✓", "url", "alice")

    assert GATE_BANNER in text
    assert "Build/test configuration" not in text


def test_release_description_has_banner_and_section() -> None:
    text = release_mr_description("notes", "1.0.0", ["T-0001"], ["pyproject.toml"])

    assert GATE_BANNER in text
    assert "- `pyproject.toml`" in text
    assert text.index("Build/test configuration") < text.index("## Release notes")


def test_release_description_appends_staging_checklist_one_heading_level_up() -> None:
    checklist = (
        "### Check on staging before approving production\n\n- [ ] AC-1: x\n\n#### Deployment changes\n\n- y"
    )

    text = release_mr_description("notes", "1.0.0", ["T-0001"], (), checklist)

    assert text.index("## Tasks") < text.index("## Check on staging before approving production")
    assert "\n### Deployment changes\n" in text
    assert "- [ ] AC-1: x" in text


def test_task_description_puts_design_material_next_to_screenshots() -> None:
    text = task_mr_description(
        lambda _name: None,
        "T-0001",
        "lint ✓",
        "url",
        "alice",
        design=[("design/T-0001/form.html", "https://h/main/design/T-0001/form.html")],
        screenshots=[("specs/T-0001/screenshots/AC-1-form.png", "https://h/feat/AC-1-form.png")],
    )

    assert "## Design check" in text
    assert "- [design/T-0001/form.html](https://h/main/design/T-0001/form.html)" in text
    assert "- [specs/T-0001/screenshots/AC-1-form.png](https://h/feat/AC-1-form.png)" in text


def test_task_description_without_design_or_screenshots_has_no_design_section() -> None:
    assert "Design check" not in task_mr_description(lambda _name: None, "T-0001", "lint ✓", "url", "alice")


def test_task_description_in_admin_mode_names_files_and_embeds_uploads() -> None:
    text = task_mr_description(
        lambda _name: None,
        "T-0001",
        "lint ✓",
        "`backlog/T-0001-x.md` in the admin repo",
        "alice",
        design=[("design/T-0001/form.html", "")],
        screenshots=[
            ("specs/T-0001/screenshots/a.png", "![a.png](/uploads/1/a.png)"),
            ("specs/T-0001/screenshots/b.png", ""),
        ],
    )

    assert "- `design/T-0001/form.html` (in the admin repo)" in text
    assert "- `specs/T-0001/screenshots/a.png`\n\n  ![a.png](/uploads/1/a.png)" in text
    assert "- `specs/T-0001/screenshots/b.png` (in the admin repo)" in text
