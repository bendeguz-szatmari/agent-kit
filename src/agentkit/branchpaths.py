"""Path classes in an agent branch's diff that the orchestrator treats specially.

- Protected paths (production approvals, encrypted vaults and their index, GitHub Actions workflows and
  actions, design material) are human-owned: an agent branch touching them is never pushed or offered as
  an MR. Workflows are protected because GitHub runs a pushed branch's workflows, with the repository's
  secrets, before anyone reviews them. Design material is what the agents build against, so they must
  not be able to move it towards what they built.
- Build/test configuration paths decide what the (runner-reported) gate actually runs; the MR
  description lists them so the human reviews them explicitly.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from fnmatch import fnmatchcase
from pathlib import PurePosixPath

from agentkit.approvals import APPROVAL_DIR
from agentkit.backlog import DESIGN_DIR

GITHUB_ACTIONS_DIRS = (".github/workflows", ".github/actions")
PROTECTED_DIRS = (APPROVAL_DIR, *GITHUB_ACTIONS_DIRS, DESIGN_DIR)
PROTECTED_NAMES = ("vault.yml", "vault.index")

BUILD_CONFIG_NAMES = (
    "package.json",
    "package-lock.json",
    "npm-shrinkwrap.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "pnpm-workspace.yaml",
    "bun.lock",
    "bun.lockb",
    ".npmrc",
    "*.gradle*",
    "gradlew",
    "gradlew.bat",
    "gradle-wrapper.properties",
    "gradle-wrapper.jar",
    "pom.xml",
    "mvnw",
    "pyproject.toml",
    "setup.cfg",
    "setup.py",
    "tox.ini",
    "noxfile.py",
    "pytest.ini",
    "conftest.py",
    "uv.lock",
    "poetry.lock",
    "Pipfile",
    "Pipfile.lock",
    "requirements*.txt",
    "Makefile",
    "GNUmakefile",
    "*.config.js",
    "*.config.ts",
    "*.config.mjs",
    "*.config.cjs",
    "vitest.*",
    "jest.*",
    "playwright.*",
    "go.mod",
    "go.sum",
    "Cargo.toml",
    "Cargo.lock",
    "Gemfile",
    "Gemfile.lock",
    "composer.json",
    "composer.lock",
)
BUILD_CONFIG_PATHS = (".agents/profile.yaml",)


def protected_changes(paths: Iterable[str]) -> list[str]:
    """Paths under releases/approvals/, .github/workflows/, .github/actions/ or design/, or named vault.yml
    / vault.index (at any depth)."""
    hits = []
    for path in paths:
        pure = PurePosixPath(path)
        in_dir = any(pure.is_relative_to(directory) for directory in PROTECTED_DIRS)
        if in_dir or pure.name in PROTECTED_NAMES:
            hits.append(path)
    return hits


def build_config_changes(paths: Iterable[str], extra_paths: Sequence[str] = ()) -> list[str]:
    """Changed paths matching common build/test configuration names, or one of `extra_paths` exactly."""
    exact = {*BUILD_CONFIG_PATHS, *(p.strip("/") for p in extra_paths)}
    return [
        path
        for path in paths
        if path in exact or any(fnmatchcase(PurePosixPath(path).name, name) for name in BUILD_CONFIG_NAMES)
    ]


def deploy_requirements_path(playbook_dir: str) -> str:
    return f"{playbook_dir.strip('/')}/requirements.yml"


def protected_reason(hits: Sequence[str]) -> str:
    listing = ", ".join(hits[:10]) + (" …" if len(hits) > 10 else "")
    return (
        "the branch changes human-owned files (production approvals, vaults, GitHub Actions workflows or "
        "design material), so "
        "it was not pushed: "
        f"{listing}. Remove these changes from the branch (or make them yourself on the default branch), "
        "then resume the task."
    )
