"""Budget rules (BUILD_SPEC.md sections 10 and 11). Pure functions; spending is summed from ``llm_calls``."""

from __future__ import annotations

from dataclasses import dataclass

from rezerv_agents.config import GatewaySettings


@dataclass(frozen=True)
class Spending:
    run_id: str
    run_usd: float
    run_limit_usd: float
    day_usd: float
    month_usd: float


def budget_refusal(spending: Spending, settings: GatewaySettings) -> str | None:
    """Why a new call must be refused, or None. Checked before every call; the limit is reached when spending
    equals it, so at most the calls already in flight can go over."""
    if spending.run_usd >= spending.run_limit_usd:
        return (
            f"budget exceeded: run {spending.run_id} has spent ${spending.run_usd:.2f} "
            f"of its ${spending.run_limit_usd:.2f} limit"
        )
    if spending.day_usd >= settings.daily_usd:
        return (
            f"budget exceeded: ${spending.day_usd:.2f} spent today (UTC) "
            f"of the ${settings.daily_usd:.2f} daily limit"
        )
    if spending.month_usd >= settings.monthly_usd:
        return (
            f"budget exceeded: ${spending.month_usd:.2f} spent this month (UTC) "
            f"of the ${settings.monthly_usd:.2f} monthly limit"
        )
    return None
