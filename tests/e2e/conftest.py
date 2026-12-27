"""Fixtures for end-to-end tests: isolated git config and environment, project factory."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from harness import HUMAN_EMAIL, HUMAN_NAME, Project, create_admin_project, create_project

from agentkit import cli, diskcheck

ISOLATED_VARS = (
    "AGENTKIT_PROJECT",
    "AGENTKIT_DRY_RUN",
    "AGENTKIT_DEPLOY_CONFIG",
    "SUDO_USER",
    "DISCORD_WEBHOOK_ALERTS",
    "DISCORD_WEBHOOK_LOG",
    "SLACK_WEBHOOK_ALERTS",
    "SLACK_WEBHOOK_LOG",
    "GIT_AUTHOR_NAME",
    "GIT_AUTHOR_EMAIL",
    "GIT_COMMITTER_NAME",
    "GIT_COMMITTER_EMAIL",
    "GIT_DIR",
    "GIT_WORK_TREE",
)


@pytest.fixture(autouse=True)
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Git as the human by default, no global/system git config, no real webhooks or tokens."""
    for name in ISOLATED_VARS:
        monkeypatch.delenv(name, raising=False)
    gitconfig = tmp_path / "gitconfig"
    gitconfig.write_text(
        f"[user]\n\tname = {HUMAN_NAME}\n\temail = {HUMAN_EMAIL}\n"
        "[init]\n\tdefaultBranch = main\n[commit]\n\tgpgsign = false\n[tag]\n\tgpgsign = false\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(gitconfig))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GITLAB_TOKEN", "test-token")
    target = tmp_path / "dummy-target"
    target.mkdir()
    monkeypatch.setenv("AGENTKIT_DUMMY_TARGET_DIR", str(target))
    # The machine running the tests may have a full disk: no disk_low alert unless a test asks for one.
    monkeypatch.setattr(diskcheck, "disk_usages", lambda paths: [])


@pytest.fixture
def make_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., Project]:
    """Factory for a temp project; also routes `agentctl` (cli.main) through the project's fakes."""

    def factory(backlog: dict[str, str], **kwargs: Any) -> Project:
        admin = kwargs.pop("admin", False)
        project = (
            create_admin_project(tmp_path, backlog, **kwargs)
            if admin
            else create_project(tmp_path, backlog, **kwargs)
        )
        real_make_ctx = cli.make_ctx

        def make_ctx(paths: Any, profile: Any, **kw: Any) -> Any:
            kw["forge"] = project.forge
            return real_make_ctx(
                paths, profile, **kw, runner=project.runner, transport=project.transport, channel=project.channel
            )

        monkeypatch.setattr(cli, "make_ctx", make_ctx)
        return project

    return factory
