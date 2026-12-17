"""Shared fixtures for unit tests."""

from __future__ import annotations

import copy
from typing import Any

import pytest

VALID_PROFILE: dict[str, Any] = {
    "project": {"name": "demo", "description": "Demo project"},
    "forge": "gitlab",
    "gitlab": {
        "offering": "gitlab.com",
        "host": "gitlab.com",
        "tier": "premium",
        "auth_mode": "project_token",
        "project_path": "group/demo",
        "human_reviewer": "alice",
    },
    "git": {"agent_name": "agent-kit", "agent_email": "agent@example.com"},
    "stack": {
        "languages": ["python"],
        "backend": {"framework": "fastapi"},
        "frontend": {"framework": "none"},
        "database": {"engine": "sqlite", "orm_or_driver": "sqlite3", "migrations": "none"},
        "build_tool": "uv",
        "testing": {"unit": "pytest", "e2e": "playwright"},
        "commands": {
            "install": "uv sync",
            "build": "uv build",
            "lint": "uv run ruff check",
            "test_unit": "uv run pytest",
        },
    },
    "gate": {"steps": ["lint", "test_unit"]},
    "build": {"command": "uv build", "artifacts": [{"path": "dist", "name": "dist"}]},
    "deploy": {
        "environments": {
            "staging": {"inventory": "inv/staging", "approval": "auto", "smoke_check": "curl -f x"},
        },
        "targets": {"os": "debian", "hosts": {"staging": [{"host": "s1"}]}, "tls": "none"},
        "vault_password_file": "/etc/agentkit/vault",
        "ssh_user": "ops",
    },
    "notifications": {"discord": {"mention_user_id": "123456789"}},
}


@pytest.fixture
def profile_raw() -> dict[str, Any]:
    """A deep copy of a valid raw profile mapping, safe to modify per test."""
    return copy.deepcopy(VALID_PROFILE)
