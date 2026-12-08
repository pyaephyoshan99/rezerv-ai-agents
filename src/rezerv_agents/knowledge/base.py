"""What the pipeline needs from the knowledge layer (M9), as one injectable dependency.

``Knowledge`` is the real one: the Roslyn indexer plus the ``folder_summaries`` table. Tests pass a fake with
a recorded index. ``Services.knowledge = None`` turns the context stage off (runs go from intake to planning).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Protocol

from rezerv_agents.db.knowledge_store import FolderKey, FolderSummaryStore
from rezerv_agents.knowledge.indexer import RoslynIndexer


class KnowledgeBase(Protocol):
    async def index_file(self, *, repo: str, root: Path, sha: str) -> Path:
        """The symbol index for ``repo`` at ``sha``, whose files are checked out in ``root``."""
        ...

    async def cached_summaries(self, repo: str, keys: Sequence[FolderKey]) -> dict[FolderKey, str]: ...

    async def save_summaries(self, repo: str, summaries: Mapping[FolderKey, str], model: str) -> None: ...


class Knowledge:
    def __init__(self, indexer: RoslynIndexer, summaries: FolderSummaryStore) -> None:
        self._indexer = indexer
        self._summaries = summaries

    async def index_file(self, *, repo: str, root: Path, sha: str) -> Path:
        return await self._indexer.index(repo=repo, root=root, sha=sha)

    async def cached_summaries(self, repo: str, keys: Sequence[FolderKey]) -> dict[FolderKey, str]:
        return await self._summaries.cached_summaries(repo, keys)

    async def save_summaries(self, repo: str, summaries: Mapping[FolderKey, str], model: str) -> None:
        await self._summaries.save_summaries(repo, summaries, model)
