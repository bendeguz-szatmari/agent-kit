"""§11.6: validation and `agentkit-orchestrate --dry-run` for the three GitLab setups."""

from __future__ import annotations

import warnings
from collections.abc import Callable
from pathlib import Path
from typing import Any

import certifi
import pytest
import yaml

from agentkit import EXIT_OK, orchestrator
from agentkit import profile as profile_mod
from agentkit.forge.gitlab import HttpGitLab
from agentkit.profile import parse_profile

from .conftest import git

DOMAIN = "# Domain\n\nA demo domain description.\n"
TASK = """\
---
id: T-0001
title: First task
type: feature
status: todo
priority: 1
depends_on: []
---

## What and why
Something useful.
"""


def gitlab_free() -> dict[str, Any]:
    return {
        "offering": "gitlab.com",
        "host": "gitlab.com",
        "tier": "free",
        "auth_mode": "bot_user",
        "bot_username": "demo-bot",
        "project_path": "acme/shop",
    }


def gitlab_premium() -> dict[str, Any]:
    return {
        "offering": "gitlab.com",
        "host": "gitlab.com",
        "tier": "premium",
        "auth_mode": "project_token",
        "bot_username": "",
        "project_path": "acme/platform/shop",
    }


def gitlab_self_managed(protocol: str, ca_cert: str) -> dict[str, Any]:
    return {
        "offering": "self-managed",
        "host": "git.internal.example:8443",
        "tier": "ultimate",
        "api_protocol": protocol,
        "ca_cert": ca_cert,
        "auth_mode": "project_token",
        "bot_username": "",
        "project_path": "team/shop",
    }


CASES = [
    pytest.param(gitlab_free(), "https://gitlab.com/api/v4", "bot_user (demo-bot)", id="com-free-bot-user"),
    pytest.param(gitlab_premium(), "https://gitlab.com/api/v4", "project_token", id="com-premium-project-token"),
    pytest.param(
        gitlab_self_managed("https", certifi.where()),
        "https://git.internal.example:8443/api/v4",
        "project_token",
        id="self-managed-https-ca-cert",
    ),
    pytest.param(
        gitlab_self_managed("http", ""),
        "http://git.internal.example:8443/api/v4",
        "project_token",
        id="self-managed-http",
    ),
]


@pytest.fixture
def make_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make_profile_data: Callable[..., dict[str, Any]]
) -> Callable[[dict[str, Any]], Path]:
    monkeypatch.delenv("AGENTKIT_DRY_RUN", raising=False)
    monkeypatch.delenv("AGENTKIT_PROJECT", raising=False)
    monkeypatch.delenv("GITLAB_TOKEN", raising=False)

    def make(gitlab: dict[str, Any]) -> Path:
        root = tmp_path / "project"
        (root / ".agents").mkdir(parents=True)
        (root / "backlog").mkdir()
        data = make_profile_data(gitlab=gitlab)
        (root / ".agents" / "profile.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")
        (root / ".agents" / "domain.md").write_text(DOMAIN, encoding="utf-8")
        (root / "backlog" / "T-0001-first-task.md").write_text(TASK, encoding="utf-8")
        git(tmp_path, "init", "-q", "-b", "main", str(root))
        git(root, "add", ".")
        git(root, "commit", "-q", "-m", "init")
        return root

    return make


@pytest.mark.parametrize(("gitlab", "api", "identity"), CASES)
def test_validate_and_dry_run(
    make_project: Callable[[dict[str, Any]], Path],
    capsys: pytest.CaptureFixture[str],
    gitlab: dict[str, Any],
    api: str,
    identity: str,
) -> None:
    root = make_project(gitlab)

    assert profile_mod.main(["--project", str(root)]) == EXIT_OK
    assert "OK:" in capsys.readouterr().out

    assert orchestrator.main(["--project", str(root), "--dry-run"]) == EXIT_OK

    captured = capsys.readouterr()
    assert (
        f"dry-run: GitLab API {api} project={gitlab['project_path']}; agent identity {identity} (DryRunForge)"
        in captured.out
    )
    assert "dry-run: agent commits as agent-kit <agent@example.com>" in captured.out
    assert "dry-run: 1 eligible candidate(s): T-0001" in captured.out
    # A dry run creates no state: no pipeline.db, no runtime directories, no logs.
    assert not (root / ".agents" / "state" / "pipeline.db").exists()
    assert not (root / ".agents" / "state").exists()
    assert not (root / ".agents" / "logs").exists()


@pytest.mark.parametrize(("gitlab", "api", "identity"), CASES)
def test_http_client_uses_api_base_token_header_and_ca(
    make_profile_data: Callable[..., dict[str, Any]], gitlab: dict[str, Any], api: str, identity: str
) -> None:
    section = parse_profile(make_profile_data(gitlab=gitlab)).gitlab
    assert section is not None
    client_owner = HttpGitLab(section=section, token="glpat-test")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)  # httpx >= 0.28 deprecates verify=<path str>
        client = client_owner.client

    assert str(client.base_url).rstrip("/") == api
    assert client.headers["PRIVATE-TOKEN"] == "glpat-test"
    assert client_owner._project.endswith(gitlab["project_path"].replace("/", "%2F"))
    client.close()


def test_gitlab_com_free_rejects_project_token(make_profile_data: Callable[..., dict[str, Any]]) -> None:
    with pytest.raises(Exception, match="Premium/Ultimate"):
        parse_profile(make_profile_data(gitlab={**gitlab_free(), "auth_mode": "project_token"}))


def test_gitlab_com_rejects_custom_ca(make_profile_data: Callable[..., dict[str, Any]]) -> None:
    with pytest.raises(Exception, match="self-managed only"):
        parse_profile(make_profile_data(gitlab={**gitlab_premium(), "ca_cert": "/etc/ssl/ca.pem"}))
