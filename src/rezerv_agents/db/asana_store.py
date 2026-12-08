"""Persistence for the Asana integration (M6): the event inbox, the status outbox and Asana settings.

Both queues are claimed with ``FOR UPDATE SKIP LOCKED`` and leased through ``run_after``: a claimed row is not
offered again until its lease ends, so a crashed sender's rows are retried later and never lost.
Outbox rows of one run are sent strictly in ``id`` order: a row is offered only when no earlier row of the
same run is still pending.

Settings rows (table ``settings``):
- ``asana_webhook``: the secret Asana sent in the webhook handshake (signs every delivery);
- ``asana_handshake``: until when a handshake is accepted (opened by ``asana webhook create``);
- ``asana_events``: the Events API sync token (``serve --asana-poll``).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, exists, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.orm import aliased

from rezerv_agents.db.engine import make_sessionmaker
from rezerv_agents.db.models import AsanaInboxRow, AsanaOutboxRow, SettingRow
from rezerv_agents.statemachine import RunState

WEBHOOK_KEY = "asana_webhook"
HANDSHAKE_KEY = "asana_handshake"
EVENTS_KEY = "asana_events"
LEASE_SECONDS = 300
INSERT_CHUNK = 1_000  # rows per INSERT: 5 parameters each, well under the 32,767 limit
MAX_ERROR_CHARS = 2_000


def event_key(event: dict[str, Any]) -> str:
    """Asana events have no ID: the SHA-256 of the canonical JSON identifies a (re)delivered event."""
    return hashlib.sha256(json.dumps(event, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def backoff_seconds(attempts: int) -> float:
    return float(min(5 * 2 ** max(attempts - 1, 0), 600))


@dataclass(frozen=True)
class InboxEvent:
    id: int
    event: dict[str, Any]
    source: str
    attempts: int


@dataclass(frozen=True)
class OutboxItem:
    id: int
    run_id: str
    task_gid: str
    to_state: RunState
    reason: str
    actor: str
    attempts: int


class AsanaStore:
    def __init__(self, engine: AsyncEngine) -> None:
        self._sessions = make_sessionmaker(engine)

    # ------------------------------------------------------------------ settings

    async def _get(self, key: str) -> dict[str, Any] | None:
        async with self._sessions() as session:
            row = await session.get(SettingRow, key)
            return dict(row.value) if row is not None else None

    async def _put(self, key: str, value: dict[str, Any]) -> None:
        async with self._sessions() as session, session.begin():
            await session.execute(
                pg_insert(SettingRow)
                .values(key=key, value=value)
                .on_conflict_do_update(
                    index_elements=[SettingRow.key], set_={"value": value, "updated_at": func.now()}
                )
            )

    async def webhook_secret(self) -> str | None:
        value = await self._get(WEBHOOK_KEY)
        secret = value.get("secret") if value else None
        return secret if isinstance(secret, str) and secret else None

    async def open_handshake(self, seconds: int) -> datetime:
        until = datetime.now(UTC) + timedelta(seconds=seconds)
        await self._put(HANDSHAKE_KEY, {"open_until": until.isoformat()})
        return until

    async def close_handshake(self) -> None:
        async with self._sessions() as session, session.begin():
            row = await session.get(SettingRow, HANDSHAKE_KEY)
            if row is not None:
                await session.delete(row)

    async def accept_handshake(self, secret: str) -> bool:
        """Save the secret of a webhook handshake if one is expected now. One handshake per opening."""
        async with self._sessions() as session, session.begin():
            window = (
                await session.execute(
                    select(SettingRow).where(SettingRow.key == HANDSHAKE_KEY).with_for_update()
                )
            ).scalar_one_or_none()
            if window is None:
                return False
            await session.delete(window)
            try:
                open_until = datetime.fromisoformat(str(window.value.get("open_until")))
            except ValueError:
                return False
            if datetime.now(UTC) > open_until:
                return False
            value = {"secret": secret, "received_at": datetime.now(UTC).isoformat()}
            await session.execute(
                pg_insert(SettingRow)
                .values(key=WEBHOOK_KEY, value=value)
                .on_conflict_do_update(
                    index_elements=[SettingRow.key], set_={"value": value, "updated_at": func.now()}
                )
            )
            return True

    async def forget_webhook_secret(self) -> None:
        async with self._sessions() as session, session.begin():
            row = await session.get(SettingRow, WEBHOOK_KEY)
            if row is not None:
                await session.delete(row)

    async def sync_token(self) -> str | None:
        value = await self._get(EVENTS_KEY)
        sync = value.get("sync") if value else None
        return sync if isinstance(sync, str) and sync else None

    async def save_sync_token(self, sync: str) -> None:
        await self._put(EVENTS_KEY, {"sync": sync})

    # ------------------------------------------------------------------ inbox

    async def add_events(self, events: list[dict[str, Any]], *, source: str) -> int:
        """Store new events (all of them, in one transaction); events seen before are skipped. Returns how
        many were new. Inserted in chunks to stay under the driver's 32,767 parameters per statement."""
        if not events:
            return 0
        rows = [
            {"dedupe_key": event_key(e), "source": source, "event": e, "status": "pending", "outcome": ""}
            for e in events
        ]
        new = 0
        async with self._sessions() as session, session.begin():
            for start in range(0, len(rows), INSERT_CHUNK):
                inserted = (
                    await session.execute(
                        pg_insert(AsanaInboxRow)
                        .values(rows[start : start + INSERT_CHUNK])
                        .on_conflict_do_nothing(index_elements=[AsanaInboxRow.dedupe_key])
                        .returning(AsanaInboxRow.id)
                    )
                ).all()
                new += len(inserted)
        return new

    async def claim_event(self) -> InboxEvent | None:
        async with self._sessions() as session, session.begin():
            event_id = (
                await session.execute(
                    select(AsanaInboxRow.id)
                    .where(AsanaInboxRow.status == "pending", AsanaInboxRow.run_after <= func.now())
                    .order_by(AsanaInboxRow.id)
                    .limit(1)
                    .with_for_update(skip_locked=True)
                )
            ).scalar_one_or_none()
            if event_id is None:
                return None
            row = (
                await session.execute(
                    update(AsanaInboxRow)
                    .where(AsanaInboxRow.id == event_id)
                    .values(
                        attempts=AsanaInboxRow.attempts + 1,
                        run_after=func.now() + timedelta(seconds=LEASE_SECONDS),
                    )
                    .returning(AsanaInboxRow)
                )
            ).scalar_one()
            return InboxEvent(id=row.id, event=row.event, source=row.source, attempts=row.attempts)

    async def finish_event(self, event_id: int, outcome: str) -> None:
        await self._finish(AsanaInboxRow, event_id, status="done", outcome=outcome[:MAX_ERROR_CHARS])

    async def retry_event(self, event_id: int, error: str, *, attempts: int, max_attempts: int) -> None:
        await self._retry(AsanaInboxRow, event_id, error, attempts=attempts, max_attempts=max_attempts)

    async def event_outcomes(self) -> list[tuple[str, str]]:
        """(status, outcome) of every inbox event, oldest first (for tests and diagnostics)."""
        async with self._sessions() as session:
            rows = await session.execute(
                select(AsanaInboxRow.status, AsanaInboxRow.outcome).order_by(AsanaInboxRow.id)
            )
            return [(str(status), str(outcome)) for status, outcome in rows.all()]

    # ------------------------------------------------------------------ outbox

    async def claim_outbox(self) -> OutboxItem | None:
        earlier = aliased(AsanaOutboxRow)
        async with self._sessions() as session, session.begin():
            item_id = (
                await session.execute(
                    select(AsanaOutboxRow.id)
                    .where(
                        AsanaOutboxRow.status == "pending",
                        AsanaOutboxRow.run_after <= func.now(),
                        ~exists().where(
                            and_(
                                earlier.run_id == AsanaOutboxRow.run_id,
                                earlier.status == "pending",
                                earlier.id < AsanaOutboxRow.id,
                            )
                        ),
                    )
                    .order_by(AsanaOutboxRow.id)
                    .limit(1)
                    .with_for_update(skip_locked=True)
                )
            ).scalar_one_or_none()
            if item_id is None:
                return None
            row = (
                await session.execute(
                    update(AsanaOutboxRow)
                    .where(AsanaOutboxRow.id == item_id)
                    .values(
                        attempts=AsanaOutboxRow.attempts + 1,
                        run_after=func.now() + timedelta(seconds=LEASE_SECONDS),
                    )
                    .returning(AsanaOutboxRow)
                )
            ).scalar_one()
            return OutboxItem(
                id=row.id,
                run_id=row.run_id,
                task_gid=row.task_gid,
                to_state=RunState(row.to_state),
                reason=row.reason,
                actor=row.actor,
                attempts=row.attempts,
            )

    async def finish_outbox(self, item_id: int) -> None:
        await self._finish(AsanaOutboxRow, item_id, status="done")

    async def retry_outbox(self, item_id: int, error: str, *, attempts: int, max_attempts: int) -> None:
        await self._retry(AsanaOutboxRow, item_id, error, attempts=attempts, max_attempts=max_attempts)

    async def outbox(self, run_id: str | None = None) -> list[dict[str, Any]]:
        async with self._sessions() as session:
            query = select(AsanaOutboxRow).order_by(AsanaOutboxRow.id)
            if run_id is not None:
                query = query.where(AsanaOutboxRow.run_id == run_id)
            return [
                {
                    "id": r.id,
                    "run_id": r.run_id,
                    "to_state": r.to_state,
                    "status": r.status,
                    "attempts": r.attempts,
                    "last_error": r.last_error,
                }
                for r in (await session.execute(query)).scalars()
            ]

    # ------------------------------------------------------------------ helpers

    async def _finish(
        self,
        table: type[AsanaInboxRow] | type[AsanaOutboxRow],
        row_id: int,
        *,
        status: str,
        outcome: str = "",
    ) -> None:
        values: dict[str, Any] = {"status": status}
        if table is AsanaInboxRow:
            values |= {"outcome": outcome, "processed_at": func.now()}
        else:
            values |= {"sent_at": func.now()}
        async with self._sessions() as session, session.begin():
            await session.execute(update(table).where(table.id == row_id).values(**values))

    async def _retry(
        self,
        table: type[AsanaInboxRow] | type[AsanaOutboxRow],
        row_id: int,
        error: str,
        *,
        attempts: int,
        max_attempts: int,
    ) -> None:
        """Try again later, or give up (status ``failed``) after ``max_attempts``."""
        values: dict[str, Any] = {"last_error": error[:MAX_ERROR_CHARS]}
        if attempts >= max_attempts:
            values["status"] = "failed"
            if table is AsanaInboxRow:
                values |= {"outcome": f"failed: {error[:500]}", "processed_at": func.now()}
        else:
            values["run_after"] = func.now() + timedelta(seconds=backoff_seconds(attempts))
        async with self._sessions() as session, session.begin():
            await session.execute(update(table).where(table.id == row_id).values(**values))
