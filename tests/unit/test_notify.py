"""Tests for agentkit.notify."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from agentkit.clock import FixedClock
from agentkit.db import open_db
from agentkit.notify import (
    DESCRIPTION_MAX,
    EMBED_TOTAL_MAX,
    FIELD_VALUE_MAX,
    SLACK_SECTION_MAX,
    TITLE_MAX,
    Delivery,
    Message,
    Notifier,
    NullChannel,
    RecordingChannel,
    WebhookChannel,
    channel_from_profile,
    discord_payload,
    render_for,
    route,
    slack_payload,
    slack_text,
)
from agentkit.profile import DiscordSection, NotificationsSection, Severity, SlackSection

USER_ID = "123456789012345678"
SLACK_USER_ID = "U012AB3CD"
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def message(event: str = "build_failed", subject: str = "1.2.3", **kwargs: object) -> Message:
    defaults: dict[str, object] = {"title": "Build failed", "description": "boom", "step": "build"}
    return Message(event=event, subject=subject, **{**defaults, **kwargs})  # type: ignore[arg-type]


def delivery(severity: Severity, msg: Message | None = None) -> Delivery:
    return route(msg or message(), severity, "demo", NOW)


def payload(severity: Severity, msg: Message | None = None) -> dict[str, Any]:
    return discord_payload(delivery(severity, msg), USER_ID)


def slack(severity: Severity, msg: Message | None = None) -> dict[str, Any]:
    return slack_payload(delivery(severity, msg), SLACK_USER_ID)


def embed_chars(embed: dict[str, object]) -> int:
    fields = embed.get("fields", [])
    assert isinstance(fields, list)
    footer = embed["footer"]
    assert isinstance(footer, dict)
    return (
        len(str(embed["title"]))
        + len(str(embed.get("description", "")))
        + len(footer["text"])
        + sum(len(f["name"]) + len(f["value"]) for f in fields)
    )


# --- routing -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("severity", "target", "mention"),
    [
        (Severity.CRITICAL, "alerts", True),
        (Severity.HIGH, "alerts", True),
        (Severity.NORMAL, "alerts", False),
        (Severity.LOW, "log", False),
    ],
)
def test_route_sends_low_to_log_and_mentions_only_critical_and_high(
    severity: Severity, target: str, mention: bool
) -> None:
    routed = delivery(severity)

    assert (routed.target, routed.mention) == (target, mention)


# --- Discord -----------------------------------------------------------------------------------------------


def test_discord_payload_is_json_round_trippable() -> None:
    body = payload(Severity.HIGH, message(url="https://x.test/mr/1", fields=(("Reason", "r"),)))

    decoded = json.loads(json.dumps(body))

    assert decoded == body
    embed = decoded["embeds"][0]
    assert embed["url"] == "https://x.test/mr/1"
    assert embed["fields"] == [{"name": "Reason", "value": "r", "inline": False}]
    assert embed["timestamp"] == "2026-12-01T12:00:00+00:00"
    assert embed["footer"] == {"text": "demo · build"}


@pytest.mark.parametrize("severity", [Severity.CRITICAL, Severity.HIGH])
def test_discord_critical_and_high_mention_the_user(severity: Severity) -> None:
    body = payload(severity)

    assert body["content"] == f"<@{USER_ID}>"
    assert body["allowed_mentions"] == {"parse": [], "users": [USER_ID]}


@pytest.mark.parametrize("severity", [Severity.NORMAL, Severity.LOW])
def test_discord_normal_and_low_do_not_mention(severity: Severity) -> None:
    body = payload(severity)

    assert "content" not in body
    assert body["allowed_mentions"] == {"parse": []}


def test_discord_long_texts_are_truncated_to_discord_limits() -> None:
    fields = tuple((f"field{i}", "v" * 5000) for i in range(10))
    msg = message(title="t" * 1000, description="d" * 10000, fields=fields)

    embed = payload(Severity.HIGH, msg)["embeds"][0]

    assert len(embed["title"]) <= TITLE_MAX
    assert len(embed["description"]) <= DESCRIPTION_MAX
    assert all(len(f["value"]) <= FIELD_VALUE_MAX for f in embed["fields"])
    assert embed_chars(embed) <= EMBED_TOTAL_MAX


def test_discord_omits_an_empty_description_when_there_are_fields() -> None:
    embed = payload(Severity.LOW, message(description="", fields=(("Merged", "T-0001"),)))["embeds"][0]

    assert "description" not in embed


# --- Slack -------------------------------------------------------------------------------------------------


def test_slack_payload_has_title_text_and_a_colored_attachment() -> None:
    msg = message(url="https://x.test/mr/1", fields=(("Reason", "r"),))

    body = json.loads(json.dumps(slack(Severity.NORMAL, msg)))

    assert body["text"] == "*<https://x.test/mr/1|Build failed>*"
    assert body["unfurl_links"] is False
    (attachment,) = body["attachments"]
    assert attachment["color"] == "#FDD835"
    section, field_block, context = attachment["blocks"]
    assert section == {"type": "section", "text": {"type": "mrkdwn", "text": "boom"}}
    assert field_block["text"]["text"] == "*Reason*\nr"
    footer = context["elements"][0]["text"]
    assert footer.startswith("demo · build · <!date^1796126400^")
    assert footer.endswith("|2026-12-01T12:00:00+00:00>")


@pytest.mark.parametrize("severity", [Severity.CRITICAL, Severity.HIGH])
def test_slack_critical_and_high_mention_the_user(severity: Severity) -> None:
    assert slack(severity)["text"] == f"<@{SLACK_USER_ID}> *Build failed*"


@pytest.mark.parametrize("severity", [Severity.NORMAL, Severity.LOW])
def test_slack_normal_and_low_do_not_mention(severity: Severity) -> None:
    assert "<@" not in slack(severity)["text"]


def test_slack_escapes_control_characters_so_text_cannot_ping_or_link() -> None:
    msg = message(title="a <!channel> & b", description="<@U999> <https://evil.test|x>", fields=(("<n>", "&"),))

    body = slack(Severity.NORMAL, msg)

    assert body["text"] == "*a &lt;!channel&gt; &amp; b*"
    blocks = body["attachments"][0]["blocks"]
    assert blocks[0]["text"]["text"] == "&lt;@U999&gt; &lt;https://evil.test|x&gt;"
    assert blocks[1]["text"]["text"] == "*&lt;n&gt;*\n&amp;"


def test_slack_does_not_link_a_url_that_would_break_the_link_syntax() -> None:
    assert slack(Severity.NORMAL, message(url="https://x.test/a|b"))["text"] == "*Build failed*"


def test_slack_long_texts_fit_block_limits() -> None:
    fields = tuple((f"field{i}", "<" * 5000) for i in range(30))
    msg = message(title="t" * 1000, description="&" * 10000, fields=fields)

    blocks = slack(Severity.HIGH, msg)["attachments"][0]["blocks"]

    assert len(blocks) == 1 + 25 + 1
    assert all(len(b["text"]["text"]) <= SLACK_SECTION_MAX for b in blocks if b["type"] == "section")
    assert blocks[0]["text"]["text"].endswith("&amp;…")


@pytest.mark.parametrize("text", ["plain " * 10, "&<>" * 10, "x" * 3 + "&" * 20])
def test_slack_text_never_exceeds_the_limit_nor_splits_an_entity(text: str) -> None:
    out = slack_text(text, 20)

    assert len(out) <= 20
    assert not out.rstrip("…").endswith(("&", "&a", "&am", "&amp", "&l", "&lt", "&g", "&gt"))


# --- channels ----------------------------------------------------------------------------------------------


@dataclass
class FakePost:
    responses: list[httpx.Response]
    calls: list[tuple[str, dict[str, Any]]]

    def __call__(self, url: str, *, json: dict[str, Any], timeout: float) -> httpx.Response:
        self.calls.append((url, json))
        return self.responses.pop(0)


@pytest.fixture
def fake_post(monkeypatch: pytest.MonkeyPatch) -> FakePost:
    fake = FakePost([], [])
    monkeypatch.setattr("agentkit.notify.httpx.post", fake)
    monkeypatch.setattr("agentkit.notify.time.sleep", lambda _: None)
    return fake


def slack_channel() -> WebhookChannel:
    return WebhookChannel(
        "slack", slack_payload, "https://hooks.test/alerts", "https://hooks.test/log", SLACK_USER_ID
    )


def test_webhook_channel_posts_to_the_target_url_with_the_rendered_payload(fake_post: FakePost) -> None:
    fake_post.responses = [httpx.Response(200, text="ok"), httpx.Response(200, text="ok")]

    sent = (slack_channel().send(delivery(Severity.HIGH)), slack_channel().send(delivery(Severity.LOW)))

    assert sent == (True, True)
    assert [url for url, _ in fake_post.calls] == ["https://hooks.test/alerts", "https://hooks.test/log"]
    assert fake_post.calls[0][1]["text"].startswith(f"<@{SLACK_USER_ID}>")


def test_webhook_channel_retries_once_after_429(fake_post: FakePost) -> None:
    fake_post.responses = [httpx.Response(429, headers={"Retry-After": "1"}), httpx.Response(200, text="ok")]

    assert slack_channel().send(delivery(Severity.HIGH)) is True
    assert len(fake_post.calls) == 2


def test_webhook_channel_reports_an_error_response(fake_post: FakePost) -> None:
    fake_post.responses = [httpx.Response(404, text="no_service")]

    assert slack_channel().send(delivery(Severity.HIGH)) is False


def test_webhook_channel_drops_a_message_for_an_unconfigured_target(fake_post: FakePost) -> None:
    channel = WebhookChannel("slack", slack_payload, "https://hooks.test/alerts", "")

    assert channel.send(delivery(Severity.LOW)) is False
    assert fake_post.calls == []


def test_channel_from_profile_picks_slack_webhooks_and_member_id(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SLACK_WEBHOOK_ALERTS", "https://hooks.test/a")
    monkeypatch.setenv("SLACK_WEBHOOK_LOG", "https://hooks.test/l")
    section = NotificationsSection(channel="slack", slack=SlackSection(mention_user_id=SLACK_USER_ID))

    channel = channel_from_profile(section)

    assert isinstance(channel, WebhookChannel)
    assert (channel.name, channel.render) == ("slack", slack_payload)
    assert (channel.alerts_url, channel.log_url) == ("https://hooks.test/a", "https://hooks.test/l")
    assert channel.mention_user_id == SLACK_USER_ID


def test_channel_from_profile_picks_discord_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DISCORD_WEBHOOK_ALERTS", "https://discord.test/a")
    section = NotificationsSection(discord=DiscordSection(mention_user_id=USER_ID))

    channel = channel_from_profile(section)

    assert isinstance(channel, WebhookChannel)
    assert (channel.name, channel.alerts_url, channel.mention_user_id) == (
        "discord",
        "https://discord.test/a",
        USER_ID,
    )


def test_channel_none_is_a_null_channel_and_renders_nothing() -> None:
    section = NotificationsSection(channel="none")

    assert isinstance(channel_from_profile(section), NullChannel)
    assert render_for(section, delivery(Severity.HIGH)) == {}


def test_render_for_uses_the_configured_channel_format() -> None:
    section = NotificationsSection(channel="slack", slack=SlackSection(mention_user_id=SLACK_USER_ID))

    assert render_for(section, delivery(Severity.HIGH)) == slack(Severity.HIGH)


@pytest.mark.parametrize("member_id", ["", "123", "u012ab3cd", "C012AB3CD"])
def test_slack_channel_requires_a_slack_member_id(member_id: str) -> None:
    with pytest.raises(ValueError, match="Slack member ID"):
        NotificationsSection(channel="slack", slack=SlackSection(mention_user_id=member_id))


# --- notifier ----------------------------------------------------------------------------------------------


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
    assert sut.send_raw(delivery(Severity.LOW)) is False
