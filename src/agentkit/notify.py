"""Notifications: pluggable channel interface, Discord webhook implementation, 6-hour dedup."""

from __future__ import annotations

import logging
import os
import sqlite3
import time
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
    target: str  # "alerts" | "log"
    payload: dict[str, Any] = field(default_factory=dict)


def truncate(text: str, limit: int) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def build_payload(
    message: Message, severity: Severity, project: str, mention_user_id: str, timestamp: datetime
) -> Delivery:
    """Pure Discord payload builder honoring embed limits; mentions only on critical/high."""
    footer = truncate(f"{project} · {message.step}" if message.step else project, FOOTER_MAX)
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
    description = truncate(message.description or "-", min(DESCRIPTION_MAX, max(budget, 1)))
    embed: dict[str, Any] = {
        "title": title,
        "description": description,
        "color": COLORS[severity],
        "footer": {"text": footer},
        "timestamp": iso(timestamp),
    }
    if message.url:
        embed["url"] = message.url
    if embed_fields:
        embed["fields"] = embed_fields
    payload: dict[str, Any] = {"username": f"agent-kit ({project})"[:80], "embeds": [embed]}
    mention = severity in (Severity.CRITICAL, Severity.HIGH) and mention_user_id
    if mention:
        payload["content"] = f"<@{mention_user_id}>"
        payload["allowed_mentions"] = {"parse": [], "users": [mention_user_id]}
    else:
        payload["allowed_mentions"] = {"parse": []}
    target = "log" if severity is Severity.LOW else "alerts"
    return Delivery(target=target, payload=payload)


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


@dataclass(frozen=True)
class DiscordChannel:
    alerts_url: str
    log_url: str
    timeout: float = HTTP_TIMEOUT_SECONDS

    def send(self, delivery: Delivery) -> bool:
        url = self.alerts_url if delivery.target == "alerts" else self.log_url
        if not url:
            log.warning("discord webhook for %s is not configured; message dropped", delivery.target)
            return False
        for attempt in (1, 2):
            try:
                response = httpx.post(url, json=delivery.payload, timeout=self.timeout)
            except httpx.HTTPError as exc:
                log.warning("discord post failed: %s", type(exc).__name__)
                return False
            if response.status_code == 429 and attempt == 1:
                time.sleep(min(_retry_after(response), MAX_RETRY_AFTER_SECONDS))
                continue
            if response.is_success:
                return True
            log.warning("discord post returned HTTP %s", response.status_code)
            return False
        return False


def _retry_after(response: httpx.Response) -> float:
    try:
        return float(response.json().get("retry_after", 1.0))
    except (ValueError, AttributeError):
        return float(response.headers.get("Retry-After", "1"))


def channel_from_profile(section: NotificationsSection) -> Channel:
    if section.channel == "none":
        return NullChannel()
    return DiscordChannel(
        alerts_url=os.environ.get(section.discord.alerts_webhook_env, ""),
        log_url=os.environ.get(section.discord.log_webhook_env, ""),
    )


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
            delivery = build_payload(message, severity, self.project, self.section.discord.mention_user_id, now)
            sent = self.channel.send(delivery)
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
