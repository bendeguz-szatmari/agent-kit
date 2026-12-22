"""AdminRepoStore against real git repos: a bare hub, the orchestrator's checkout and a human's clone."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from agentkit.adminstore import AdminRepoStore, AdminStoreError
from agentkit.gitops import Git, Identity
from agentkit.procs import SubprocessRunner

AGENT = Identity("agent-kit", "agent@example.com")
TASK = "---\nid: T-0001\ntitle: Greeting\ntype: feature\nstatus: todo\n---\n\nText.\n"


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def hub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    gitconfig = tmp_path / "gitconfig"
    gitconfig.write_text("[user]\n\tname = Alice\n\temail = alice@example.com\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(gitconfig))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    hub = tmp_path / "admin.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(hub))
    seed = tmp_path / "seed"
    git(tmp_path, "clone", "-q", str(hub), str(seed))
    (seed / "backlog").mkdir()
    (seed / "backlog" / "T-0001-greeting.md").write_text(TASK, encoding="utf-8")
    git(seed, "add", "-A")
    git(seed, "commit", "-q", "-m", "initial")
    git(seed, "push", "-q", "origin", "main")
    return hub


def checkout(hub: Path, name: str) -> Path:
    path = hub.parent / name
    git(hub.parent, "clone", "-q", str(hub), str(path))
    return path


def store_for(path: Path) -> AdminRepoStore:
    runner = SubprocessRunner()
    return AdminRepoStore(Git(runner, path), runner, "main")


def test_write_specs_commits_to_the_hub_as_the_agent(hub: Path) -> None:
    store = store_for(checkout(hub, "orch"))

    sha = store.write_specs("T-0001", {"story.md": b"# Story\n", "shot.png": b"\x89PNG\x00"}, "docs: story", AGENT)

    assert sha is not None
    assert git(hub, "log", "-1", "--format=%an <%ae> %s", "main") == "agent-kit <agent@example.com> docs: story"
    assert store.spec("T-0001", "story.md", branch=None) == "# Story\n"
    assert git(hub, "cat-file", "-s", "main:specs/T-0001/shot.png") == "5"


def test_write_specs_deletes_and_skips_empty_commits(hub: Path) -> None:
    store = store_for(checkout(hub, "orch"))
    store.write_specs("T-0001", {"qa-report.md": b"FAIL\n"}, "qa", AGENT)

    assert store.write_specs("T-0001", {"qa-report.md": None}, "drop report", AGENT) is not None
    assert store.spec("T-0001", "qa-report.md", branch=None) is None
    assert store.write_specs("T-0001", {"qa-report.md": None}, "again", AGENT) is None


class HumanPushesFirst(SubprocessRunner):
    """Lands a human commit on the hub just before the store's first push, so that push is rejected."""

    def __init__(self, human: Path) -> None:
        super().__init__()
        self.human = human
        self.pushes = 0

    def run(self, argv, **kwargs):  # type: ignore[no-untyped-def,override]
        if list(argv[:2]) == ["git", "push"]:
            self.pushes += 1
            if self.pushes == 1:
                (self.human / "backlog" / "T-0002-more.md").write_text(TASK.replace("T-0001", "T-0002"))
                git(self.human, "add", "-A")
                git(self.human, "commit", "-q", "-m", "human edit")
                git(self.human, "push", "-q", "origin", "main")
        return super().run(argv, **kwargs)


def test_a_rejected_push_is_retried_on_the_new_tip(hub: Path) -> None:
    runner = HumanPushesFirst(checkout(hub, "human"))
    store = AdminRepoStore(Git(runner, checkout(hub, "orch")), runner, "main")

    store.write_specs("T-0001", {"story.md": b"x\n"}, "docs: story", AGENT)

    assert runner.pushes == 2
    assert git(hub, "log", "--format=%s", "main").splitlines()[:2] == ["docs: story", "human edit"]


def test_mark_done_sets_the_backlog_status(hub: Path) -> None:
    store = store_for(checkout(hub, "orch"))

    store.mark_done("T-0001", "T-0001-greeting.md", AGENT)

    assert "status: done" in git(hub, "show", "main:backlog/T-0001-greeting.md")
    assert git(hub, "log", "-1", "--format=%s", "main") == "chore(backlog): T-0001 done"


def test_commit_human_refuses_the_agent_identity(hub: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = store_for(checkout(hub, "orch"))
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "agent@example.com")
    git(hub.parent / "orch", "config", "user.email", "agent@example.com")

    with pytest.raises(AdminStoreError, match="agent identity"):
        store.commit_human({"backlog/x.md": "x"}, "edit", agent_email="agent@example.com", dry_run=False)
