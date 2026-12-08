"""The LLM gateway against a fake Claude API (recorded-style payloads in tests/fixtures/anthropic)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from rezerv_agents.config import GatewaySettings
from rezerv_agents.db.store import RunStore
from rezerv_agents.gateway.app import create_gateway_app
from rezerv_agents.gateway.store import RULE_DRAFTING_STAGE, GatewayStore
from rezerv_agents.statemachine import RunState
from tests.unit.test_pipeline import TASK

FIXTURES = Path(__file__).parent.parent / "fixtures" / "anthropic"
MESSAGE = (FIXTURES / "message.json").read_bytes()
STREAM = (FIXTURES / "stream.sse").read_bytes()
REAL_KEY = "sk-ant-test-not-a-real-key"
MESSAGE_COST = 0.0159  # sonnet: 1200 in, 3000 5m writes, 20000 reads, 400 out
STREAM_COST = 0.0762  # opus: 50 in, 8000 5m writes, 2000 1h writes, 1000 out
NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)


@dataclass
class Upstream:
    """A fake Claude API that records what it was sent."""

    requests: list[httpx.Request] = field(default_factory=list)
    status: int = 200
    unreachable: bool = False
    break_stream: bool = False  # send part of the stream, then fail
    gate: asyncio.Event | None = None  # if set, hold each call until the gate opens
    arrived: asyncio.Event = field(default_factory=asyncio.Event)

    async def handler(self, request: httpx.Request) -> httpx.Response:
        if self.unreachable:
            raise httpx.ConnectError("no route to host")
        self.requests.append(request)
        self.arrived.set()
        if self.gate is not None:
            await self.gate.wait()
        if self.status != 200:
            return httpx.Response(
                self.status,
                json={"type": "error", "error": {"type": "overloaded_error", "message": "busy"}},
                headers={"request-id": "req_err"},
            )
        if request.url.path.endswith("/count_tokens"):
            return httpx.Response(200, json={"input_tokens": 42})
        if json.loads(request.content).get("stream"):
            if self.break_stream:
                return httpx.Response(
                    200, stream=_broken_stream(), headers={"content-type": "text/event-stream"}
                )
            return httpx.Response(
                200, content=STREAM, headers={"content-type": "text/event-stream", "request-id": "req_s"}
            )
        return httpx.Response(200, content=MESSAGE, headers={"content-type": "application/json"})


class _broken_stream(httpx.AsyncByteStream):  # noqa: N801 - reads like the function it stands in for
    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield STREAM[: STREAM.index(b"\n\n") + 2]  # message_start: input usage only
        raise httpx.ReadError("connection reset")


@dataclass
class Env:
    client: httpx.AsyncClient
    upstream: Upstream
    store: GatewayStore
    runs: RunStore
    run_id: str
    token: str
    engine: AsyncEngine

    async def post(
        self, body: dict[str, Any], *, token: str | None = None, path: str = "/v1/messages"
    ) -> httpx.Response:
        headers = {"anthropic-version": "2023-06-01", "x-api-key": token if token is not None else self.token}
        return await self.client.post(path, json=body, headers=headers)

    async def spend(self, usd: float, *, run_id: str | None = None) -> None:
        """Pretend earlier calls cost ``usd``."""
        async with self.engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO llm_calls (run_id, token_hash, stage, model, status_code, input_tokens, "
                    "cache_read_tokens, cache_write_tokens, cache_write_1h_tokens, output_tokens, cost_usd, "
                    "duration_ms, created_at) "
                    "VALUES (:r, 'x', 'planning', 'm', 200, 0, 0, 0, 0, 0, :c, 0, :t)"
                ),
                {"r": run_id or self.run_id, "c": usd, "t": NOW},
            )


def body(*, stream: bool = False, model: str = "claude-sonnet-5-5", max_tokens: Any = 100) -> dict[str, Any]:
    return {
        "model": model,
        "max_tokens": max_tokens,
        "stream": stream,
        "messages": [{"role": "user", "content": "hi"}],
    }


@pytest.fixture
async def env(db: AsyncEngine) -> AsyncIterator[Env]:
    runs = RunStore(db)
    store = GatewayStore(db)
    run = await runs.create_run(task=TASK, repo="/r", created_by="t")
    token = await store.issue(run_id=run.id, job_id=None, stage="planning", run_limit_usd=8.0)
    upstream = Upstream()
    upstream_client = httpx.AsyncClient(transport=httpx.MockTransport(upstream.handler))
    app = create_gateway_app(
        store=store,
        runs=runs,
        settings=GatewaySettings(daily_usd=50, monthly_usd=500, upstream_url="https://api.example.invalid"),
        api_key=REAL_KEY,
        client=upstream_client,
        clock=lambda: NOW,
    )
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway")
    yield Env(client, upstream, store, runs, run.id, token, db)
    await client.aclose()
    await upstream_client.aclose()


# ---------------------------------------------------------------- forwarding and accounting


async def test_call_is_forwarded_with_the_real_key_and_recorded(env: Env) -> None:
    response = await env.post(body())
    assert response.status_code == 200
    assert response.content == MESSAGE

    sent = env.upstream.requests[0]
    assert str(sent.url) == "https://api.example.invalid/v1/messages"
    assert sent.headers["x-api-key"] == REAL_KEY
    assert env.token not in str(sent.headers)
    assert sent.headers["anthropic-version"] == "2023-06-01"
    assert json.loads(sent.content) == body()

    calls = await env.store.calls(env.run_id)
    assert len(calls) == 1
    call = calls[0]
    assert (call.stage, call.model, call.status_code) == ("planning", "claude-sonnet-5-5", 200)
    assert (call.input_tokens, call.cache_write_tokens, call.cache_read_tokens, call.output_tokens) == (
        1200,
        3000,
        20000,
        400,
    )
    assert call.cost_usd == pytest.approx(MESSAGE_COST)
    assert await env.store.spent_by_run(env.run_id) == pytest.approx(MESSAGE_COST)


async def test_streaming_passes_through_unchanged_and_usage_is_read_from_the_stream(env: Env) -> None:
    async with env.client.stream(
        "POST",
        "/v1/messages",
        json=body(stream=True, model="claude-opus-5-5"),
        headers={"x-api-key": env.token},
    ) as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        assert response.headers["request-id"] == "req_s"
        received = b"".join([chunk async for chunk in response.aiter_raw()])
    assert received == STREAM
    (call,) = await env.store.calls(env.run_id)
    assert (call.input_tokens, call.cache_write_tokens, call.output_tokens) == (50, 10000, 1000)
    assert call.cost_usd == pytest.approx(STREAM_COST)
    totals = await env.store.totals(env.token)
    assert totals.calls == 1
    assert totals.cost_usd == pytest.approx(STREAM_COST)
    assert totals.usage.output_tokens == 1000


async def test_bearer_token_is_accepted(env: Env) -> None:
    response = await env.client.post(
        "/v1/messages", json=body(), headers={"authorization": f"Bearer {env.token}"}
    )
    assert response.status_code == 200


async def test_dated_model_ids_use_the_base_price(env: Env) -> None:
    response = await env.post(body(model="claude-sonnet-5-5-20261101"))
    assert response.status_code == 200
    (call,) = await env.store.calls(env.run_id)
    assert call.cost_usd == pytest.approx(MESSAGE_COST)


async def test_upstream_errors_are_passed_back_and_recorded_at_zero_cost(env: Env) -> None:
    env.upstream.status = 529
    response = await env.post(body())
    assert response.status_code == 529
    assert response.json()["error"]["type"] == "overloaded_error"
    (call,) = await env.store.calls(env.run_id)
    assert (call.status_code, call.cost_usd) == (529, 0)


async def test_unreachable_upstream_is_a_502(env: Env) -> None:
    env.upstream.unreachable = True
    response = await env.post(body())
    assert response.status_code == 502
    assert response.json()["type"] == "error"


async def test_count_tokens_is_forwarded_but_not_recorded(env: Env) -> None:
    response = await env.post(body(), path="/v1/messages/count_tokens")
    assert response.status_code == 200
    assert response.json() == {"input_tokens": 42}
    assert await env.store.calls(env.run_id) == []


# ---------------------------------------------------------------- refusals: nothing is forwarded


async def _refused(env: Env, response: httpx.Response, status: int, message: str) -> None:
    assert response.status_code == status, response.text
    error = response.json()
    assert error["type"] == "error"
    assert message in error["error"]["message"]
    assert env.upstream.requests == []


@pytest.mark.parametrize("token", ["", "rzg_not-a-real-token", "sk-ant-api03-someone-elses-key"])
async def test_unknown_tokens_are_refused(env: Env, token: str) -> None:
    await _refused(env, await env.post(body(), token=token), 403, "invalid, expired or revoked")


async def test_revoked_token_is_refused(env: Env) -> None:
    await env.store.revoke(env.token)
    await _refused(env, await env.post(body()), 403, "invalid, expired or revoked")


async def test_token_dies_when_the_run_stops(env: Env) -> None:
    await env.runs.transition(env.run_id, RunState.FAILED, reason="stopped")
    await _refused(env, await env.post(body()), 403, "invalid, expired or revoked")


async def test_rule_drafting_token_outlives_its_stopped_run(env: Env) -> None:
    """M8: `/remember` on a merged PR is drafted after the run is DONE; that token alone keeps working."""
    drafting = await env.store.issue(
        run_id=env.run_id, job_id=None, stage=RULE_DRAFTING_STAGE, run_limit_usd=0.10
    )
    await env.runs.transition(env.run_id, RunState.FAILED, reason="stopped")
    await _refused(env, await env.post(body()), 403, "invalid, expired or revoked")  # the stage token died
    assert (await env.post(body(), token=drafting)).status_code == 200


async def test_rule_drafting_token_is_still_revocable_and_capped(env: Env) -> None:
    drafting = await env.store.issue(
        run_id=env.run_id, job_id=None, stage=RULE_DRAFTING_STAGE, run_limit_usd=0.01
    )
    await env.runs.transition(env.run_id, RunState.FAILED, reason="stopped")
    assert (await env.post(body(), token=drafting)).status_code == 200  # $0.0159: over the cap after this
    capped = await env.post(body(), token=drafting)
    assert capped.status_code == 403
    assert (await env.store.refusal(drafting) or "").startswith("budget exceeded")
    await env.store.revoke(drafting)
    revoked = await env.post(body(), token=drafting)
    assert revoked.status_code == 403
    assert "invalid, expired or revoked" in revoked.json()["error"]["message"]
    assert len(env.upstream.requests) == 1  # only the first call was forwarded


async def test_rule_drafting_token_obeys_the_kill_switch(env: Env) -> None:
    drafting = await env.store.issue(
        run_id=env.run_id, job_id=None, stage=RULE_DRAFTING_STAGE, run_limit_usd=1.0
    )
    await env.runs.set_kill_switch(True, actor="ops")
    await _refused(env, await env.post(body(), token=drafting), 403, "kill switch is on")


async def test_kill_switch_refuses_every_call(env: Env) -> None:
    await env.runs.set_kill_switch(True, actor="ops")
    await _refused(env, await env.post(body()), 403, "kill switch is on")
    await _refused(env, await env.post(body(), path="/v1/messages/count_tokens"), 403, "kill switch is on")
    assert await env.store.refusal(env.token) == "kill switch is on: all model calls are stopped"
    await env.runs.set_kill_switch(False, actor="ops")
    assert (await env.post(body())).status_code == 200


async def test_unpriced_model_is_refused(env: Env) -> None:
    await _refused(env, await env.post(body(model="claude-unknown-9")), 400, "no price")


async def test_body_without_a_model_is_refused(env: Env) -> None:
    response = await env.client.post("/v1/messages", content=b"not json", headers={"x-api-key": env.token})
    await _refused(env, response, 400, "must be JSON with a model")


async def test_run_budget(env: Env) -> None:
    await env.spend(7.99)
    assert (await env.post(body())).status_code == 200  # its worst case (~$0.001) fits in the $0.01 left
    refused = await env.post(body())
    assert refused.status_code == 403
    assert f"run {env.run_id} has spent $8.01 of its $8.00 limit" in refused.json()["error"]["message"]
    assert (await env.store.refusal(env.token) or "").startswith("budget exceeded")
    assert len(env.upstream.requests) == 1  # only the first call was forwarded


# ---------------------------------------------------------------- reservations: budgets are a hard cap (H1)


async def reserved(env: Env) -> float:
    async with env.engine.connect() as conn:
        total = await conn.execute(text("SELECT COALESCE(SUM(amount_usd), 0) FROM gateway_reservations"))
        return float(total.scalar_one())


async def test_a_call_whose_worst_case_does_not_fit_is_refused_before_it_is_sent(env: Env) -> None:
    await env.spend(7.5)
    # sonnet, 64,000 output tokens: up to $0.64, and only $0.50 is left
    refused = await env.post(body(max_tokens=64_000))
    assert refused.status_code == 403
    assert (
        "has $0.50 of its $8.00 limit left and this call could cost up to $0.64"
        in (refused.json()["error"]["message"])
    )
    assert env.upstream.requests == []
    assert await reserved(env) == 0
    assert (await env.post(body(max_tokens=40_000))).status_code == 200  # up to $0.40: fits


async def test_concurrent_calls_cannot_overspend_together(env: Env) -> None:
    await env.spend(7.0)  # $1.00 left; each call below could cost up to $0.60
    env.upstream.gate = asyncio.Event()
    first = asyncio.create_task(env.post(body(max_tokens=60_000)))
    await asyncio.wait_for(env.upstream.arrived.wait(), timeout=5)  # the first call is in flight
    assert await reserved(env) == pytest.approx(0.6, abs=0.001)
    second = await asyncio.wait_for(env.post(body(max_tokens=60_000)), timeout=5)
    assert second.status_code == 403
    assert "could cost up to $0.60" in second.json()["error"]["message"]
    env.upstream.gate.set()
    assert (await first).status_code == 200
    assert len(env.upstream.requests) == 1
    assert await reserved(env) == 0  # released once the first call was recorded


async def test_concurrent_calls_cannot_overspend_the_daily_budget(env: Env) -> None:
    other = await env.runs.create_run(task=TASK, repo="/r", created_by="t")
    await env.spend(49.0, run_id=other.id)  # earlier runs spent $49 today
    second = await env.runs.create_run(task=TASK, repo="/r", created_by="t")
    second_token = await env.store.issue(run_id=second.id, job_id=None, stage="coding", run_limit_usd=8)
    env.upstream.gate = asyncio.Event()
    first = asyncio.create_task(env.post(body(max_tokens=60_000)))
    await asyncio.wait_for(env.upstream.arrived.wait(), timeout=5)
    refused = await asyncio.wait_for(env.post(body(max_tokens=60_000), token=second_token), timeout=5)
    assert refused.status_code == 403
    assert "of the $50.00 daily limit is left today" in refused.json()["error"]["message"]
    env.upstream.gate.set()
    assert (await first).status_code == 200


async def test_reservation_is_released_after_an_upstream_error(env: Env) -> None:
    env.upstream.status = 529
    assert (await env.post(body(max_tokens=60_000))).status_code == 529
    assert await reserved(env) == 0


async def test_reservation_is_released_when_the_upstream_is_unreachable(env: Env) -> None:
    env.upstream.unreachable = True
    assert (await env.post(body(max_tokens=60_000))).status_code == 502
    assert await reserved(env) == 0
    assert await env.store.calls(env.run_id) == []


async def test_reservation_is_released_after_a_stream(env: Env) -> None:
    response = await env.post(body(stream=True, model="claude-opus-5-5", max_tokens=60_000))
    assert response.status_code == 200
    assert await reserved(env) == 0
    (call,) = await env.store.calls(env.run_id)
    assert call.cost_usd == pytest.approx(STREAM_COST)


async def test_a_broken_stream_is_recorded_and_its_reservation_released(env: Env) -> None:
    env.upstream.break_stream = True
    with pytest.raises(httpx.ReadError):
        await env.post(body(stream=True, model="claude-opus-5-5", max_tokens=60_000))
    assert await reserved(env) == 0
    (call,) = await env.store.calls(env.run_id)
    assert call.input_tokens == 50  # what message_start reported before the stream broke


async def _reserve_directly(env: Env, usd: float, expires_at: datetime) -> None:
    async with env.engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO gateway_reservations (run_id, token_hash, amount_usd, created_at, expires_at) "
                "VALUES (:r, 'x', :a, :c, :e)"
            ),
            {"r": env.run_id, "a": usd, "c": NOW, "e": expires_at},
        )


async def test_live_reservations_count_against_the_budget(env: Env) -> None:
    await _reserve_directly(env, 7.9995, NOW + timedelta(minutes=5))  # a call in flight elsewhere
    refused = await env.post(body())
    assert refused.status_code == 403
    assert "budget exceeded" in refused.json()["error"]["message"]


async def test_expired_reservations_stop_counting(env: Env) -> None:
    await _reserve_directly(env, 7.9995, NOW - timedelta(seconds=1))  # e.g. the gateway crashed mid-call
    assert (await env.post(body())).status_code == 200


@pytest.mark.parametrize("max_tokens", [None, 0, -5, "100", 1.5, True])
async def test_a_call_needs_a_positive_max_tokens(env: Env, max_tokens: Any) -> None:
    await _refused(env, await env.post(body(max_tokens=max_tokens)), 400, "max_tokens")
    assert env.upstream.requests == []


async def test_count_tokens_needs_no_max_tokens_and_reserves_nothing(env: Env) -> None:
    payload = body()
    del payload["max_tokens"]
    assert (await env.post(payload, path="/v1/messages/count_tokens")).status_code == 200
    assert await reserved(env) == 0


async def test_daily_budget_counts_every_run(env: Env) -> None:
    other = await env.runs.create_run(task=TASK, repo="/r", created_by="t")
    await env.spend(50.0, run_id=other.id)
    await _refused(env, await env.post(body()), 403, "$50.00 spent today (UTC) of the $50.00 daily limit")


async def test_monthly_budget(env: Env) -> None:
    other = await env.runs.create_run(task=TASK, repo="/r", created_by="t")
    async with env.engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO llm_calls (run_id, token_hash, stage, model, status_code, input_tokens, "
                "cache_read_tokens, cache_write_tokens, cache_write_1h_tokens, output_tokens, cost_usd, "
                "duration_ms, created_at) VALUES (:r, 'x', 'planning', 'm', 200, 0, 0, 0, 0, 0, 500, 0, :t)"
            ),
            {"r": other.id, "t": datetime(2026, 12, 2, tzinfo=UTC)},  # earlier this month, not today
        )
    await _refused(env, await env.post(body()), 403, "of the $500.00 monthly limit")


async def test_spending_from_last_month_does_not_count(env: Env) -> None:
    async with env.engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO llm_calls (run_id, token_hash, stage, model, status_code, input_tokens, "
                "cache_read_tokens, cache_write_tokens, cache_write_1h_tokens, output_tokens, cost_usd, "
                "duration_ms, created_at) VALUES (:r, 'x', 'planning', 'm', 200, 0, 0, 0, 0, 0, 900, 0, :t)"
            ),
            {"r": env.run_id, "t": datetime(2026, 11, 30, tzinfo=UTC)},
        )
    # 900 on this run is still over its own $8 limit: use a fresh run for the global check
    run = await env.runs.create_run(task=TASK, repo="/r", created_by="t")
    token = await env.store.issue(run_id=run.id, job_id=None, stage="coding", run_limit_usd=8)
    assert (await env.post(body(), token=token)).status_code == 200


@pytest.mark.parametrize("path", ["/v1/models", "/v1/messages/batches", "/v1/files", "/api/oauth/profile"])
async def test_other_endpoints_do_not_exist(env: Env, path: str) -> None:
    await _refused(env, await env.post(body(), path=path), 404, "not available through the gateway")
