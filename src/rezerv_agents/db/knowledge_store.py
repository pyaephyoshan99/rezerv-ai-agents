"""``folder_summaries`` (M9): the cache behind ``knowledge/summaries.py``."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from sqlalchemy import select, tuple_
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncEngine

from rezerv_agents.db.engine import make_sessionmaker
from rezerv_agents.db.models import FolderSummaryRow

FolderKey = tuple[str, str]  # (folder, content hash)


class FolderSummaryStore:
    def __init__(self, engine: AsyncEngine) -> None:
        self._sessions = make_sessionmaker(engine)

    async def cached_summaries(self, repo: str, keys: Sequence[FolderKey]) -> dict[FolderKey, str]:
        if not keys:
            return {}
        async with self._sessions() as session:
            rows = (
                await session.execute(
                    select(
                        FolderSummaryRow.folder, FolderSummaryRow.content_hash, FolderSummaryRow.summary
                    ).where(
                        FolderSummaryRow.repo == repo,
                        tuple_(FolderSummaryRow.folder, FolderSummaryRow.content_hash).in_(list(keys)),
                    )
                )
            ).all()
        return {(folder, content_hash): summary for folder, content_hash, summary in rows}

    async def save_summaries(self, repo: str, summaries: Mapping[FolderKey, str], model: str) -> None:
        if not summaries:
            return
        values = [
            {"repo": repo, "folder": folder, "content_hash": content_hash, "summary": summary, "model": model}
            for (folder, content_hash), summary in summaries.items()
        ]
        async with self._sessions() as session, session.begin():
            await session.execute(
                pg_insert(FolderSummaryRow)
                .values(values)
                .on_conflict_do_nothing(constraint="folder_summaries_unique")
            )
