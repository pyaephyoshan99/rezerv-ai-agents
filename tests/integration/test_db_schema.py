"""The Alembic schema on real PostgreSQL: matches the models, enforces its invariants."""

from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from rezerv_agents.db.migrate import current_head

pytestmark = pytest.mark.integration


async def _insert_run(engine: AsyncEngine, run_id: str = "R-0001", state: str = "RECEIVED") -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO runs (id, number, repo, task_type, title, task_json, state, reason, created_by) "
                "VALUES (:id, :n, 'repo', 'bug', 't', '{}', :state, '', 'tester')"
            ),
            {"id": run_id, "n": int(run_id[2:]), "state": state},
        )


async def test_migrations_match_models(db: AsyncEngine) -> None:
    from alembic.autogenerate import compare_metadata
    from alembic.migration import MigrationContext

    from rezerv_agents.db.models import Base

    def diff(sync_conn: object) -> list[object]:
        ctx = MigrationContext.configure(sync_conn, opts={"compare_type": True})  # type: ignore[arg-type]
        return list(compare_metadata(ctx, Base.metadata))

    async with db.connect() as conn:
        assert await conn.run_sync(diff) == []
        version = (await conn.execute(text("SELECT version_num FROM alembic_version"))).scalar_one()
    assert version == current_head()


async def test_run_events_are_append_only(db: AsyncEngine) -> None:
    await _insert_run(db)
    async with db.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO run_events (run_id, to_state, actor, reason) "
                "VALUES ('R-0001', 'RECEIVED', 'a', '')"
            )
        )
    for statement in ("UPDATE run_events SET reason = 'edited'", "DELETE FROM run_events"):
        with pytest.raises(DBAPIError, match="append-only"):
            async with db.begin() as conn:
                await conn.execute(text(statement))


async def test_invalid_state_is_rejected(db: AsyncEngine) -> None:
    with pytest.raises(IntegrityError, match="runs_state_valid"):
        await _insert_run(db, state="YOLO")


async def test_only_one_active_job_per_run(db: AsyncEngine) -> None:
    await _insert_run(db)
    insert = text(
        "INSERT INTO jobs (run_id, kind, payload, status, attempts) VALUES ('R-0001', :k, '{}', :s, 0)"
    )
    async with db.begin() as conn:
        await conn.execute(insert, {"k": "intake", "s": "done"})
        await conn.execute(insert, {"k": "plan", "s": "queued"})
    with pytest.raises(IntegrityError, match="jobs_one_active_per_run"):
        async with db.begin() as conn:
            await conn.execute(insert, {"k": "test", "s": "running"})
