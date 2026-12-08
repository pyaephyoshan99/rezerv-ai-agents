"""Asana webhook endpoint through the FastAPI app: the guarded handshake, signatures (including refusals),
heartbeats, storing events once, and size/shape checks (BUILD_SPEC.md section 8.1)."""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from rezerv_agents.api.app import ASANA_WEBHOOK_PATH, GITHUB_WEBHOOK_PATH, create_api_app
from rezerv_agents.api.asana_webhooks import MAX_BODY_BYTES, AsanaWebhooks
from rezerv_agents.db.asana_store import AsanaStore, event_key
from tests.unit.asana_fake import fixture, task_event

SECRET = "f3a9c2d4e5b60718293a4b5c6d7e8f90"  # noqa: S105 - fake, shaped like Asana's


def sign(body: bytes, secret: str = SECRET) -> str:
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


class Rig:
    def __init__(self, db: AsyncEngine) -> None:
        self.engine = db
        self.store = AsanaStore(db)
        app = create_api_app(github=None, asana=AsanaWebhooks(store=self.store))
        self.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")

    async def handshake(self, secret: str = SECRET) -> httpx.Response:
        return await self.http.post(ASANA_WEBHOOK_PATH, headers={"X-Hook-Secret": secret})

    async def deliver(
        self, events: list[Any], *, signature: str | None = None, raw: bytes | None = None
    ) -> httpx.Response:
        body = raw if raw is not None else json.dumps({"events": events}).encode()
        headers = {"content-type": "application/json"}
        sig = signature if signature is not None else sign(body)
        if sig:
            headers["X-Hook-Signature"] = sig
        return await self.http.post(ASANA_WEBHOOK_PATH, content=body, headers=headers)

    async def inbox(self) -> list[dict[str, Any]]:
        async with self.engine.connect() as conn:
            rows = await conn.execute(text("SELECT source, event, status FROM asana_inbox ORDER BY id"))
            return [dict(r._mapping) for r in rows]


@pytest.fixture
async def rig(db: AsyncEngine) -> Rig:
    return Rig(db)


# ---------------------------------------------------------------- handshake


async def test_handshake_is_refused_when_none_is_expected(rig: Rig) -> None:
    response = await rig.handshake()
    assert response.status_code == 403
    assert "x-hook-secret" not in response.headers
    assert await rig.store.webhook_secret() is None


async def test_handshake_in_the_window_is_echoed_and_saved_once(rig: Rig) -> None:
    await rig.store.open_handshake(60)
    response = await rig.handshake()
    assert response.status_code == 200
    assert response.headers["x-hook-secret"] == SECRET
    assert await rig.store.webhook_secret() == SECRET

    # The window is used up: a second handshake (someone else's) cannot replace the secret.
    again = await rig.handshake("attacker-secret-0000000000")
    assert again.status_code == 403
    assert await rig.store.webhook_secret() == SECRET


async def test_expired_handshake_window_is_refused(rig: Rig) -> None:
    await rig.store.open_handshake(60)
    async with rig.engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE settings SET value = jsonb_build_object('open_until', '2020-01-01T00:00:00+00:00') "
                "WHERE key = 'asana_handshake'"
            )
        )
    assert (await rig.handshake()).status_code == 403
    assert await rig.store.webhook_secret() is None


@pytest.mark.parametrize("bad", ["short", "has space in it 123", "line\nbreak-0000000", "é" * 20])
async def test_malformed_handshake_secret_is_refused(rig: Rig, bad: str) -> None:
    await rig.store.open_handshake(60)
    handler = AsanaWebhooks(store=rig.store)
    result = await handler.handle(hook_secret=bad, signature=None, body=b"")
    assert result.status == 400
    assert await rig.store.webhook_secret() is None


async def test_closed_window_refuses(rig: Rig) -> None:
    await rig.store.open_handshake(60)
    await rig.store.close_handshake()
    assert (await rig.handshake()).status_code == 403


# ---------------------------------------------------------------- deliveries


async def test_delivery_needs_a_known_secret(rig: Rig) -> None:
    response = await rig.deliver([task_event()])
    assert response.status_code == 401  # no handshake happened: nothing can be verified
    assert await rig.inbox() == []


async def test_bad_or_missing_signature_is_refused(rig: Rig) -> None:
    await rig.store.open_handshake(60)
    await rig.handshake()
    assert (await rig.deliver([task_event()], signature=sign(b"other"))).status_code == 401
    assert (await rig.deliver([task_event()], signature=sign(b"x", "wrong-secret-000"))).status_code == 401
    assert (await rig.deliver([task_event()], signature="")).status_code == 401
    assert await rig.inbox() == []


async def test_heartbeat(rig: Rig) -> None:
    await rig.store.open_handshake(60)
    await rig.handshake()
    response = await rig.deliver([])
    assert response.status_code == 200
    assert response.json() == {"outcome": "heartbeat"}


async def test_events_are_stored_once(rig: Rig) -> None:
    await rig.store.open_handshake(60)
    await rig.handshake()
    events = [task_event(), fixture("event.comment_added"), "not an object"]
    first = await rig.deliver(events)
    assert first.status_code == 200
    assert first.json() == {"outcome": "stored 2 new event(s)"}
    again = await rig.deliver(events[:2])  # Asana retried the same delivery
    assert again.json() == {"outcome": "stored 0 new event(s)"}
    inbox = await rig.inbox()
    assert [(r["source"], r["status"]) for r in inbox] == [("webhook", "pending"), ("webhook", "pending")]
    assert inbox[0]["event"] == task_event()


async def test_every_event_in_a_large_delivery_is_stored(rig: Rig) -> None:
    # Asana can batch many events; none may be dropped, and the inserts must stay under the driver's
    # parameter limit (review P2: events past the first 1,000 used to be silently lost)
    await rig.store.open_handshake(60)
    await rig.handshake()
    events = [task_event(task=str(9_000_000 + i)) for i in range(8_000)]
    response = await rig.deliver(events)
    assert response.status_code == 200
    assert response.json() == {"outcome": "stored 8000 new event(s)"}
    assert len(await rig.inbox()) == 8_000


async def test_invalid_entries_are_logged(rig: Rig, caplog: pytest.LogCaptureFixture) -> None:
    await rig.store.open_handshake(60)
    await rig.handshake()
    response = await rig.deliver([task_event(), "not an object", 7, None])
    assert response.json() == {"outcome": "stored 1 new event(s)"}
    (record,) = [r for r in caplog.records if r.getMessage() == "asana events stored"]
    assert (record.received, record.new, record.invalid) == (4, 1, 3)  # type: ignore[attr-defined]


async def test_event_key_ignores_key_order() -> None:
    event = task_event()
    reordered = dict(reversed(list(event.items())))
    assert event_key(event) == event_key(reordered)
    assert event_key(event) != event_key(task_event(user="2002"))


@pytest.mark.parametrize(
    ("raw", "outcome"),
    [
        (b"not json", "body is not JSON"),
        (b"[1, 2]", "body has no events list"),
        (b'{"x": 1}', "body has no events list"),
    ],
)
async def test_bad_bodies(rig: Rig, raw: bytes, outcome: str) -> None:
    await rig.store.open_handshake(60)
    await rig.handshake()
    response = await rig.deliver([], raw=raw)
    assert response.status_code == 400
    assert response.json() == {"outcome": outcome}


async def test_too_large(rig: Rig) -> None:
    handler = AsanaWebhooks(store=rig.store)
    result = await handler.handle(hook_secret=None, signature="x", body=b"x" * (MAX_BODY_BYTES + 1))
    assert result.status == 413


async def test_routes_when_not_configured() -> None:
    app = create_api_app(github=None, asana=None)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        assert (await http.post(ASANA_WEBHOOK_PATH, content=b"{}")).status_code == 404
        assert (await http.post(GITHUB_WEBHOOK_PATH, content=b"{}")).status_code == 404
        assert (await http.get("/healthz")).json() == {"status": "ok"}
