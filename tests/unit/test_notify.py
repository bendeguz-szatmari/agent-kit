"""Tests for agentkit.notify."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from agentkit.clock import FixedClock
from agentkit.db import open_db
from agentkit.notify import (
    DESCRIPTION_MAX,
    EMBED_TOTAL_MAX,
    FIELD_VALUE_MAX,
    TITLE_MAX,
    Delivery,
    Message,
    Notifier,
    RecordingChannel,
    build_payload,
)
from agentkit.profile import DiscordSection, NotificationsSection, Severity

USER_ID = "123456789012345678"
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def message(event: str = "build_failed", subject: str = "1.2.3", **kwargs: object) -> Message:
    defaults: dict[str, object] = {"title": "Build failed", "description": "boom", "step": "build"}
    return Message(event=event, subject=subject, **{**defaults, **kwargs})  # type: ignore[arg-type]


def payload(severity: Severity, msg: Message | None = None) -> Delivery:
    return build_payload(msg or message(), severity, "demo", USER_ID, NOW)


def embed_chars(embed: dict[str, object]) -> int:
    fields = embed.get("fields", [])
    assert isinstance(fields, list)
    footer = embed["footer"]
    assert isinstance(footer, dict)
    return (
        len(str(embed["title"]))
        + len(str(embed["description"]))
        + len(footer["text"])
        + sum(len(f["name"]) + len(f["value"]) for f in fields)
    )


def test_build_payload_is_json_round_trippable() -> None:
    delivery = payload(Severity.HIGH, message(url="https://x.test/mr/1", fields=(("Reason", "r"),)))

    decoded = json.loads(json.dumps(delivery.payload))

    assert decoded == delivery.payload
    embed = decoded["embeds"][0]
    assert embed["url"] == "https://x.test/mr/1"
    assert embed["fields"] == [{"name": "Reason", "value": "r", "inline": False}]
    assert embed["timestamp"] == "2026-12-01T12:00:00+00:00"


@pytest.mark.parametrize("severity", [Severity.CRITICAL, Severity.HIGH])
def test_critical_and_high_go_to_alerts_with_mention(severity: Severity) -> None:
    delivery = payload(severity)

    assert delivery.target == "alerts"
    assert delivery.payload["content"] == f"<@{USER_ID}>"
    assert delivery.payload["allowed_mentions"]["users"] == [USER_ID]
    assert delivery.payload["allowed_mentions"]["parse"] == []


def test_normal_goes_to_alerts_without_mention() -> None:
    delivery = payload(Severity.NORMAL)

    assert delivery.target == "alerts"
    assert "content" not in delivery.payload
    assert delivery.payload["allowed_mentions"] == {"parse": []}


def test_low_goes_to_log_without_mention() -> None:
    delivery = payload(Severity.LOW)

    assert delivery.target == "log"
    assert "content" not in delivery.payload


def test_long_texts_are_truncated_to_discord_limits() -> None:
    fields = tuple((f"field{i}", "v" * 5000) for i in range(10))
    msg = message(title="t" * 1000, description="d" * 10000, fields=fields)

    embed = payload(Severity.HIGH, msg).payload["embeds"][0]

    assert len(embed["title"]) <= TITLE_MAX
    assert len(embed["description"]) <= DESCRIPTION_MAX
    assert all(len(f["value"]) <= FIELD_VALUE_MAX for f in embed["fields"])
    assert embed_chars(embed) <= EMBED_TOTAL_MAX


@dataclass
class ExplodingChannel:
    def send(self, delivery: Delivery) -> bool:
        raise RuntimeError("network down")


@pytest.fixture
def conn() -> Iterator[sqlite3.Connection]:
    connection = open_db(Path(":memory:"))
    yield connection
    connection.close()


def notifier(conn: sqlite3.Connection, channel: object, clock: FixedClock) -> Notifier:
    section = NotificationsSection(discord=DiscordSection(mention_user_id=USER_ID))
    return Notifier(section=section, project="demo", channel=channel, conn=conn, clock=clock)  # type: ignore[arg-type]


def test_notifier_deduplicates_within_six_hours(conn: sqlite3.Connection) -> None:
    clock = FixedClock(NOW)
    channel = RecordingChannel()
    sut = notifier(conn, channel, clock)

    first = sut.notify(message())
    clock.advance(timedelta(hours=5, minutes=59))
    second = sut.notify(message())

    assert (first, second) == (True, False)
    assert len(channel.sent) == 1


def test_notifier_resends_after_six_hours(conn: sqlite3.Connection) -> None:
    clock = FixedClock(NOW)
    channel = RecordingChannel()
    sut = notifier(conn, channel, clock)

    sut.notify(message())
    clock.advance(timedelta(hours=6, minutes=1))
    resent = sut.notify(message())

    assert resent is True
    assert len(channel.sent) == 2


def test_notifier_does_not_dedup_different_subjects(conn: sqlite3.Connection) -> None:
    channel = RecordingChannel()
    sut = notifier(conn, channel, FixedClock(NOW))

    sut.notify(message(subject="1.2.3"))
    sut.notify(message(subject="1.2.4"))

    assert len(channel.sent) == 2


def test_notifier_ignores_unknown_event(conn: sqlite3.Connection) -> None:
    channel = RecordingChannel()

    sent = notifier(conn, channel, FixedClock(NOW)).notify(message(event="no_such_event"))

    assert sent is False
    assert channel.sent == []


def test_notifier_never_propagates_channel_exceptions(conn: sqlite3.Connection) -> None:
    sut = notifier(conn, ExplodingChannel(), FixedClock(NOW))

    assert sut.notify(message()) is False
    assert sut.send_raw(Delivery("alerts", {})) is False
