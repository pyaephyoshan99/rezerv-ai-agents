"""Budget rules (BUILD_SPEC.md sections 10 and 11). Pure functions.

Spending is the cost recorded in ``llm_calls`` plus the live reservations of calls still in flight, so the
budgets are a hard cap: a call is sent only if its worst-case cost fits in what is left of every budget.
"""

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


def budget_refusal(spending: Spending, settings: GatewaySettings, *, call_usd: float = 0.0) -> str | None:
    """Why a new call that could cost up to ``call_usd`` must be refused, or None."""
    if spending.run_usd >= spending.run_limit_usd:
        return (
            f"budget exceeded: run {spending.run_id} has spent ${spending.run_usd:.2f} "
            f"of its ${spending.run_limit_usd:.2f} limit"
        )
    if spending.run_usd + call_usd > spending.run_limit_usd:
        left = spending.run_limit_usd - spending.run_usd
        return (
            f"budget exceeded: run {spending.run_id} has ${left:.2f} of its "
            f"${spending.run_limit_usd:.2f} limit left and this call could cost up to ${call_usd:.2f}"
        )
    if spending.day_usd >= settings.daily_usd:
        return (
            f"budget exceeded: ${spending.day_usd:.2f} spent today (UTC) "
            f"of the ${settings.daily_usd:.2f} daily limit"
        )
    if spending.day_usd + call_usd > settings.daily_usd:
        return (
            f"budget exceeded: ${settings.daily_usd - spending.day_usd:.2f} of the ${settings.daily_usd:.2f} "
            f"daily limit is left today (UTC) and this call could cost up to ${call_usd:.2f}"
        )
    if spending.month_usd >= settings.monthly_usd:
        return (
            f"budget exceeded: ${spending.month_usd:.2f} spent this month (UTC) "
            f"of the ${settings.monthly_usd:.2f} monthly limit"
        )
    if spending.month_usd + call_usd > settings.monthly_usd:
        return (
            f"budget exceeded: ${settings.monthly_usd - spending.month_usd:.2f} of the "
            f"${settings.monthly_usd:.2f} monthly limit is left this month (UTC) "
            f"and this call could cost up to ${call_usd:.2f}"
        )
    return None
