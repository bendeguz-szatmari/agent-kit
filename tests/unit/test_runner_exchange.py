"""Bundle exchange through LocalRunnerTransport: round trip, rebase, scrubbed env, artifact outbox."""

from __future__ import annotations

import json
import os
import subprocess
import time
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from agentkit.agents import AgentRequest, AgentResult
from agentkit.artifactstore import ArtifactError
from agentkit.clock import FixedClock
from agentkit.gitops import Git, Identity
from agentkit.procs import SubprocessRunner
from agentkit.runner import LocalRunnerTransport
from agentkit.runnerclient import RunnerClient, RunnerError, git_identity
from agentkit.runnerconfig import local_layout
from agentkit.runnerexec import Emit, ResultBackend
from agentkit.runnerproto import AgentCall, ArtifactGlob, StepSpec
from agentkit.runnerwork import collect_artifacts

IDENTITY = Identity("agent-kit", "agent@example.com")
HUMAN = {"GIT_AUTHOR_NAME": "H", "GIT_AUTHOR_EMAIL": "h@example.com", "GIT_COMMITTER_NAME": "H",
         "GIT_COMMITTER_EMAIL": "h@example.com"}  # fmt: skip


def git(*args: str, cwd: Path) -> str:
    result = subprocess.run(
        ["git", *args], cwd=cwd, env={**os.environ, **HUMAN}, capture_output=True, text=True, check=True
    )
    return result.stdout.strip()


@pytest.fixture(autouse=True)
def isolated_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = tmp_path / "gitconfig"
    config.write_text("[init]\n\tdefaultBranch = main\n[commit]\n\tgpgsign = false\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


@dataclass
class WritingAgent:
    """Writes a file in its cwd (the runner's clone) and records what it was given."""

    requests: list[AgentRequest] = field(default_factory=list)

    def run(self, request: AgentRequest) -> AgentResult:
        self.requests.append(request)
        (request.cwd / "agent.txt").write_text(f"written by {request.role}\n", encoding="utf-8")
        return AgentResult("DONE", "wrote agent.txt")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    git("init", "-q", "-b", "main", cwd=root)
    (root / ".gitignore").write_text(".agents/\n", encoding="utf-8")
    (root / "app.txt").write_text("base\n", encoding="utf-8")
    git("add", "-A", cwd=root)
    git("commit", "-q", "-m", "initial", cwd=root)
    git("branch", "feat/T-0001", cwd=root)
    return root


def client_for(root: Path, agent: WritingAgent) -> RunnerClient:
    transport = LocalRunnerTransport(local_layout(root), ResultBackend(agent))
    clock = FixedClock(datetime(2026, 12, 1, tzinfo=UTC))
    return RunnerClient(transport, Git(SubprocessRunner(), root), "project", clock)


def agent_call(client: RunnerClient, bundle: str | None) -> AgentCall:
    return AgentCall(
        project="project",
        workspace="T-0001",
        task="T-0001",
        role="developer",
        model="opus",
        prompt="write agent.txt",
        timeout_s=60,
        branch="feat/T-0001",
        bundle=bundle,
        identity=git_identity(IDENTITY),
        commit_message="feat(T-0001): implementation",
    )


@dataclass(frozen=True)
class KilledBackend:
    """An agent that worked for a while and was killed by the timeout: no result event."""

    crash: bool = False

    def run(self, request: AgentRequest, emit: Emit) -> bool:
        usage = {"input_tokens": 0, "cache_read_input_tokens": 10_000_000, "output_tokens": 0}
        message = {"id": "m1", "model": "claude-sonnet-5-5", "usage": usage, "content": []}
        emit(json.dumps({"type": "assistant", "message": message}))
        time.sleep(0.05)
        if self.crash:
            raise OSError("disk full")
        return True


@pytest.mark.parametrize(("crash", "reason"), [(False, "timed out after 60s"), (True, "runner failed")])
def test_a_killed_run_keeps_its_time_and_estimated_cost(
    repo: Path, tmp_path: Path, crash: bool, reason: str
) -> None:
    transport = LocalRunnerTransport(local_layout(repo), KilledBackend(crash))
    client = RunnerClient(
        transport, Git(SubprocessRunner(), repo), "project", FixedClock(datetime(2026, 12, 1, tzinfo=UTC))
    )
    bundle = client.bundle("T-0001-developer-in", ("refs/heads/feat/T-0001",))

    result = client.agent(agent_call(client, bundle), tmp_path / "run.jsonl").result

    assert result.status == "FAIL"
    assert reason in result.reason
    assert result.duration_s >= 0.05
    assert (result.cost_usd, result.cost_estimated) == (pytest.approx(1.0), True)


def test_agent_round_trip_commits_in_the_runner_clone_and_fetches_the_bundle(repo: Path, tmp_path: Path) -> None:
    # Arrange
    agent = WritingAgent()
    client = client_for(repo, agent)
    bundle = client.bundle("T-0001-developer-in", ("refs/heads/feat/T-0001",))

    # Act
    run = client.agent(agent_call(client, bundle), tmp_path / "logs" / "run.jsonl")

    # Assert: the agent ran in the runner's own clone, never in the project
    assert run.result.status == "DONE"
    (request,) = agent.requests
    clone = client.layout.clone("T-0001")
    assert request.cwd == clone
    env = dict(request.env)
    assert env["AGENTKIT_PROJECT"] == env["AGENTKIT_WORKTREE"] == str(clone)
    assert not (repo / "agent.txt").exists()
    # the leftover was committed as the agent there and came back through the bundle
    assert git("show", "feat/T-0001:agent.txt", cwd=repo) == "written by developer"
    assert git("log", "-1", "--format=%ae %s", "feat/T-0001", cwd=repo) == (
        "agent@example.com feat(T-0001): implementation"
    )
    # exchange files are cleaned up; the log holds the stream
    assert list(client.layout.exchange.iterdir()) == []
    assert "STATUS: DONE" in (tmp_path / "logs" / "run.jsonl").read_text(encoding="utf-8")


def test_symlinked_outbox_bundle_is_refused(repo: Path, tmp_path: Path) -> None:
    client = client_for(repo, WritingAgent())
    outbox = client.layout.outbox
    outbox.mkdir(parents=True)
    (tmp_path / "elsewhere.bundle").write_text("x", encoding="utf-8")
    (outbox / "T-0001-developer.bundle").symlink_to(tmp_path / "elsewhere.bundle")

    with pytest.raises(Exception, match="not a regular file"):
        client.fetch("T-0001-developer.bundle", "refs/heads/feat/T-0001", "refs/heads/feat/T-0001")


def test_oversized_outbox_bundle_is_refused_and_not_left_behind(repo: Path) -> None:
    # Arrange: a 10-byte cap and a 20-byte "bundle" in the outbox
    layout = replace(local_layout(repo), max_bundle_bytes=10)
    transport = LocalRunnerTransport(layout, ResultBackend(WritingAgent()))
    client = RunnerClient(
        transport, Git(SubprocessRunner(), repo), "project", FixedClock(datetime(2026, 12, 1, tzinfo=UTC))
    )
    layout.outbox.mkdir(parents=True)
    (layout.outbox / "T-0001-developer.bundle").write_bytes(b"x" * 20)

    # Act / Assert
    with pytest.raises(RunnerError, match="over the limit of 10"):
        client.fetch("T-0001-developer.bundle", "refs/heads/feat/T-0001", "refs/heads/feat/T-0001")
    assert list(layout.exchange.iterdir()) == []


def test_rebase_conflict_leaves_the_clone_for_the_agent(repo: Path) -> None:
    # Arrange: both main and the branch change app.txt
    git("checkout", "-q", "feat/T-0001", cwd=repo)
    (repo / "app.txt").write_text("branch\n", encoding="utf-8")
    git("commit", "-qam", "branch change", cwd=repo)
    git("checkout", "-q", "main", cwd=repo)
    (repo / "app.txt").write_text("main\n", encoding="utf-8")
    git("commit", "-qam", "main change", cwd=repo)
    client = client_for(repo, WritingAgent())
    before = git("rev-parse", "feat/T-0001", cwd=repo)

    # Act
    reply = client.rebase("T-0001", "feat/T-0001", "refs/heads/main", IDENTITY)

    # Assert
    assert not reply.clean
    assert "CONFLICT" in reply.output
    assert (client.layout.clone("T-0001") / ".git" / "rebase-merge").exists()
    assert git("rev-parse", "feat/T-0001", cwd=repo) == before


def test_exec_children_get_a_scrubbed_env_even_in_local_mode(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITLAB_TOKEN", "glpat-orchestrator-secret")
    monkeypatch.setenv("DISCORD_WEBHOOK_ALERTS", "https://discord.com/api/webhooks/1/x")
    client = client_for(repo, WritingAgent())
    sha = git("rev-parse", "main", cwd=repo)

    reply = client.exec("probe", sha, [StepSpec(name="env", command="env")], 60, tmp_path / "exec.log")

    (step,) = reply.steps
    assert step.ok
    assert "glpat-orchestrator-secret" not in step.output
    assert "GITLAB_TOKEN" not in step.output
    assert "discord" not in step.output
    assert "HOME=" in step.output


def test_build_artifacts_reach_the_project_through_the_outbox(repo: Path, tmp_path: Path) -> None:
    client = client_for(repo, WritingAgent())
    sha = git("rev-parse", "main", cwd=repo)

    reply = client.exec(
        "build", sha, [StepSpec(name="build", command="mkdir dist && cp app.txt dist/")], 60,
        tmp_path / "build.log", artifacts=[ArtifactGlob(path="dist", name="web")], outbox_name="build-1.0.0",
    )  # fmt: skip
    assert reply.outbox == "build-build-1.0.0"
    client.import_dir(reply.outbox, tmp_path / "imported")

    assert (tmp_path / "imported" / "web" / "app.txt").read_text(encoding="utf-8") == "base\n"


def test_build_artifact_symlink_is_refused_by_the_runner(repo: Path, tmp_path: Path) -> None:
    client = client_for(repo, WritingAgent())
    sha = git("rev-parse", "main", cwd=repo)
    secret = tmp_path / "runner-secret"
    secret.write_text("credentials\n", encoding="utf-8")

    reply = client.exec(
        "build", sha, [StepSpec(name="build", command=f"mkdir dist && ln -s {secret} dist/leak")], 60,
        tmp_path / "build.log", artifacts=[ArtifactGlob(path="dist", name="web")], outbox_name="build-1.0.0",
    )  # fmt: skip

    assert reply.outbox is None
    assert "symlink" in reply.artifacts_error


def test_collect_artifacts_refuses_symlinks_and_escapes(tmp_path: Path) -> None:
    checkout = tmp_path / "checkout"
    (checkout / "dist").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret").write_text("x", encoding="utf-8")
    (checkout / "linked").symlink_to(outside)
    (checkout / "dist" / "file").symlink_to(outside / "secret")

    with pytest.raises(ArtifactError, match="symlink"):
        collect_artifacts(checkout, [ArtifactGlob(path="dist/file", name="a")], tmp_path / "out1")
    with pytest.raises(ArtifactError, match="outside the checkout"):
        collect_artifacts(checkout, [ArtifactGlob(path="linked/*", name="a")], tmp_path / "out2")


def test_import_refuses_a_symlinked_outbox_directory(repo: Path, tmp_path: Path) -> None:
    client = client_for(repo, WritingAgent())
    client.layout.outbox.mkdir(parents=True)
    target = tmp_path / "orchestrator-state"
    target.mkdir()
    (client.layout.outbox / "build-x").symlink_to(target)

    with pytest.raises(ArtifactError, match="not a plain directory"):
        client.import_dir("build-x", tmp_path / "imported")


def test_import_refuses_symlinks_inside_the_outbox_directory(repo: Path, tmp_path: Path) -> None:
    client = client_for(repo, WritingAgent())
    built = client.layout.outbox / "build-x"
    built.mkdir(parents=True)
    (built / "leak").symlink_to("/etc/hostname")

    with pytest.raises(ArtifactError, match="symlink"):
        client.import_dir("build-x", tmp_path / "imported")
