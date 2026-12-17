"""Tests for agentkit.forge.gitlab pure helpers (matrix, URLs, links)."""

from __future__ import annotations

from typing import Any

from agentkit.forge.gitlab import GitLabInfo, api_base, matrix
from agentkit.profile import AuthMode, GitLabSection, Offering, Tier


def section(**overrides: Any) -> GitLabSection:
    base: dict[str, Any] = {
        "offering": "gitlab.com",
        "host": "gitlab.com",
        "tier": "premium",
        "auth_mode": "project_token",
        "project_path": "group/demo",
        "human_reviewer": "alice",
    }
    return GitLabSection.model_validate({**base, **overrides})


def test_matrix_com_free_allows_only_bot_user() -> None:
    result = matrix(Offering.COM, Tier.FREE)

    assert result.allowed_auth == (AuthMode.BOT_USER,)
    assert result.recommended_auth is AuthMode.BOT_USER


def test_matrix_com_premium_recommends_project_token() -> None:
    result = matrix(Offering.COM, Tier.PREMIUM)

    assert result.recommended_auth is AuthMode.PROJECT_TOKEN
    assert set(result.allowed_auth) == {AuthMode.PROJECT_TOKEN, AuthMode.BOT_USER}


def test_matrix_self_managed_allows_project_token_on_free() -> None:
    result = matrix(Offering.SELF_MANAGED, Tier.FREE)

    assert result.recommended_auth is AuthMode.PROJECT_TOKEN
    assert AuthMode.PROJECT_TOKEN in result.allowed_auth
    assert "ca_cert" in result.tls_note


def test_api_base_for_gitlab_com() -> None:
    assert api_base(section()) == "https://gitlab.com/api/v4"


def test_api_base_for_self_managed_http_host() -> None:
    result = api_base(section(offering="self-managed", host="git.lan:8080", api_protocol="http"))

    assert result == "http://git.lan:8080/api/v4"


def test_gitlab_info_links_and_wording() -> None:
    info = GitLabInfo(section(offering="self-managed", host="git.lan", project_path="group/sub/demo"))

    assert info.project_url() == "https://git.lan/group/sub/demo"
    assert (
        info.file_url("main", "backlog/T-0001.md")
        == "https://git.lan/group/sub/demo/-/blob/main/backlog/T-0001.md"
    )
    assert info.branch_url("feat/T-0001") == "https://git.lan/group/sub/demo/-/tree/feat/T-0001"
    assert (info.mr_term, info.mr_ref(12), info.git_username) == ("MR", "!12", "oauth2")
    assert (info.token_env, info.human_reviewer) == ("GITLAB_TOKEN", "alice")
