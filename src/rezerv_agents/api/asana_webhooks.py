"""Asana webhook endpoint (BUILD_SPEC.md section 8.1).

- **Handshake.** Asana's first request carries ``X-Hook-Secret``; answering 200 with the same header confirms
  the webhook, and the secret then signs every delivery. A handshake is accepted only while one is expected
  (``rezerv-agents asana webhook create`` opens a short window), so nobody else can register a secret.
- **Deliveries.** ``X-Hook-Signature`` must be the HMAC-SHA256 of the body with that secret (otherwise 401).
  An empty ``events`` list is a heartbeat. Events are stored in ``asana_inbox`` and processed afterwards,
  because Asana expects an answer within seconds. A repeated event is stored once.

Nothing from the body is trusted: the processor re-reads tasks and comments from the API.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from rezerv_agents.db.asana_store import AsanaStore
from rezerv_agents.integrations.asana import verify_signature
from rezerv_agents.logs import get_logger

MAX_BODY_BYTES = 5 * 1024 * 1024
SOURCE = "webhook"
_SECRET = re.compile(r"\A[\x21-\x7e]{8,512}\Z")  # printable ASCII, no spaces: safe to echo as a header

_log = get_logger(__name__)


@dataclass(frozen=True)
class AsanaResponse:
    status: int
    outcome: str
    headers: dict[str, str] = field(default_factory=dict)

    def body(self) -> dict[str, str]:
        return {"outcome": self.outcome}


class AsanaWebhooks:
    def __init__(self, *, store: AsanaStore) -> None:
        self._store = store

    async def handle(self, *, hook_secret: str | None, signature: str | None, body: bytes) -> AsanaResponse:
        if len(body) > MAX_BODY_BYTES:
            return AsanaResponse(413, "payload too large")
        if hook_secret is not None:
            return await self._handshake(hook_secret)
        secret = await self._store.webhook_secret()
        if not verify_signature(secret, body, signature):
            _log.warning("asana webhook with a bad or missing signature")
            return AsanaResponse(401, "invalid signature")
        try:
            payload = json.loads(body)
        except ValueError:
            return AsanaResponse(400, "body is not JSON")
        events = payload.get("events") if isinstance(payload, dict) else None
        if not isinstance(events, list):
            return AsanaResponse(400, "body has no events list")
        if not events:
            return AsanaResponse(200, "heartbeat")
        # Every event is kept (the body size is already capped); entries that are not objects are counted.
        valid = [e for e in events if isinstance(e, dict)]
        new = await self._store.add_events(valid, source=SOURCE)
        invalid = len(events) - len(valid)
        log = _log.warning if invalid else _log.info
        log("asana events stored", extra={"received": len(events), "new": new, "invalid": invalid})
        return AsanaResponse(200, f"stored {new} new event(s)")

    async def _handshake(self, secret: str) -> AsanaResponse:
        if not _SECRET.match(secret):
            return AsanaResponse(400, "malformed X-Hook-Secret")
        if not await self._store.accept_handshake(secret):
            _log.warning("asana webhook handshake refused: none expected")
            return AsanaResponse(403, "no webhook handshake expected now")
        _log.info("asana webhook handshake accepted")
        return AsanaResponse(200, "handshake accepted", headers={"X-Hook-Secret": secret})
