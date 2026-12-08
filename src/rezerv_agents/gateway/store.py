"""Gateway persistence: per-job tokens, refusals, and the ``llm_calls`` ledger budgets are summed from."""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from rezerv_agents.db.engine import make_sessionmaker
from rezerv_agents.db.models import LlmCallRow, RunRow, RunTokenRow
from rezerv_agents.gateway.pricing import CallUsage
from rezerv_agents.runtime.base import Usage
from rezerv_agents.statemachine import TERMINAL

TOKEN_PREFIX = "rzg_"  # noqa: S105 - a public prefix that marks gateway tokens, not a secret
# Work billed to a run after the run itself has stopped: drafting a rule from a `/remember` on a merged PR
# (section 9.4). Tokens for these stages must still be unrevoked, and the kill switch and every budget
# (run, daily, global) still apply. Tokens for every other stage stop working when their run stops.
RULE_DRAFTING_STAGE = "rule_drafting"
POST_RUN_STAGES = frozenset({RULE_DRAFTING_STAGE})


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Grant:
    """What a valid token allows: calls for one stage of one run, up to the run's limit."""

    token_hash: str
    run_id: str
    stage: str
    run_limit_usd: float


@dataclass(frozen=True)
class Totals:
    cost_usd: float
    usage: Usage
    calls: int


class GatewayStore:
    def __init__(self, engine: AsyncEngine) -> None:
        self._sessions = make_sessionmaker(engine)

    # ------------------------------------------------------------------ tokens

    async def issue(self, *, run_id: str, job_id: int | None, stage: str, run_limit_usd: float) -> str:
        """Create a token for one job. Only its hash is stored; the token itself is returned once."""
        token = TOKEN_PREFIX + secrets.token_urlsafe(32)
        async with self._sessions() as session, session.begin():
            session.add(
                RunTokenRow(
                    token_hash=hash_token(token),
                    run_id=run_id,
                    job_id=job_id,
                    stage=stage,
                    run_limit_usd=run_limit_usd,
                )
            )
        return token

    async def revoke(self, token: str) -> None:
        async with self._sessions() as session, session.begin():
            await session.execute(
                update(RunTokenRow)
                .where(RunTokenRow.token_hash == hash_token(token), RunTokenRow.revoked_at.is_(None))
                .values(revoked_at=func.now())
            )

    async def grant(self, token: str) -> Grant | None:
        """The grant for ``token`` if it is known, not revoked, and its run has not stopped.

        Tokens for ``POST_RUN_STAGES`` keep working after their run stops (until revoked)."""
        if not token.startswith(TOKEN_PREFIX):
            return None
        async with self._sessions() as session:
            row = (
                await session.execute(
                    select(RunTokenRow, RunRow.state)
                    .join(RunRow, RunRow.id == RunTokenRow.run_id)
                    .where(RunTokenRow.token_hash == hash_token(token), RunTokenRow.revoked_at.is_(None))
                )
            ).one_or_none()
        if row is None:
            return None
        token_row, state = row
        if state in {s.value for s in TERMINAL} and token_row.stage not in POST_RUN_STAGES:
            return None
        return Grant(
            token_hash=token_row.token_hash,
            run_id=token_row.run_id,
            stage=token_row.stage,
            run_limit_usd=token_row.run_limit_usd,
        )

    async def refuse(self, token_hash: str, reason: str) -> None:
        async with self._sessions() as session, session.begin():
            await session.execute(
                update(RunTokenRow).where(RunTokenRow.token_hash == token_hash).values(refusal=reason)
            )

    async def refusal(self, token: str) -> str | None:
        """Why the gateway last refused ``token`` (budget, kill switch), if it did."""
        async with self._sessions() as session:
            row = await session.get(RunTokenRow, hash_token(token))
            return row.refusal if row is not None else None

    # ------------------------------------------------------------------ the ledger

    async def record_call(
        self,
        grant: Grant,
        *,
        model: str,
        status_code: int,
        usage: CallUsage,
        cost_usd: float,
        duration_ms: int,
    ) -> None:
        async with self._sessions() as session, session.begin():
            session.add(
                LlmCallRow(
                    run_id=grant.run_id,
                    token_hash=grant.token_hash,
                    stage=grant.stage,
                    model=model,
                    status_code=status_code,
                    input_tokens=usage.input_tokens,
                    cache_read_tokens=usage.cache_read_tokens,
                    cache_write_tokens=usage.cache_write_tokens,
                    cache_write_1h_tokens=usage.cache_write_1h_tokens,
                    output_tokens=usage.output_tokens,
                    cost_usd=cost_usd,
                    duration_ms=duration_ms,
                )
            )

    async def spent_by_run(self, run_id: str) -> float:
        async with self._sessions() as session:
            total = (
                await session.execute(
                    select(func.coalesce(func.sum(LlmCallRow.cost_usd), 0)).where(LlmCallRow.run_id == run_id)
                )
            ).scalar_one()
        return float(total)

    async def spent_since(self, since: datetime) -> float:
        async with self._sessions() as session:
            total = (
                await session.execute(
                    select(func.coalesce(func.sum(LlmCallRow.cost_usd), 0)).where(
                        LlmCallRow.created_at >= since
                    )
                )
            ).scalar_one()
        return float(total)

    async def totals(self, token: str) -> Totals:
        """Cost and tokens of every call made with ``token`` so far."""
        async with self._sessions() as session:
            row = (
                await session.execute(
                    select(
                        func.coalesce(func.sum(LlmCallRow.cost_usd), 0),
                        func.coalesce(func.sum(LlmCallRow.input_tokens), 0),
                        func.coalesce(func.sum(LlmCallRow.output_tokens), 0),
                        func.coalesce(func.sum(LlmCallRow.cache_read_tokens), 0),
                        func.coalesce(func.sum(LlmCallRow.cache_write_tokens), 0),
                        func.count(LlmCallRow.id),
                    ).where(LlmCallRow.token_hash == hash_token(token))
                )
            ).one()
        cost, input_tokens, output_tokens, cache_read, cache_write, calls = row
        return Totals(
            cost_usd=round(float(cost), 6),
            usage=Usage(
                input_tokens=int(input_tokens),
                output_tokens=int(output_tokens),
                cache_read_tokens=int(cache_read),
                cache_write_tokens=int(cache_write),
            ),
            calls=int(calls),
        )

    async def calls(self, run_id: str) -> list[LlmCall]:
        async with self._sessions() as session:
            rows = (
                await session.execute(
                    select(LlmCallRow).where(LlmCallRow.run_id == run_id).order_by(LlmCallRow.id)
                )
            ).scalars()
            return [
                LlmCall(
                    stage=r.stage,
                    model=r.model,
                    status_code=r.status_code,
                    input_tokens=r.input_tokens,
                    output_tokens=r.output_tokens,
                    cache_read_tokens=r.cache_read_tokens,
                    cache_write_tokens=r.cache_write_tokens,
                    cost_usd=r.cost_usd,
                    created_at=r.created_at,
                )
                for r in rows
            ]


@dataclass(frozen=True)
class LlmCall:
    stage: str
    model: str
    status_code: int
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    cost_usd: float
    created_at: datetime


def day_start(now: datetime) -> datetime:
    now = now.astimezone(UTC)
    return datetime(now.year, now.month, now.day, tzinfo=UTC)


def month_start(now: datetime) -> datetime:
    now = now.astimezone(UTC)
    return datetime(now.year, now.month, 1, tzinfo=UTC)
