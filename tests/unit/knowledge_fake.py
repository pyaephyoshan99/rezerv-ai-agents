"""Test helpers for the knowledge layer (M9): a recorded symbol index and an in-memory knowledge base.

``RECORDED_INDEX`` is the real Roslyn indexer's output for ``tests/fixtures/sample-dotnet-repo``
(``tests/integration/test_roslyn_indexer.py`` checks it is still up to date).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from rezerv_agents.config import AgentRole
from rezerv_agents.knowledge.index import KnowledgeError, SymbolIndex, read_index
from rezerv_agents.knowledge.summaries import FolderKey
from rezerv_agents.runtime.fake import ScriptedAttempt, ScriptedToolCall

RECORDED_INDEX = Path(__file__).resolve().parents[1] / "fixtures" / "knowledge" / "sample-index.json"

SERVICE = "src/Rezerv.Sample/Reservations/ReservationService.cs"
WINDOW = "src/Rezerv.Sample/Reservations/ReservationWindow.cs"
WINDOW_TESTS = "tests/Rezerv.Sample.Tests/Reservations/ReservationWindowTests.cs"
DEPOSITS = "src/Rezerv.Sample/Payments/DepositPolicy.cs"


def recorded_index() -> SymbolIndex:
    return read_index(RECORDED_INDEX)


class FakeKnowledge:
    """``KnowledgeBase`` with the recorded index and summaries in a dict."""

    def __init__(self, index_file: Path = RECORDED_INDEX, *, error: str | None = None) -> None:
        self.index_file_path = index_file
        self.error = error
        self.summaries: dict[tuple[str, FolderKey], str] = {}
        self.index_calls: list[tuple[str, Path, str]] = []

    async def index_file(self, *, repo: str, root: Path, sha: str) -> Path:
        self.index_calls.append((repo, root, sha))
        if self.error is not None:
            raise KnowledgeError(self.error)
        return self.index_file_path

    async def cached_summaries(self, repo: str, keys: Sequence[FolderKey]) -> dict[FolderKey, str]:
        return {key: self.summaries[(repo, key)] for key in keys if (repo, key) in self.summaries}

    async def save_summaries(self, repo: str, summaries: Mapping[FolderKey, str], model: str) -> None:
        for key, summary in summaries.items():
            self.summaries[(repo, key)] = summary


def code_folders_of_fixture() -> list[str]:
    from rezerv_agents.knowledge.summaries import code_folders

    return list(code_folders(recorded_index(), lambda p: True))


def step_summaries(folders: Sequence[str] | None = None, cost: float = 0.01) -> ScriptedAttempt:
    """One folder-summary call (role context) answering for ``folders`` (default: every fixture folder)."""
    wanted = list(folders) if folders is not None else code_folders_of_fixture()
    return ScriptedAttempt(
        role=AgentRole.CONTEXT,
        output={"summaries": [{"folder": f, "summary": f"SUMMARY of {f}"} for f in wanted]},
        cost_usd=cost,
    )


def context_output(*files: str, notes: str = "CONTEXT-NOTES") -> dict[str, Any]:
    paths = files or (SERVICE, WINDOW, WINDOW_TESTS)
    return {
        "relevant_files": [{"path": p, "why": f"WHY {p.rsplit('/', 1)[-1]}"} for p in paths],
        "symbols": [{"name": "ReservationWindow.FromLocalTimes", "path": WINDOW, "line": 28}],
        "rules": [],
        "similar_past_runs": [],
        "notes": notes,
    }


def step_context(*files: str, cost: float = 0.02, lookups: bool = True) -> ScriptedAttempt:
    calls = (
        [
            ScriptedToolCall(tool="find_symbol", args={"query": "FromLocalTimes"}),
            ScriptedToolCall(tool="show_symbol", args={"name": "ReservationWindow.FromLocalTimes"}),
        ]
        if lookups
        else []
    )
    return ScriptedAttempt(
        role=AgentRole.CONTEXT, tool_calls=calls, output=context_output(*files), cost_usd=cost
    )
