"""A nearly full disk sends one alert, and the run goes on."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from harness import Project, discord

from agentkit import diskcheck
from agentkit.diskcheck import GIB, DiskUsage

pytestmark = pytest.mark.e2e


@pytest.mark.parametrize(("used_percent", "alerts"), [(89.9, 0), (90.0, 1)])
def test_disk_low_alert_from_the_threshold_once(
    make_project: Callable[..., Project], monkeypatch: pytest.MonkeyPatch, used_percent: float, alerts: int
) -> None:
    # Arrange
    project = make_project({})
    usage = DiskUsage(project.root, used_percent, 3 * GIB)
    monkeypatch.setattr(diskcheck, "disk_usages", lambda paths: [usage])

    # Act
    assert project.run() == 0
    assert project.run() == 0

    # Assert
    sent = project.sent("Disk nearly full")
    assert len(sent) == alerts
    for delivery in sent:
        assert delivery.target == "alerts"
        assert "90% used, 3.0 GiB free" in discord(delivery)["embeds"][0]["description"]
