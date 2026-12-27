"""Cost estimate for agent runs that ended without a `result` event (timeout, crash).

Finished runs report their own cost. Here the tokens of every response are priced at list price; the stream
shows output tokens only partly, so an estimate is a lower bound.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

# Model family -> USD per million tokens: input, 5-minute cache write, 1-hour cache write, cache read, output.
# https://platform.claude.com/docs/en/about-claude/pricing (2026-12-27)
PRICES: dict[str, tuple[float, float, float, float, float]] = {
    "claude-fable-5-2": (8, 10, 16, 0.2, 40),
    "claude-fable-5-1": (10, 12.5, 20, 0.25, 50),
    "claude-fable-5": (10, 12.5, 20, 1, 50),
    "claude-opus-5-6": (4, 5, 8, 0.2, 20),
    "claude-opus-5-5": (4, 5, 8, 0.2, 20),
    "claude-opus-5": (5, 6.25, 10, 0.5, 25),
    "claude-sonnet-5-6": (2, 2.5, 4, 0.1, 10),
    "claude-sonnet-5-5": (2, 2.5, 4, 0.1, 10),
    "claude-sonnet-5": (2, 2.5, 4, 0.2, 10),
    "claude-sonnet-4-6": (3, 3.75, 6, 0.3, 15),
    "claude-haiku-5-5": (0.1, 0.125, 0.2, 0.01, 0.5),
    "claude-haiku-4-5": (1, 1.25, 2, 0.1, 5),
}
LONG_PROMPT_PRICES = {"claude-haiku-5-5": (100_000, (0.5, 0.625, 1.0, 0.05, 2.5))}
SUFFIX_RE = re.compile(r"(-\d{8})?(\[1m\])?$")


def _tokens(usage: Mapping[str, Any], name: str) -> int:
    value = usage.get(name)
    return int(value) if isinstance(value, int | float) else 0


def message_cost(model: str, usage: Mapping[str, Any]) -> float | None:
    """List price of one response; None for an unknown model."""
    model = SUFFIX_RE.sub("", model)
    prices = PRICES.get(model)
    if prices is None:
        return None
    read, written = _tokens(usage, "cache_read_input_tokens"), _tokens(usage, "cache_creation_input_tokens")
    plain = _tokens(usage, "input_tokens")
    if model in LONG_PROMPT_PRICES and plain + read + written > LONG_PROMPT_PRICES[model][0]:
        prices = LONG_PROMPT_PRICES[model][1]
    detail = usage.get("cache_creation")
    hour = _tokens(detail, "ephemeral_1h_input_tokens") if isinstance(detail, Mapping) else 0
    amounts = (plain, max(0, written - hour), hour, read, _tokens(usage, "output_tokens"))
    return sum(n * price for n, price in zip(amounts, prices, strict=True)) / 1e6


def estimate_cost(messages: Iterable[Mapping[str, Any]]) -> float:
    """Sum over `assistant` messages. One response is streamed as several events with the same id: the last counts."""
    latest: dict[str, tuple[str, Mapping[str, Any]]] = {}
    for message in messages:
        usage = message.get("usage")
        if isinstance(usage, Mapping):
            latest[str(message.get("id"))] = (str(message.get("model") or ""), usage)
    return sum(message_cost(model, usage) or 0.0 for model, usage in latest.values())
