"""Tests for agentkit-askpass and the push environment that points git at it."""

from __future__ import annotations

import pytest

from agentkit import askpass
from agentkit.gitops import askpass_env


@pytest.fixture(autouse=True)
def _token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENTKIT_GIT_USERNAME", raising=False)
    monkeypatch.setenv("AGENTKIT_TOKEN_ENV", "FORGE_TOKEN")
    monkeypatch.setenv("FORGE_TOKEN", "secret")


def _run(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], prompt: str) -> tuple[int, str]:
    monkeypatch.setattr("sys.argv", ["agentkit-askpass", prompt])
    code = askpass.main()
    return code, capsys.readouterr().out.strip()


def test_username_defaults_to_oauth2(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    assert _run(monkeypatch, capsys, "Username for 'https://gitlab.com': ") == (0, "oauth2")


def test_username_comes_from_the_environment(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("AGENTKIT_GIT_USERNAME", "x-access-token")

    assert _run(monkeypatch, capsys, "Username for 'https://github.com': ") == (0, "x-access-token")


def test_password_is_the_token(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    assert _run(monkeypatch, capsys, "Password for 'https://x-access-token@github.com': ") == (0, "secret")


def test_push_env_names_token_and_username(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "t")

    env = askpass_env("GITHUB_TOKEN", "x-access-token")

    assert env["AGENTKIT_TOKEN_ENV"] == "GITHUB_TOKEN"
    assert env["AGENTKIT_GIT_USERNAME"] == "x-access-token"
    assert env["GITHUB_TOKEN"] == "t"
    assert env["GIT_TERMINAL_PROMPT"] == "0"
