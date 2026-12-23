"""Tests for the daily summary delivery."""

from __future__ import annotations

from datetime import UTC, datetime

from agentkit.notify import discord_payload, slack_payload
from agentkit.profile import Severity
from agentkit.summary import Digest, digest_delivery

NOW = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)


def test_digest_goes_to_the_log_channel_as_fields_in_either_format() -> None:
    digest = Digest((("Merged (24 h)", "T-0001 Greeting"), ("Needs you", "T-0002 blocked: why?")))

    delivery = digest_delivery(digest, "demo", NOW)

    assert (delivery.target, delivery.severity, delivery.mention) == ("log", Severity.LOW, False)
    embed = discord_payload(delivery, "123")["embeds"][0]
    assert embed["title"] == "Daily summary · demo"
    assert "description" not in embed
    assert [f["name"] for f in embed["fields"]] == ["Merged (24 h)", "Needs you"]
    blocks = slack_payload(delivery, "U012AB3CD")["attachments"][0]["blocks"]
    assert blocks[0]["text"]["text"] == "*Merged (24 h)*\nT-0001 Greeting"
    assert blocks[-1]["type"] == "context"
