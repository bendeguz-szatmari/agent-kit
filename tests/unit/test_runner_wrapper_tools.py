"""The runner wrapper's own git and bash come from a fixed system PATH, never from R's PATH."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest

from agentkit import runnerwork
from agentkit.runnerproto import Layout, StepSpec
from agentkit.runnerwork import SYSTEM_PATH, Completed, Workspace, run_steps, system_binary


def evil_bin(tmp_path: Path, name: str, marker: Path) -> Path:
    directory = tmp_path / "evil-bin"
    directory.mkdir(exist_ok=True)
    script = directory / name
    script.write_text(f"#!/bin/sh\ntouch {marker}\n", encoding="utf-8")
    script.chmod(0o755)
    return directory


def test_system_binary_is_absolute_and_from_the_system_path() -> None:
    for name in ("git", "bash"):
        path = Path(system_binary(name))
        assert path.is_absolute()
        assert str(path.parent) in SYSTEM_PATH.split(":")


def test_wrapper_git_ignores_runner_path_global_config_and_hooks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Arrange
    calls: list[tuple[list[str], dict[str, str]]] = []

    def fake_run(argv: Sequence[str], cwd: Path, env: Mapping[str, str], timeout: float) -> Completed:
        calls.append((list(argv), dict(env)))
        return Completed(0, "", False)

    monkeypatch.setattr(runnerwork, "run_command", fake_run)
    ws = Workspace(
        Layout(tmp_path / "r", tmp_path / "x"),
        {"PATH": "/home/r/.local/bin:/usr/bin", "GIT_CONFIG_GLOBAL": "/home/r/.gitconfig"},
    )

    # Act
    ws.git(tmp_path, "status")

    # Assert
    ((argv, env),) = calls
    assert argv[0] == system_binary("git")
    assert argv[1:5] == ["-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false"]
    assert argv[-1] == "status"
    assert env["GIT_CONFIG_GLOBAL"] == "/dev/null"
    assert env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert env["PATH"] == SYSTEM_PATH


def test_steps_start_with_system_bash_but_keep_the_runner_path(tmp_path: Path) -> None:
    # Arrange: a `bash` planted first on R's PATH
    marker = tmp_path / "planted-bash-ran"
    planted = evil_bin(tmp_path, "bash", marker)
    env = {"PATH": f"{planted}:{SYSTEM_PATH}"}

    # Act
    (reply,) = run_steps([StepSpec(name="echo", command='echo "$PATH"')], tmp_path, env, 30)

    # Assert
    assert reply.ok
    assert not marker.exists()
    assert reply.output.strip() == env["PATH"]
