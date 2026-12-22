"""Admin repo mode in the runner: the admin snapshot sits next to the code as .agentkit/, the agent's spec
changes come back through the outbox, and nothing of .agentkit/ ever reaches a code commit."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from test_runner_exchange import IDENTITY, agent_call, client_for, git, isolated_git, repo  # noqa: F401

from agentkit.agents import AgentRequest, AgentResult, agents_definition, build_command
from agentkit.gitops import Git
from agentkit.procs import SubprocessRunner

AGENT_MD = (
    "---\nname: developer\ndescription: agent-kit developer.\ntools: Read, Edit, Bash\nmodel: opus\n---\n\n"
    "You are the developer.\n"
)


@pytest.fixture
def admin(tmp_path: Path) -> Path:
    root = tmp_path / "admin"
    root.mkdir()
    git("init", "-q", "-b", "main", cwd=root)
    (root / ".claude" / "agents").mkdir(parents=True)
    (root / ".claude" / "agents" / "developer.md").write_text(AGENT_MD, encoding="utf-8")
    (root / ".claude" / "settings.json").write_text('{"hooks": {}}\n', encoding="utf-8")
    (root / "specs" / "T-0001").mkdir(parents=True)
    (root / "specs" / "T-0001" / "design.md").write_text("# Design\n", encoding="utf-8")
    (root / "specs" / "T-0001" / "qa-report.md").write_text("FAIL\n", encoding="utf-8")
    (root / "backlog").mkdir()
    (root / "backlog" / "T-0001-x.md").write_text("status: todo\n", encoding="utf-8")
    git("add", "-A", cwd=root)
    git("commit", "-q", "-m", "initial", cwd=root)
    return root


@dataclass
class SpecWritingAgent:
    """Edits code and spec files, and tries to change the backlog snapshot."""

    requests: list[AgentRequest] = field(default_factory=list)
    seen: dict[str, bool] = field(default_factory=dict)

    def run(self, request: AgentRequest) -> AgentResult:
        self.requests.append(request)
        kit = request.cwd / ".agentkit"
        self.seen["design"] = (kit / "specs" / "T-0001" / "design.md").is_file()
        (request.cwd / "app.txt").write_text("changed\n", encoding="utf-8")
        (kit / "specs" / "T-0001" / "notes.md").write_text("notes\n", encoding="utf-8")
        (kit / "specs" / "T-0001" / "shot.png").write_bytes(b"\x89PNG\x00\x01")
        (kit / "specs" / "T-0001" / "qa-report.md").unlink()
        (kit / "backlog" / "T-0001-x.md").write_text("status: done\n", encoding="utf-8")
        return AgentResult("DONE", "ok")


def test_admin_snapshot_round_trip(repo: Path, admin: Path, tmp_path: Path) -> None:  # noqa: F811
    agent = SpecWritingAgent()
    client = client_for(repo, agent)  # type: ignore[arg-type]
    bundle = client.bundle("T-0001-developer-in", ("refs/heads/feat/T-0001",))
    admin_bundle = client.bundle(
        "T-0001-developer-admin", ("refs/heads/main",), git=Git(SubprocessRunner(), admin)
    )
    call = agent_call(client, bundle).model_copy(
        update={"admin_bundle": admin_bundle, "admin_ref": "refs/heads/main"}
    )

    run = client.agent(call, tmp_path / "logs" / "run.jsonl")

    assert run.result.status == "DONE"
    assert agent.seen["design"]
    (request,) = agent.requests
    assert dict(request.env)["AGENTKIT_ADMIN_DIR"] == ".agentkit"
    assert request.agents_file is not None and request.settings_file is not None
    assert not request.agents_file.is_relative_to(request.cwd)
    assert json.loads(request.agents_file.read_text())["developer"]["tools"] == ["Read", "Edit", "Bash"]
    # spec changes come back; the backlog edit does not
    assert dict(run.specs) == {
        "specs/T-0001/notes.md": b"notes\n",
        "specs/T-0001/shot.png": b"\x89PNG\x00\x01",
        "specs/T-0001/qa-report.md": None,
    }
    # the code commit has the code change and nothing of .agentkit/
    files = git("ls-tree", "-r", "--name-only", "feat/T-0001", cwd=repo).splitlines()
    assert files == [".gitignore", "app.txt"]
    assert not (client.layout.clone("T-0001") / ".agentkit").exists()
    assert list(client.layout.exchange.iterdir()) == []


def test_agents_definition_reads_front_matter(admin: Path) -> None:
    agents = agents_definition(admin / ".claude" / "agents")

    assert agents == {
        "developer": {
            "description": "agent-kit developer.",
            "prompt": "You are the developer.",
            "tools": ["Read", "Edit", "Bash"],
            "model": "opus",
        }
    }


def test_build_command_passes_the_admin_agents_and_settings(tmp_path: Path) -> None:
    request = AgentRequest(
        role="developer", task="T-0001", prompt="go", model="opus", cwd=tmp_path, log_path=tmp_path / "log",
        timeout_s=60, agents_file=tmp_path / "a.json", settings_file=tmp_path / "s.json",
    )  # fmt: skip

    argv = build_command(request)

    assert argv[-5:] == ["--agents", str(tmp_path / "a.json"), "--settings", str(tmp_path / "s.json"), "go"]
    assert "--setting-sources" not in argv
