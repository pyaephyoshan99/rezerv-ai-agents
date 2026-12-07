"""Pure gateway rules: usage parsing, price lookup, cost, and budget refusals (including the boundaries)."""

from __future__ import annotations

import pytest

from rezerv_agents.config import DEFAULT_PRICES, GatewaySettings
from rezerv_agents.gateway.budgets import Spending, budget_refusal
from rezerv_agents.gateway.pricing import CallUsage, cost_usd, price_for, usage_from_api

HAIKU = DEFAULT_PRICES["claude-haiku-5-5"]
SONNET = DEFAULT_PRICES["claude-sonnet-5-5"]
OPUS = DEFAULT_PRICES["claude-opus-5-5"]


# usage_from_api ---------------------------------------------------------------------------------------------


def test_usage_reads_every_field() -> None:
    usage = usage_from_api(
        {
            "input_tokens": 10,
            "output_tokens": 20,
            "cache_read_input_tokens": 30,
            "cache_creation_input_tokens": 70,
            "cache_creation": {"ephemeral_5m_input_tokens": 40, "ephemeral_1h_input_tokens": 30},
        }
    )
    assert usage == CallUsage(10, 20, 30, 40, 30)
    assert usage.cache_write_tokens == 70
    assert usage.prompt_tokens == 10 + 30 + 70


def test_cache_writes_without_breakdown_count_as_5_minute_writes() -> None:
    usage = usage_from_api({"input_tokens": 1, "cache_creation_input_tokens": 500})
    assert usage.cache_write_5m_tokens == 500
    assert usage.cache_write_1h_tokens == 0


def test_streaming_usage_merges_start_and_delta() -> None:
    start = usage_from_api(
        {
            "input_tokens": 100,
            "output_tokens": 1,
            "cache_read_input_tokens": 5,
            "cache_creation_input_tokens": 7,
        }
    )
    final = usage_from_api({"output_tokens": 250}, start)
    assert final == CallUsage(100, 250, 5, 7, 0)


@pytest.mark.parametrize("raw", [None, {}])
def test_missing_usage_keeps_the_previous_value(raw: dict[str, int] | None) -> None:
    previous = CallUsage(1, 2, 3, 4, 5)
    assert usage_from_api(raw, previous) == previous


def test_bad_or_negative_counts_are_read_as_zero() -> None:
    usage = usage_from_api({"input_tokens": "lots", "output_tokens": -5, "cache_read_input_tokens": None})
    assert usage == CallUsage()


# price_for --------------------------------------------------------------------------------------------------


def test_price_for_exact_and_dated_ids() -> None:
    assert price_for("claude-sonnet-5-5", DEFAULT_PRICES) is SONNET
    assert price_for("claude-sonnet-5-5-20261001", DEFAULT_PRICES) is SONNET


def test_price_for_picks_the_longest_matching_prefix() -> None:
    prices = {"claude-x": SONNET, "claude-x-1": OPUS}
    assert price_for("claude-x-1-20260101", prices) is OPUS
    assert price_for("claude-x-2", prices) is SONNET


@pytest.mark.parametrize("model", ["claude-sonnet-5", "claude-sonnet-5-55", "gpt-x", "", "claude-opus-5-5x"])
def test_unknown_models_have_no_price(model: str) -> None:
    assert price_for(model, DEFAULT_PRICES) is None


# cost_usd ---------------------------------------------------------------------------------------------------


def test_cost_uses_every_token_kind() -> None:
    usage = CallUsage(
        input_tokens=1_000_000,
        output_tokens=1_000_000,
        cache_read_tokens=1_000_000,
        cache_write_5m_tokens=1_000_000,
        cache_write_1h_tokens=1_000_000,
    )
    assert cost_usd(usage, OPUS) == pytest.approx(4 + 20 + 0.20 + 5 + 8)


def test_cost_is_rounded_to_micro_dollars() -> None:
    assert cost_usd(CallUsage(input_tokens=1), SONNET) == 0.000002
    assert cost_usd(CallUsage(), SONNET) == 0.0


def test_haiku_prompt_at_the_threshold_uses_the_base_tier() -> None:
    usage = CallUsage(input_tokens=60_000, cache_read_tokens=40_000, output_tokens=1_000)
    assert usage.prompt_tokens == 100_000
    assert cost_usd(usage, HAIKU) == pytest.approx((60_000 * 0.10 + 40_000 * 0.01 + 1_000 * 0.50) / 1e6)


def test_haiku_prompt_over_the_threshold_uses_the_long_tier_for_every_token() -> None:
    # cache writes count towards the prompt length, so 1 extra written token tips it over
    usage = CallUsage(
        input_tokens=60_000, cache_read_tokens=40_000, cache_write_1h_tokens=1, output_tokens=1_000
    )
    expected = (60_000 * 0.50 + 40_000 * 0.05 + 1 * 1 + 1_000 * 2.50) / 1e6
    assert cost_usd(usage, HAIKU) == pytest.approx(expected)


def test_models_without_a_long_tier_never_switch() -> None:
    usage = CallUsage(input_tokens=500_000)
    assert cost_usd(usage, SONNET) == pytest.approx(500_000 * 2 / 1e6)


# budget_refusal ---------------------------------------------------------------------------------------------

SETTINGS = GatewaySettings(daily_usd=50, monthly_usd=500)


def _spending(run: float = 0, limit: float = 8, day: float = 0, month: float = 0) -> Spending:
    return Spending(run_id="R-0001", run_usd=run, run_limit_usd=limit, day_usd=day, month_usd=month)


def test_under_every_limit_is_allowed() -> None:
    assert budget_refusal(_spending(run=7.99, day=49.99, month=499.99), SETTINGS) is None


def test_run_limit_reached_exactly_is_refused() -> None:
    assert budget_refusal(_spending(run=8), SETTINGS) == (
        "budget exceeded: run R-0001 has spent $8.00 of its $8.00 limit"
    )


def test_daily_limit_is_refused() -> None:
    assert budget_refusal(_spending(day=50), SETTINGS) == (
        "budget exceeded: $50.00 spent today (UTC) of the $50.00 daily limit"
    )


def test_monthly_limit_is_refused() -> None:
    assert budget_refusal(_spending(day=1, month=500.5), SETTINGS) == (
        "budget exceeded: $500.50 spent this month (UTC) of the $500.00 monthly limit"
    )


def test_the_run_limit_is_reported_first() -> None:
    reason = budget_refusal(_spending(run=9, day=60, month=600), SETTINGS)
    assert reason is not None
    assert reason.startswith("budget exceeded: run R-0001")


def test_a_zero_run_limit_refuses_everything() -> None:
    assert budget_refusal(_spending(run=0, limit=0), SETTINGS) is not None
