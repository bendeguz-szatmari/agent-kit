"""ansible-playbook argv built by agentkit-deploy (no ansible needed)."""

from __future__ import annotations

from pathlib import Path

from agentkit.deploy import ansible_argv
from agentkit.profile import parse_profile

from .conftest import make_profile


def test_check_mode_adds_diff_only_when_requested() -> None:
    # Arrange
    profile = parse_profile(make_profile())
    root = Path("/srv/playbooks")

    # Act
    check = ansible_argv(profile, root, "deploy.yml", "staging", {}, check=True)
    provision = ansible_argv(profile, root, "provision.yml", "staging", {}, check=True, diff=True)
    run = ansible_argv(profile, root, "deploy.yml", "staging", {}, check=False, diff=True)

    # Assert
    assert "--check" in check
    assert "--diff" not in check
    assert provision[-2:] == ["--check", "--diff"]
    assert "--check" not in run
    assert "--diff" not in run
