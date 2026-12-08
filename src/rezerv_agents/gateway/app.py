"""The gateway HTTP app: an Anthropic Messages API endpoint for workers (BUILD_SPEC.md section 11).

For each ``POST /v1/messages``:

1. check the token (``x-api-key`` or ``Authorization: Bearer``): known, not revoked, run still active;
2. check the kill switch;
3. check the model has a price (an unpriced call could not be counted against a budget);
4. reserve the call's worst-case cost (its prompt estimated from the body size, plus ``max_tokens`` of output)
   if that fits in what is left of the run, daily and monthly budgets, counting the reservations of other
   calls in flight; otherwise refuse it. Budgets are a hard cap, even with concurrent calls;
5. forward the call to the Claude API with the real key (streaming is passed through unchanged);
6. read the usage from the response, record the call with its cost in ``llm_calls`` and release the
   reservation (one transaction; also when the call fails or the stream breaks).

Refusals use the API's own error format with status 403, which the Claude CLI does not retry (it retries a
401 for minutes). Budget and kill-switch refusals are noted on the token, so the stage that made the call can
report why it stopped. ``/v1/messages/count_tokens`` is
forwarded after steps 1-3 and is not recorded (it is free). Every other path is 404.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from rezerv_agents.api.limits import BadContentLengthError, BodyTooLargeError, read_body_limited
from rezerv_agents.config import GatewaySettings, ModelPrice
from rezerv_agents.db.store import RunStore
from rezerv_agents.gateway.pricing import CallUsage, cost_usd, price_for, usage_from_api, worst_case_cost_usd
from rezerv_agents.gateway.store import GatewayStore, Grant, Refused, Reservation
from rezerv_agents.logs import get_logger

_log = get_logger(__name__)

# Request headers passed on to the Claude API. Everything else (the worker's token, cookies, hop-by-hop
# headers, anything unexpected) is dropped; the real key is added by the gateway.
FORWARD_REQUEST_HEADERS = frozenset({"anthropic-version", "anthropic-beta", "content-type", "accept"})
# Response headers passed back to the worker.
FORWARD_RESPONSE_HEADERS = frozenset({"content-type", "request-id", "retry-after", "x-should-retry"})
FORWARD_RESPONSE_PREFIXES = ("anthropic-ratelimit-",)

Clock = Callable[[], datetime]


def _utcnow() -> datetime:
    return datetime.now(UTC)


def api_error(status: int, kind: str, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status, content={"type": "error", "error": {"type": kind, "message": message}}
    )


def _token(request: Request) -> str | None:
    key = request.headers.get("x-api-key")
    if key:
        return key
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip() or None
    return None


def _response_headers(upstream: httpx.Response) -> dict[str, str]:
    return {
        k: v
        for k, v in upstream.headers.items()
        if k.lower() in FORWARD_RESPONSE_HEADERS or k.lower().startswith(FORWARD_RESPONSE_PREFIXES)
    }


def _passthrough(upstream: httpx.Response, content: bytes) -> Response:
    return Response(content=content, status_code=upstream.status_code, headers=_response_headers(upstream))


class SseUsage:
    """Reads ``usage`` from a Messages API event stream as the bytes pass through."""

    def __init__(self) -> None:
        self.usage = CallUsage()
        self._buffer = b""

    def feed(self, chunk: bytes) -> None:
        self._buffer += chunk.replace(b"\r\n", b"\n")
        while b"\n\n" in self._buffer:
            event, self._buffer = self._buffer.split(b"\n\n", 1)
            self._event(event)

    def _event(self, event: bytes) -> None:
        data = b"\n".join(line[5:].strip() for line in event.split(b"\n") if line.startswith(b"data:"))
        if not data:
            return
        try:
            payload = json.loads(data)
        except json.JSONDecodeError:
            return
        if not isinstance(payload, dict):
            return
        if payload.get("type") == "message_start":
            message = payload.get("message") or {}
            self.usage = usage_from_api(message.get("usage"), self.usage)
        elif payload.get("type") == "message_delta":
            self.usage = usage_from_api(payload.get("usage"), self.usage)


def create_gateway_app(
    *,
    store: GatewayStore,
    runs: RunStore,
    settings: GatewaySettings,
    api_key: str,
    client: httpx.AsyncClient,
    clock: Clock = _utcnow,
) -> FastAPI:
    """Build the app. ``client`` talks to the Claude API (tests pass one with a mock transport)."""
    app = FastAPI(title="rezerv-agents LLM gateway", docs_url=None, redoc_url=None, openapi_url=None)
    upstream = settings.upstream_url.rstrip("/")

    async def refuse(grant: Grant, reason: str) -> JSONResponse:
        await store.refuse(grant.token_hash, reason)
        _log.warning("gateway refused a call", extra={"run_id": grant.run_id, "reason": reason})
        return api_error(403, "permission_error", reason)

    async def check(request: Request) -> tuple[Grant, bytes, dict[str, Any], str, ModelPrice] | JSONResponse:
        token = _token(request)
        grant = await store.grant(token) if token else None
        if grant is None:
            # 403, not 401: the Claude CLI retries a 401 for minutes, so a stopped run's worker would hang on.
            return api_error(403, "permission_error", "invalid, expired or revoked gateway token")
        if (await runs.kill_switch()).on:
            return await refuse(grant, "kill switch is on: all model calls are stopped")
        try:
            body = await read_body_limited(request, settings.max_request_bytes)
        except BodyTooLargeError:
            return api_error(
                413, "request_too_large", f"request body is over {settings.max_request_bytes} bytes"
            )
        except BadContentLengthError:
            return api_error(400, "invalid_request_error", "malformed Content-Length")
        try:
            payload = json.loads(body)
            if not isinstance(payload, dict):
                raise TypeError("body must be a JSON object")
            model = payload["model"]
            if not isinstance(model, str):
                raise TypeError("model must be a string")
        except (ValueError, KeyError, TypeError) as exc:
            return api_error(400, "invalid_request_error", f"request body must be JSON with a model ({exc})")
        price = price_for(model, settings.prices)
        if price is None:
            return api_error(
                400, "invalid_request_error", f"model {model!r} has no price in the gateway's price table"
            )
        return grant, body, payload, model, price

    async def reserve(
        grant: Grant, body: bytes, payload: dict[str, Any], price: ModelPrice
    ) -> Reservation | JSONResponse:
        max_tokens = payload.get("max_tokens")
        if not isinstance(max_tokens, int) or isinstance(max_tokens, bool) or max_tokens <= 0:
            return api_error(400, "invalid_request_error", "max_tokens must be a positive integer")
        worst_case = worst_case_cost_usd(
            body_bytes=len(body),
            max_tokens=max_tokens,
            price=price,
            bytes_per_token=settings.reserve_bytes_per_token,
        )
        reserved = await store.reserve(grant, amount_usd=worst_case, now=clock(), settings=settings)
        if isinstance(reserved, Refused):
            return await refuse(grant, reserved.reason)
        return reserved

    async def send(request: Request, body: bytes) -> httpx.Response | JSONResponse:
        headers = {k: v for k, v in request.headers.items() if k.lower() in FORWARD_REQUEST_HEADERS}
        headers["x-api-key"] = api_key
        headers["accept-encoding"] = "identity"  # pass bytes through untouched and parse usage from them
        url = upstream + request.url.path + (f"?{request.url.query}" if request.url.query else "")
        try:
            return await client.send(
                client.build_request("POST", url, content=body, headers=headers), stream=True
            )
        except httpx.HTTPError as exc:
            _log.error("gateway could not reach the Claude API", extra={"error": type(exc).__name__})
            return api_error(
                502, "api_error", f"the gateway could not reach the Claude API ({type(exc).__name__})"
            )

    @app.post("/v1/messages")
    async def messages(request: Request) -> Response:
        checked = await check(request)
        if isinstance(checked, JSONResponse):
            return checked
        grant, body, payload, model, price = checked
        reservation = await reserve(grant, body, payload, price)
        if isinstance(reservation, JSONResponse):
            return reservation
        handed_over = False  # once the call is recorded (or a stream takes over), the reservation is settled
        try:
            started = time.monotonic()
            response = await send(request, body)
            if isinstance(response, JSONResponse):
                return response

            async def record(usage: CallUsage) -> None:
                cost = cost_usd(usage, price)
                await store.record_call(
                    grant,
                    model=model,
                    status_code=response.status_code,
                    usage=usage,
                    cost_usd=cost,
                    duration_ms=int((time.monotonic() - started) * 1000),
                    reservation=reservation,
                )
                log = _log.warning if cost > reservation.amount_usd else _log.info
                log(
                    "llm call"
                    if cost <= reservation.amount_usd
                    else "llm call cost more than its reservation",
                    extra={
                        "run_id": grant.run_id,
                        "stage": grant.stage,
                        "model": model,
                        "status": response.status_code,
                        "cost_usd": cost,
                        "reserved_usd": reservation.amount_usd,
                    },
                )

            if not response.headers.get("content-type", "").startswith("text/event-stream"):
                try:
                    content = await response.aread()
                finally:
                    await response.aclose()
                usage = CallUsage()
                if response.is_success:
                    try:
                        data: Any = json.loads(content)
                        usage = usage_from_api(data.get("usage") if isinstance(data, dict) else None)
                    except json.JSONDecodeError:
                        pass
                handed_over = True
                await record(usage)
                return Response(
                    content=content, status_code=response.status_code, headers=_response_headers(response)
                )

            parser = SseUsage()

            async def stream() -> AsyncIterator[bytes]:
                try:
                    async for chunk in response.aiter_bytes():  # identity encoding: the bytes as sent
                        parser.feed(chunk)
                        yield chunk
                finally:
                    await response.aclose()
                    # recorded even if the worker disconnects or the stream breaks: the tokens were billed
                    await asyncio.shield(record(parser.usage))

            handed_over = True
            return StreamingResponse(
                stream(), status_code=response.status_code, headers=_response_headers(response)
            )
        finally:
            if not handed_over:
                await asyncio.shield(store.release(reservation))

    @app.post("/v1/messages/count_tokens")
    async def count_tokens(request: Request) -> Response:
        checked = await check(request)  # free: no budget check, no reservation
        if isinstance(checked, JSONResponse):
            return checked
        body = checked[1]
        response = await send(request, body)
        if isinstance(response, JSONResponse):
            return response
        content = await response.aread()
        await response.aclose()
        return Response(
            content=content, status_code=response.status_code, headers=_response_headers(response)
        )

    @app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
    async def not_found(path: str) -> Response:
        return api_error(404, "not_found_error", f"/{path} is not available through the gateway")

    return app
