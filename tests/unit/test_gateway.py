"""The LLM gateway against a fake Claude API (recorded-style payloads in tests/fixtures/anthropic)."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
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

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.unreachable:
            raise httpx.ConnectError("no route to host")
        self.requests.append(request)
        if self.status != 200:
            return httpx.Response(
                self.status,
                json={"type": "error", "error": {"type": "overloaded_error", "message": "busy"}},
                headers={"request-id": "req_err"},
            )
        if request.url.path.endswith("/count_tokens"):
            return httpx.Response(200, json={"input_tokens": 42})
        if json.loads(request.content).get("stream"):
            return httpx.Response(
                200, content=STREAM, headers={"content-type": "text/event-stream", "request-id": "req_s"}
            )
        return httpx.Response(200, content=MESSAGE, headers={"content-type": "application/json"})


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


def body(*, stream: bool = False, model: str = "claude-sonnet-5-5") -> dict[str, Any]:
    return {
        "model": model,
        "max_tokens": 100,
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
    assert (await env.post(body())).status_code == 200  # 7.99 < 8: allowed, may go over by this call
    refused = await env.post(body())
    assert refused.status_code == 403
    assert f"run {env.run_id} has spent $8.01 of its $8.00 limit" in refused.json()["error"]["message"]
    assert (await env.store.refusal(env.token) or "").startswith("budget exceeded")
    assert len(env.upstream.requests) == 1  # only the first call was forwarded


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
