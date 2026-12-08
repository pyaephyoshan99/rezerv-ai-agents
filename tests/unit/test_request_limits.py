"""H1 (review P1): request bodies are capped while they are read, not after.

A client can leave out ``Content-Length`` (chunked upload) or declare a small one. The webhook endpoints and
the LLM gateway must stop reading at the limit and answer 413 without buffering the rest.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from rezerv_agents.api import asana_webhooks, github_webhooks
from rezerv_agents.api.app import ASANA_WEBHOOK_PATH, GITHUB_WEBHOOK_PATH, create_api_app
from rezerv_agents.api.limits import BadContentLengthError, BodyTooLargeError, read_body_limited
from rezerv_agents.config import GatewaySettings
from rezerv_agents.db.store import RunStore
from rezerv_agents.gateway.app import create_gateway_app
from rezerv_agents.gateway.store import GatewayStore
from tests.unit.test_gateway import NOW, REAL_KEY, Upstream
from tests.unit.test_pipeline import TASK

LIMIT = 5 * 1024 * 1024
CHUNK = 256 * 1024


@dataclass
class Source:
    """An upload that counts how much of it the server actually pulled."""

    total: int
    pulled: int = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        while self.pulled < self.total:
            size = min(CHUNK, self.total - self.pulled)
            self.pulled += size
            yield b" " * size


@dataclass
class Recorder:
    """Stands in for GitHubWebhooks / AsanaWebhooks: records the body it was handed."""

    bodies: list[bytes] = field(default_factory=list)

    async def handle(self, **kwargs: Any) -> Any:
        self.bodies.append(kwargs["body"])

        class Result:
            status = 200
            headers: dict[str, str] = {}  # noqa: RUF012

            def body(self) -> dict[str, str]:
                return {"outcome": "ok"}

        return Result()


@pytest.fixture
async def api() -> AsyncIterator[tuple[httpx.AsyncClient, Recorder, Recorder]]:
    github, asana = Recorder(), Recorder()
    app = create_api_app(github=github, asana=asana)  # type: ignore[arg-type]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield client, github, asana


PATHS = [
    (GITHUB_WEBHOOK_PATH, github_webhooks.MAX_BODY_BYTES),
    (ASANA_WEBHOOK_PATH, asana_webhooks.MAX_BODY_BYTES),
]


@pytest.mark.parametrize(("path", "limit"), PATHS)
async def test_a_chunked_upload_without_length_stops_at_the_limit(
    api: tuple[httpx.AsyncClient, Recorder, Recorder], path: str, limit: int
) -> None:
    client, github, asana = api
    source = Source(total=50 * 1024 * 1024)
    response = await client.post(path, content=source)
    assert response.status_code == 413
    assert source.pulled <= limit + CHUNK  # stopped reading; did not take all 50 MB
    assert github.bodies == asana.bodies == []


@pytest.mark.parametrize(("path", "limit"), PATHS)
async def test_a_false_small_length_does_not_help(
    api: tuple[httpx.AsyncClient, Recorder, Recorder], path: str, limit: int
) -> None:
    client, github, asana = api
    source = Source(total=limit + 1)
    response = await client.post(path, content=source, headers={"Content-Length": "10"})
    assert response.status_code == 413
    assert github.bodies == asana.bodies == []


@pytest.mark.parametrize(("path", "limit"), PATHS)
async def test_a_body_at_the_limit_is_accepted(
    api: tuple[httpx.AsyncClient, Recorder, Recorder], path: str, limit: int
) -> None:
    client, github, asana = api
    response = await client.post(path, content=Source(total=limit))
    assert response.status_code == 200
    assert len((github.bodies + asana.bodies)[0]) == limit


@pytest.mark.parametrize("length", ["-1", "abc", "1e3", "5, 5", " "])
async def test_a_malformed_length_is_refused(
    api: tuple[httpx.AsyncClient, Recorder, Recorder], length: str
) -> None:
    client, github, _ = api
    response = await client.post(GITHUB_WEBHOOK_PATH, content=b"{}", headers={"Content-Length": length})
    assert response.status_code == 400
    assert github.bodies == []


async def test_a_declared_oversize_is_refused_before_reading(
    api: tuple[httpx.AsyncClient, Recorder, Recorder],
) -> None:
    client, github, _ = api
    source = Source(total=LIMIT + 1)
    response = await client.post(
        GITHUB_WEBHOOK_PATH, content=source, headers={"Content-Length": str(LIMIT + 1)}
    )
    assert response.status_code == 413
    assert source.pulled <= CHUNK
    assert github.bodies == []


async def test_read_body_limited_errors() -> None:
    from starlette.requests import Request

    def request(chunks: list[bytes], headers: list[tuple[bytes, bytes]]) -> Request:
        messages = [
            {"type": "http.request", "body": c, "more_body": i < len(chunks) - 1}
            for i, c in enumerate(chunks)
        ]

        async def receive() -> dict[str, Any]:
            return messages.pop(0)

        return Request({"type": "http", "method": "POST", "headers": headers}, receive)

    assert await read_body_limited(request([b"ab", b"cd"], []), 4) == b"abcd"
    with pytest.raises(BodyTooLargeError):
        await read_body_limited(request([b"ab", b"cde"], []), 4)
    with pytest.raises(BadContentLengthError):
        await read_body_limited(request([b"ab"], [(b"content-length", b"-2")]), 4)


# ---------------------------------------------------------------- the gateway


@pytest.fixture
async def gateway(db: AsyncEngine) -> AsyncIterator[tuple[httpx.AsyncClient, Upstream, str]]:
    runs = RunStore(db)
    store = GatewayStore(db)
    run = await runs.create_run(task=TASK, repo="/r", created_by="t")
    token = await store.issue(run_id=run.id, job_id=None, stage="planning", run_limit_usd=8.0)
    upstream = Upstream()
    upstream_client = httpx.AsyncClient(transport=httpx.MockTransport(upstream.handler))
    app = create_gateway_app(
        store=store,
        runs=runs,
        settings=GatewaySettings(upstream_url="https://api.example.invalid", max_request_bytes=1_000_000),
        api_key=REAL_KEY,
        client=upstream_client,
        clock=lambda: NOW,
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gw") as client:
        yield client, upstream, token
    await upstream_client.aclose()


async def test_the_gateway_caps_request_bodies(gateway: tuple[httpx.AsyncClient, Upstream, str]) -> None:
    client, upstream, token = gateway
    source = Source(total=20 * 1024 * 1024)
    headers = {"x-api-key": token, "anthropic-version": "2023-06-01"}
    response = await client.post("/v1/messages", content=source, headers=headers)
    assert response.status_code == 413
    assert response.json()["error"]["type"] == "request_too_large"
    assert source.pulled <= 1_000_000 + CHUNK
    assert upstream.requests == []


def test_the_gateway_default_matches_the_api_limit() -> None:
    assert GatewaySettings().max_request_bytes == 32 * 1024 * 1024
