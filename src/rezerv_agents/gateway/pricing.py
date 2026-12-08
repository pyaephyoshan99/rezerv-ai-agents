"""Cost of one Messages API call from its ``usage`` block and the configured price table."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from rezerv_agents.config import ModelPrice, TokenPrices

PER_MILLION = 1_000_000


@dataclass(frozen=True)
class CallUsage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_5m_tokens: int = 0
    cache_write_1h_tokens: int = 0

    @property
    def cache_write_tokens(self) -> int:
        return self.cache_write_5m_tokens + self.cache_write_1h_tokens

    @property
    def prompt_tokens(self) -> int:
        """Everything that counts towards a prompt-length price tier: input, cache reads and cache writes."""
        return self.input_tokens + self.cache_read_tokens + self.cache_write_tokens


def _int(value: Any) -> int:
    try:
        return max(int(value or 0), 0)
    except (TypeError, ValueError):
        return 0


def usage_from_api(usage: Mapping[str, Any] | None, previous: CallUsage | None = None) -> CallUsage:
    """Read an API ``usage`` object. Fields missing here keep their value from ``previous`` (streaming sends
    input counts in ``message_start`` and the final output count in ``message_delta``)."""
    base = previous or CallUsage()
    if not usage:
        return base
    write_total = usage.get("cache_creation_input_tokens")
    breakdown = usage.get("cache_creation")
    if isinstance(breakdown, Mapping):
        write_5m = _int(breakdown.get("ephemeral_5m_input_tokens"))
        write_1h = _int(breakdown.get("ephemeral_1h_input_tokens"))
    elif write_total is not None:
        write_5m, write_1h = _int(write_total), 0  # no breakdown: the default 5-minute TTL
    else:
        write_5m, write_1h = base.cache_write_5m_tokens, base.cache_write_1h_tokens
    return CallUsage(
        input_tokens=_int(usage["input_tokens"]) if "input_tokens" in usage else base.input_tokens,
        output_tokens=_int(usage["output_tokens"]) if "output_tokens" in usage else base.output_tokens,
        cache_read_tokens=(
            _int(usage["cache_read_input_tokens"])
            if "cache_read_input_tokens" in usage
            else base.cache_read_tokens
        ),
        cache_write_5m_tokens=write_5m,
        cache_write_1h_tokens=write_1h,
    )


def price_for(model: str, prices: Mapping[str, ModelPrice]) -> ModelPrice | None:
    """The configured price for ``model``; a dated ID (``claude-x-1-2-20261001``) matches its base ID."""
    if model in prices:
        return prices[model]
    matches = [key for key in prices if model.startswith(key + "-")]
    return prices[max(matches, key=len)] if matches else None


def cost_usd(usage: CallUsage, price: ModelPrice) -> float:
    tier: TokenPrices = price
    long_prompt, threshold = price.long_prompt, price.long_prompt_over
    if long_prompt is not None and threshold is not None and usage.prompt_tokens > threshold:
        tier = long_prompt
    total = (
        usage.input_tokens * tier.input
        + usage.output_tokens * tier.output
        + usage.cache_read_tokens * tier.cache_read
        + usage.cache_write_5m_tokens * tier.cache_write_5m
        + usage.cache_write_1h_tokens * tier.cache_write_1h
    )
    return round(total / PER_MILLION, 6)


def worst_case_cost_usd(
    *, body_bytes: int, max_tokens: int, price: ModelPrice, bytes_per_token: float
) -> float:
    """The most a call can cost, reserved against the budgets before it is sent.

    The prompt is estimated at one token per ``bytes_per_token`` bytes of request body (JSON overhead makes
    real prompts use fewer) and every prompt token is priced at the dearest input-side rate (plain input or a
    cache write), since the request decides which it is. The answer is ``max_tokens`` at the output rate
    (thinking counts towards ``max_tokens``)."""
    prompt_tokens = math.ceil(body_bytes / bytes_per_token)
    tier: TokenPrices = price
    long_prompt, threshold = price.long_prompt, price.long_prompt_over
    if long_prompt is not None and threshold is not None and prompt_tokens > threshold:
        tier = long_prompt
    input_rate = max(tier.input, tier.cache_write_5m, tier.cache_write_1h)
    return round((prompt_tokens * input_rate + max_tokens * tier.output) / PER_MILLION, 6)
