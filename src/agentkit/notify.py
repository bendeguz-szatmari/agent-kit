"""Notifications: pluggable channels (Discord or Slack webhooks), routing by severity, 6-hour dedup."""

from __future__ import annotations

import logging
import os
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Protocol

import httpx

from agentkit import db
from agentkit.clock import Clock, iso
from agentkit.profile import NotificationsSection, Severity

log = logging.getLogger(__name__)

DEDUP_WINDOW = timedelta(hours=6)
TITLE_MAX = 256
DESCRIPTION_MAX = 4096
FIELD_NAME_MAX = 256
FIELD_VALUE_MAX = 1024
FIELDS_MAX = 25
FOOTER_MAX = 2048
EMBED_TOTAL_MAX = 6000
SLACK_SECTION_MAX = 3000  # text of one Block Kit section block
SLACK_CONTEXT_MAX = 2000  # one text element of a context block
HTTP_TIMEOUT_SECONDS = 15
MAX_RETRY_AFTER_SECONDS = 30

COLORS = {
    Severity.CRITICAL: 0xE53935,  # red
    Severity.HIGH: 0xFB8C00,  # orange
    Severity.NORMAL: 0xFDD835,  # yellow
    Severity.LOW: 0x9E9E9E,  # grey
}


@dataclass(frozen=True)
class Message:
    event: str
    subject: str  # dedup key, e.g. task ID or release version
    title: str
    description: str
    url: str = ""
    step: str = ""
    fields: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Delivery:
    """A message routed to a target, before a channel renders it in its own format."""

    target: str  # "alerts" | "log"
    message: Message
    severity: Severity
    project: str
    timestamp: datetime

    @property
    def mention(self) -> bool:
        return self.severity in (Severity.CRITICAL, Severity.HIGH)


def route(message: Message, severity: Severity, project: str, timestamp: datetime) -> Delivery:
    """Low severity goes to the log channel, everything else to the alerts channel."""
    target = "log" if severity is Severity.LOW else "alerts"
    return Delivery(target=target, message=message, severity=severity, project=project, timestamp=timestamp)


def truncate(text: str, limit: int) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _footer(delivery: Delivery) -> str:
    step = delivery.message.step
    return f"{delivery.project} · {step}" if step else delivery.project


# --- Discord -----------------------------------------------------------------------------------------------


def discord_payload(delivery: Delivery, mention_user_id: str) -> dict[str, Any]:
    """Discord webhook payload (one embed) honoring embed limits; mentions only on critical/high."""
    message = delivery.message
    footer = truncate(_footer(delivery), FOOTER_MAX)
    title = truncate(message.title, TITLE_MAX)
    budget = EMBED_TOTAL_MAX - len(title) - len(footer)
    embed_fields: list[dict[str, Any]] = []
    for name, value in message.fields[:FIELDS_MAX]:
        item = {"name": truncate(name, FIELD_NAME_MAX), "value": truncate(value or "-", FIELD_VALUE_MAX)}
        cost = len(item["name"]) + len(item["value"])
        if cost > budget - 1:
            break
        embed_fields.append({**item, "inline": False})
        budget -= cost
    embed: dict[str, Any] = {
        "title": title,
        "color": COLORS[delivery.severity],
        "footer": {"text": footer},
        "timestamp": iso(delivery.timestamp),
    }
    if message.description or not embed_fields:
        embed["description"] = truncate(message.description or "-", min(DESCRIPTION_MAX, max(budget, 1)))
    if message.url:
        embed["url"] = message.url
    if embed_fields:
        embed["fields"] = embed_fields
    payload: dict[str, Any] = {"username": f"agent-kit ({delivery.project})"[:80], "embeds": [embed]}
    if delivery.mention and mention_user_id:
        payload["content"] = f"<@{mention_user_id}>"
        payload["allowed_mentions"] = {"parse": [], "users": [mention_user_id]}
    else:
        payload["allowed_mentions"] = {"parse": []}
    return payload


# --- Slack -------------------------------------------------------------------------------------------------


def slack_escape(text: str) -> str:
    """Escape the three characters Slack mrkdwn treats as control characters."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def slack_text(text: str, limit: int) -> str:
    """Escaped text of at most `limit` characters, cut before escaping so no entity is split."""
    out = slack_escape(text.strip())
    if len(out) <= limit:
        return out
    low, high = 1, limit  # the longest raw cut whose escaped form still fits
    while low < high:
        mid = (low + high + 1) // 2
        if len(slack_escape(truncate(text, mid))) <= limit:
            low = mid
        else:
            high = mid - 1
    return slack_escape(truncate(text, low))


def _slack_link(url: str, label: str) -> str:
    return f"<{url}|{label}>" if url and not any(c in url for c in "|<> ") else label


def slack_payload(delivery: Delivery, mention_user_id: str) -> dict[str, Any]:
    """Slack incoming-webhook payload: the title as message text (with the @mention on critical/high), the
    rest in one attachment colored by severity."""
    message = delivery.message
    title = f"*{_slack_link(message.url, slack_text(message.title, TITLE_MAX))}*"
    text = f"<@{mention_user_id}> {title}" if delivery.mention and mention_user_id else title
    blocks: list[dict[str, Any]] = []
    if message.description:
        blocks.append(_section(slack_text(message.description, SLACK_SECTION_MAX)))
    for name, value in message.fields[:FIELDS_MAX]:
        name_text = f"*{slack_text(name, FIELD_NAME_MAX)}*\n"
        blocks.append(_section(name_text + slack_text(value or "-", SLACK_SECTION_MAX - len(name_text))))
    epoch = int(delivery.timestamp.timestamp())
    when = f"<!date^{epoch}^{{date_short_pretty}} {{time}}|{iso(delivery.timestamp)}>"
    footer = slack_text(_footer(delivery), SLACK_CONTEXT_MAX - len(when) - 3)
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": f"{footer} · {when}"}]})
    return {
        "text": text,
        "attachments": [{"color": f"#{COLORS[delivery.severity]:06X}", "blocks": blocks}],
        "unfurl_links": False,
        "unfurl_media": False,
    }


def _section(text: str) -> dict[str, Any]:
    return {"type": "section", "text": {"type": "mrkdwn", "text": text}}


# --- channels ----------------------------------------------------------------------------------------------


class Channel(Protocol):
    def send(self, delivery: Delivery) -> bool: ...


class NullChannel:
    def send(self, delivery: Delivery) -> bool:
        return True


@dataclass
class RecordingChannel:
    """Test double that records deliveries."""

    sent: list[Delivery] = field(default_factory=list)

    def send(self, delivery: Delivery) -> bool:
        self.sent.append(delivery)
        return True


Renderer = Callable[[Delivery, str], dict[str, Any]]


@dataclass(frozen=True)
class WebhookChannel:
    """Posts rendered deliveries to one webhook URL per target; one retry after HTTP 429."""

    name: str  # "discord" | "slack", for log lines
    render: Renderer
    alerts_url: str
    log_url: str
    mention_user_id: str = ""
    timeout: float = HTTP_TIMEOUT_SECONDS

    def send(self, delivery: Delivery) -> bool:
        url = self.alerts_url if delivery.target == "alerts" else self.log_url
        if not url:
            log.warning("%s webhook for %s is not configured; message dropped", self.name, delivery.target)
            return False
        payload = self.render(delivery, self.mention_user_id)
        for attempt in (1, 2):
            try:
                response = httpx.post(url, json=payload, timeout=self.timeout)
            except httpx.HTTPError as exc:
                log.warning("%s post failed: %s", self.name, type(exc).__name__)
                return False
            if response.status_code == 429 and attempt == 1:
                time.sleep(min(_retry_after(response), MAX_RETRY_AFTER_SECONDS))
                continue
            if response.is_success:
                return True
            log.warning("%s post returned HTTP %s %s", self.name, response.status_code, response.text[:100])
            return False
        return False


def _retry_after(response: httpx.Response) -> float:
    try:
        return float(response.json().get("retry_after", 1.0))
    except (ValueError, AttributeError):
        try:
            return float(response.headers.get("Retry-After", "1"))
        except ValueError:
            return 1.0


RENDERERS: dict[str, Renderer] = {"discord": discord_payload, "slack": slack_payload}


def channel_from_profile(section: NotificationsSection) -> Channel:
    if section.channel == "none":
        return NullChannel()
    webhooks = section.webhooks
    return WebhookChannel(
        name=section.channel,
        render=RENDERERS[section.channel],
        alerts_url=os.environ.get(webhooks.alerts_webhook_env, ""),
        log_url=os.environ.get(webhooks.log_webhook_env, ""),
        mention_user_id=webhooks.mention_user_id,
    )


def render_for(section: NotificationsSection, delivery: Delivery) -> dict[str, Any]:
    """The payload the configured channel would post, for --dry-run output."""
    if section.channel == "none":
        return {}
    return RENDERERS[section.channel](delivery, section.webhooks.mention_user_id)


@dataclass
class Notifier:
    """Routes events by severity, deduplicates via the notifications table, never raises."""

    section: NotificationsSection
    project: str
    channel: Channel
    conn: sqlite3.Connection
    clock: Clock

    def notify(self, message: Message, *, dedup: bool = True) -> bool:
        severity = self.section.events.get(message.event)
        if severity is None:
            return False
        now = self.clock.now()
        try:
            if dedup and db.notification_sent_since(
                self.conn, message.event, message.subject, iso(now - DEDUP_WINDOW)
            ):
                return False
            sent = self.channel.send(route(message, severity, self.project, now))
            if sent:
                db.record_notification(self.conn, message.event, message.subject, iso(now))
            return sent
        except Exception:  # notifications must never fail the pipeline
            log.exception("notification %s/%s failed", message.event, message.subject)
            return False

    def send_raw(self, delivery: Delivery) -> bool:
        try:
            return self.channel.send(delivery)
        except Exception:
            log.exception("raw notification failed")
            return False
