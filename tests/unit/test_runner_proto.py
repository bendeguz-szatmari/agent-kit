"""Runner request validation, runner.yaml-based transport selection and the exact sudo invocation."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any, ClassVar

import pytest

from agentkit.agents import AGENT_NAMES
from agentkit.runner import LocalRunnerTransport, SudoRunnerTransport, select_transport
from agentkit.runnerconfig import RunnerConfig, RunnerConfigError, load_runner_config, read_env_file
from agentkit.runnerproto import RESULT_PREFIX, Layout, RequestError, Role, parse_call
from agentkit.runnerwork import Workspace

SHA = "a" * 40


def agent_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "project": "demo",
        "workspace": "T-0001",
        "task": "T-0001",
        "role": "developer",
        "model": "opus",
        "prompt": "do it",
        "timeout_s": 60,
        "branch": "feat/T-0001",
        "bundle": "T-0001-developer-in.bundle",
        "identity": {"name": "agent-kit", "email": "agent@example.com"},
        "commit_message": "feat(T-0001): implementation",
    }
    return {**payload, **overrides}


def exec_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "project": "demo",
        "workspace": "gate",
        "commit": SHA,
        "ref": "refs/agentkit/exec/x",
        "bundle": "exec-gate.bundle",
        "steps": [{"name": "lint", "command": "true"}],
        "timeout_s": 60,
    }
    return {**payload, **overrides}


# --- request validation ---------------------------------------------------------------------------------


def test_valid_agent_request_parses() -> None:
    call = parse_call("agent", json.dumps(agent_payload()))
    assert call.workspace == "T-0001"


def test_role_literal_matches_the_agent_names() -> None:
    assert set(Role.__args__) == set(AGENT_NAMES)  # type: ignore[attr-defined]


def test_unknown_field_is_rejected() -> None:
    with pytest.raises(RequestError, match="Extra inputs"):
        parse_call("agent", json.dumps(agent_payload(env={"GITLAB_TOKEN": "x"})))


def test_unknown_subcommand_is_rejected() -> None:
    with pytest.raises(RequestError, match="unknown subcommand"):
        parse_call("shell", "{}")


@pytest.mark.parametrize("value", ["../etc", "..", ".", "a/b", "/abs", "", "x" * 101])
def test_path_traversal_in_workspace_and_task_is_rejected(value: str) -> None:
    with pytest.raises(RequestError):
        parse_call("agent", json.dumps(agent_payload(workspace=value)))
    with pytest.raises(RequestError):
        parse_call("agent", json.dumps(agent_payload(task=value)))


@pytest.mark.parametrize("branch", ["feat/../x", "a..b", "/feat", "feat/", "feat//x", "-x", "x.lock", "a@{1}"])
def test_bad_branch_names_are_rejected(branch: str) -> None:
    with pytest.raises(RequestError):
        parse_call("agent", json.dumps(agent_payload(branch=branch)))


@pytest.mark.parametrize("bundle", ["/etc/passwd", "../x.bundle", "sub/x.bundle", "x.tar", ".bundle", "x.bundle/"])
def test_bundle_must_be_a_plain_bundle_name(bundle: str) -> None:
    with pytest.raises(RequestError):
        parse_call("agent", json.dumps(agent_payload(bundle=bundle)))


@pytest.mark.parametrize("path", ["../x", "/etc/passwd", ".git/config", "a/../../b"])
def test_remove_paths_must_stay_in_the_clone(path: str) -> None:
    with pytest.raises(RequestError):
        parse_call("agent", json.dumps(agent_payload(remove_paths=[path])))


@pytest.mark.parametrize("name", ["PATH", "LD_PRELOAD", "HOME", "lower", "BASH_ENV"])
def test_exec_env_cannot_override_reserved_variables(name: str) -> None:
    with pytest.raises(RequestError):
        parse_call("exec", json.dumps(exec_payload(env={name: "x"})))


def test_exec_ref_and_commit_are_validated() -> None:
    with pytest.raises(RequestError):
        parse_call("exec", json.dumps(exec_payload(ref="HEAD")))
    with pytest.raises(RequestError):
        parse_call("exec", json.dumps(exec_payload(commit="HEAD")))


@pytest.mark.parametrize(
    "overrides", [{"keep": ["../etc"]}, {"keep": ["a/b"]}, {"project": ".."}, {"workspace": "T-0001"}, {"age": 1}]
)
def test_sweep_takes_only_a_project_and_workspace_names(overrides: dict[str, Any]) -> None:
    payload = {"project": "demo", "keep": ["T-0001", "release-1.0.0"]}
    parse_call("sweep", json.dumps(payload))
    with pytest.raises(RequestError):
        parse_call("sweep", json.dumps({**payload, **overrides}))


def test_bundle_outside_the_exchange_dir_or_symlinked_is_refused(tmp_path: Path) -> None:
    exchange = tmp_path / "exchange"
    exchange.mkdir()
    (tmp_path / "secret.bundle").write_text("x", encoding="utf-8")
    (exchange / "link.bundle").symlink_to(tmp_path / "secret.bundle")
    ws = Workspace(Layout(tmp_path / "runner", exchange), {})

    with pytest.raises(RequestError, match="not found"):
        ws.bundle_path("secret.bundle")
    with pytest.raises(RequestError, match="not a regular file"):
        ws.bundle_path("link.bundle")


# --- runner.yaml and transport selection -----------------------------------------------------------------


def write_config(path: Path, text: str = "runner_user: agentkit-runner\n", mode: int = 0o644) -> Path:
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)
    return path


def test_transport_is_local_without_runner_yaml(tmp_path: Path) -> None:
    transport = select_transport(tmp_path, config_path=tmp_path / "runner.yaml", trusted_uid=os.getuid())
    assert isinstance(transport, LocalRunnerTransport)
    assert not transport.isolated
    assert transport.layout("demo").exchange == tmp_path / ".agents" / "exchange"


def test_transport_is_sudo_with_runner_yaml(tmp_path: Path) -> None:
    config = write_config(tmp_path / "runner.yaml")
    transport = select_transport(tmp_path, config_path=config, trusted_uid=os.getuid())
    assert isinstance(transport, SudoRunnerTransport)
    assert transport.isolated
    layout = transport.layout("demo")
    assert layout.workspace_root == Path("/var/lib/agentkit-runner/demo")
    assert layout.exchange == Path("/var/lib/agentkit/exchange/demo")


def test_untrusted_runner_yaml_is_an_error(tmp_path: Path) -> None:
    group_writable = write_config(tmp_path / "runner.yaml", mode=0o664)
    with pytest.raises(RunnerConfigError, match="not group/world-writable"):
        load_runner_config(group_writable, os.getuid())
    with pytest.raises(RunnerConfigError, match="owned by uid"):
        load_runner_config(write_config(tmp_path / "other.yaml"), os.getuid() + 1)


def test_runner_yaml_rejects_unknown_keys_and_relative_paths(tmp_path: Path) -> None:
    with pytest.raises(RunnerConfigError):
        load_runner_config(write_config(tmp_path / "a.yaml", "runner_root: relative\n"), os.getuid())
    with pytest.raises(RunnerConfigError):
        load_runner_config(write_config(tmp_path / "b.yaml", "sudo_flags: -E\n"), os.getuid())


def test_env_file_must_be_private(tmp_path: Path) -> None:
    env_file = tmp_path / "env"
    env_file.write_text("# comment\nANTHROPIC_API_KEY='sk-test'\n", encoding="utf-8")
    env_file.chmod(0o600)
    assert read_env_file(env_file, os.getuid()) == {"ANTHROPIC_API_KEY": "sk-test"}
    env_file.chmod(0o640)
    with pytest.raises(RunnerConfigError, match="0600"):
        read_env_file(env_file, os.getuid())


# --- sudo transport ----------------------------------------------------------------------------------------


class FakePopen:
    calls: ClassVar[list[dict[str, Any]]] = []

    def __init__(self, argv: list[str], **kwargs: Any) -> None:
        FakePopen.calls.append({"argv": argv, **kwargs})
        self.stdin = open(os.devnull, "w")  # noqa: SIM115
        self.stdout = iter(["line one\n", RESULT_PREFIX + '{"removed": true}\n'])
        self.returncode = 0

    def wait(self, timeout: float | None = None) -> int:
        return 0


def test_sudo_transport_runs_exactly_the_runner_exec_without_env_passthrough(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITLAB_TOKEN", "glpat-secret")
    monkeypatch.setattr(subprocess, "Popen", FakePopen)
    FakePopen.calls.clear()
    transport = SudoRunnerTransport(RunnerConfig())
    lines: list[str] = []

    invocation = transport.invoke("cleanup", "{}", lines.append, 30)

    (call,) = FakePopen.calls
    assert call["argv"] == [
        "sudo", "-n", "-u", "agentkit-runner", "/usr/local/bin/agentkit-runner-exec", "cleanup"
    ]  # fmt: skip
    assert call["env"] == {"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8"}
    assert "glpat-secret" not in json.dumps(call["env"])
    assert call["cwd"] == "/"
    assert lines == ["line one"]
    assert invocation.result == '{"removed": true}'
    assert invocation.returncode == 0


def test_max_bundle_bytes_defaults_to_two_gib_and_reaches_the_layout() -> None:
    assert RunnerConfig().layout("demo").max_bundle_bytes == 2 * 1024**3

    config = RunnerConfig.model_validate({"max_bundle_bytes": 1000})

    assert config.layout("demo").max_bundle_bytes == 1000


def test_max_bundle_bytes_must_be_positive() -> None:
    with pytest.raises(ValueError, match="greater than 0"):
        RunnerConfig.model_validate({"max_bundle_bytes": 0})


def test_sudo_transport_uses_the_layout_bin_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    layout = tmp_path / "layout.yaml"
    layout.write_text("bin_dir: /opt/kit/bin\nrunner_root: /srv/runner\nstate_dir: /srv/state\n", encoding="utf-8")
    monkeypatch.setenv("AGENTKIT_LAYOUT_FILE", str(layout))
    monkeypatch.delenv("SUDO_USER", raising=False)

    transport = SudoRunnerTransport(RunnerConfig())

    assert transport.argv("cleanup") == [
        "sudo",
        "-n",
        "-u",
        "agentkit-runner",
        "/opt/kit/bin/agentkit-runner-exec",
        "cleanup",
    ]
    assert transport.env()["PATH"] == "/opt/kit/bin:/usr/bin:/bin"
    assert transport.layout("demo").workspace_root == Path("/srv/runner/demo")
    assert transport.layout("demo").exchange == Path("/srv/state/exchange/demo")
