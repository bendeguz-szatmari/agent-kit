"""Tests for the pure helpers behind agentkit-deploy hardening: output summary, version order, argv."""

from __future__ import annotations

import pytest

from agentkit import ansibleout
from agentkit.db import DeploymentRow, interrupted_deployments
from agentkit.versioncmp import VersionError, compare_versions, is_older

ANSIBLE_OUTPUT = """
PLAY [Deploy] ******************************************************************

TASK [Render the environment file] *********************************************
--- before: /etc/app.env
+++ after: /etc/app.env
@@ -1 +1 @@
-DB_PASSWORD=old
+DB_PASSWORD=hunter2
changed: [web1]
changed: [web2 -> localhost]

TASK [app : Restart "app" {{ password }}] ***************************************
fatal: [web1]: FAILED! => {"changed": false, "msg": "token=abc123 leaked"}
failed: [web2] (item=x) => {"msg": "password: hunter2"}
failed: [web2] (item=y) => {"msg": "password: hunter2"}
ok: [web3] => {"msg": "hunter2"}

PLAY RECAP *********************************************************************
web1                       : ok=1    changed=1    unreachable=0    failed=1    skipped=0
web2                       : ok=1    changed=1    unreachable=0    failed=1    skipped=0
"""


def test_summary_lists_task_states_recap_and_exit_code_only() -> None:
    # Act
    summary = ansibleout.summarize(ANSIBLE_OUTPUT, 2)

    # Assert
    assert summary.splitlines() == [
        "TASK Render the environment file on web1: changed",
        "TASK Render the environment file on web2: changed",
        "TASK app : Restart ?app? ?? password ?? on web1: failed",
        "TASK app : Restart ?app? ?? password ?? on web2: failed",
        "PLAY RECAP",
        "web1 : ok=1 changed=1 unreachable=0 failed=1 skipped=0",
        "web2 : ok=1 changed=1 unreachable=0 failed=1 skipped=0",
        "ansible-playbook exit 2",
    ]
    assert "hunter2" not in summary
    assert "abc123" not in summary


def test_summary_of_empty_output_is_just_the_exit_code() -> None:
    assert ansibleout.summarize("", 0) == "ansible-playbook exit 0"


def test_unreachable_hosts_are_reported() -> None:
    output = "TASK [Ping] ***\nunreachable: [db1]: UNREACHABLE! => {}\n"

    assert ansibleout.task_lines(output) == ["TASK Ping on db1: unreachable"]


@pytest.mark.parametrize(
    ("left", "right", "expected"),
    [
        ("1.2.3", "1.2.3", 0),
        ("v1.2.3", "1.2.3", 0),
        ("1.2.3", "1.2.10", -1),
        ("1.10.0", "1.9.9", 1),
        ("2.0.0", "10.0.0", -1),
        ("1.0.0-rc.1", "1.0.0", -1),
        ("1.0.0-alpha", "1.0.0-alpha.1", -1),
        ("1.0.0-alpha.1", "1.0.0-alpha.beta", -1),
        ("1.0.0-rc.2", "1.0.0-rc.10", -1),
        ("1.0.0+build.5", "1.0.0+build.1", 0),
    ],
)
def test_compare_versions_follows_semver_precedence(left: str, right: str, expected: int) -> None:
    assert compare_versions(left, right) == expected
    assert compare_versions(right, left) == -expected


def test_is_older() -> None:
    assert is_older("1.0.0", "1.1.0") is True
    assert is_older("1.1.0", "1.1.0") is False


def test_unparseable_version_raises() -> None:
    with pytest.raises(VersionError):
        compare_versions("latest", "1.0.0")


def _dep(version: str, result: str, environment: str = "production", action: str = "run") -> DeploymentRow:
    return DeploymentRow(version=version, environment=environment, result=result, at="t", action=action)


def test_started_without_final_record_is_interrupted() -> None:
    # Arrange
    rows = [
        _dep("1.0.0", "started"),
        _dep("1.0.0", "success"),
        _dep("1.1.0", "started"),  # killed: next record for the same key is another start
        _dep("1.1.0", "started"),
        _dep("1.1.0", "failed"),
        _dep("1.2.0", "started", environment="staging"),  # no result at all
    ]

    # Act
    interrupted = interrupted_deployments(rows)

    # Assert
    assert interrupted == [rows[2], rows[5]]


def test_no_interrupted_deployments_without_started_records() -> None:
    assert interrupted_deployments([_dep("1.0.0", "success"), _dep("1.0.0", "failed", action="rollback")]) == []
