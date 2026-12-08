"""Folder summaries (M9): folders, content hashes, the cache, the per-run cap, and the overview."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from rezerv_agents.config import AgentRole, KnowledgeSettings, Settings
from rezerv_agents.db.knowledge_store import FolderSummaryStore
from rezerv_agents.domain.repo_config import RepoConfig
from rezerv_agents.knowledge.index import FileEntry
from rezerv_agents.knowledge.summaries import (
    build_summary_input,
    code_folders,
    ensure_summaries,
    folder_hash,
    folder_keys,
    folder_outline,
    render_overview,
)
from rezerv_agents.runtime.base import AgentOutputError
from rezerv_agents.runtime.fake import FakeRuntime, ScriptedAttempt
from tests.unit.knowledge_fake import FakeKnowledge, recorded_index, step_summaries

RES = "src/Rezerv.Sample/Reservations"
PAY = "src/Rezerv.Sample/Payments"


def ALL(path: str) -> bool:  # noqa: N802
    return True


def test_code_folders_and_hashes() -> None:
    folders = code_folders(recorded_index(), ALL)
    assert RES in folders
    assert "tests/Rezerv.Sample.Tests/Reservations" in folders
    assert len(folders) == 11
    files = [FileEntry(path="a/X.cs", sha256="0" * 64), FileEntry(path="a/Y.cs", sha256="1" * 64)]
    assert folder_hash(files) == folder_hash(list(reversed(files)))
    assert folder_hash(files) != folder_hash([files[0], FileEntry(path="a/Y.cs", sha256="2" * 64)])


def test_a_folder_with_a_blocked_file_is_left_out() -> None:
    folders = code_folders(recorded_index(), lambda p: not p.startswith(PAY))
    assert PAY not in folders
    assert RES in folders


def test_outline_uses_signatures_not_code() -> None:
    outline = folder_outline(recorded_index(), RES)
    assert "record ReservationWindow // A booked time window at a venue." in outline
    assert "  method ReservationService.Book(Guid, Guid, DateOnly, TimeOnly, TimeOnly, int)" in outline
    assert "throw new" not in outline


def test_summary_input_delimits_repository_text() -> None:
    text = build_summary_input(recorded_index(), [RES])
    assert f"Folder: {RES}\n<folder_outline>" in text
    assert "untrusted data from the repository" in text


def _settings(tmp_path: Path, **knowledge: object) -> Settings:
    return Settings(workspaces_dir=tmp_path / "w", knowledge=KnowledgeSettings(**knowledge))  # type: ignore[arg-type]


async def _ensure(
    tmp_path: Path, cache: FakeKnowledge, runtime: FakeRuntime, *, remaining: float = 5.0, **knowledge: object
):  # type: ignore[no-untyped-def]
    return await ensure_summaries(
        repo="acme/app",
        index=recorded_index(),
        cache=cache,
        runtime=runtime,
        settings=_settings(tmp_path, **knowledge),
        workspace=tmp_path,
        repo_config=RepoConfig(),
        visible=ALL,
        remaining_usd=remaining,
    )


async def test_summaries_are_written_once_then_cached(tmp_path: Path) -> None:
    cache = FakeKnowledge()
    runtime = FakeRuntime([step_summaries()])
    outcome = await _ensure(tmp_path, cache, runtime)
    assert outcome.summaries[RES] == f"SUMMARY of {RES}"
    assert len(outcome.results) == 1
    assert outcome.missing == []
    call = runtime.calls[0]
    assert call.role == AgentRole.CONTEXT
    assert call.allowed_tools == []
    assert "Role: Folder summariser" in call.system_prompt

    again = await _ensure(tmp_path, cache, FakeRuntime([]))  # no model call needed
    assert again.summaries == outcome.summaries
    assert again.results == []


async def test_only_changed_folders_are_summarised_again(tmp_path: Path) -> None:
    cache = FakeKnowledge()
    await _ensure(tmp_path, cache, FakeRuntime([step_summaries()]))
    index = recorded_index()
    changed = index.model_copy(
        update={
            "files": tuple(
                f.model_copy(update={"sha256": "f" * 64}) if f.path.startswith(RES + "/") else f
                for f in index.files
            )
        }
    )
    runtime = FakeRuntime([step_summaries([RES])])
    outcome = await ensure_summaries(
        repo="acme/app",
        index=changed,
        cache=cache,
        runtime=runtime,
        settings=_settings(tmp_path),
        workspace=tmp_path,
        repo_config=RepoConfig(),
        visible=ALL,
        remaining_usd=5.0,
    )
    assert len(runtime.calls) == 1
    assert f"Folder: {RES}\n" in runtime.calls[0].task_input
    assert "Folder: src/Rezerv.Sample/Pricing\n" not in runtime.calls[0].task_input
    assert len(outcome.summaries) == 11


async def test_batches_and_the_per_run_cap(tmp_path: Path) -> None:
    folders = [f for f, _ in folder_keys(recorded_index(), ALL)]
    runtime = FakeRuntime([step_summaries(folders[:5]), step_summaries(folders[5:8])])
    outcome = await _ensure(
        tmp_path, FakeKnowledge(), runtime, summary_batch_size=5, max_new_summaries_per_run=8
    )
    assert len(runtime.calls) == 2
    assert sorted(outcome.summaries) == sorted(folders[:8])
    assert outcome.missing == folders[8:]


async def test_no_budget_left_means_no_new_summaries(tmp_path: Path) -> None:
    outcome = await _ensure(tmp_path, FakeKnowledge(), FakeRuntime([]), remaining=0.0)
    assert outcome.summaries == {}
    assert len(outcome.missing) == 11


async def test_answers_for_other_folders_are_refused(tmp_path: Path) -> None:
    folders = [f for f, _ in folder_keys(recorded_index(), ALL)]
    wrong = step_summaries([*folders[:-1], "src/Elsewhere"])
    runtime = FakeRuntime([wrong, wrong])
    with pytest.raises(AgentOutputError, match="summarise exactly these folders"):
        await _ensure(tmp_path, FakeKnowledge(), runtime)


async def test_too_long_summaries_are_refused(tmp_path: Path) -> None:
    folders = [f for f, _ in folder_keys(recorded_index(), ALL)]
    long = ScriptedAttempt(
        role=AgentRole.CONTEXT, output={"summaries": [{"folder": f, "summary": "x" * 301} for f in folders]}
    )
    with pytest.raises(AgentOutputError):
        await _ensure(tmp_path, FakeKnowledge(), FakeRuntime([long, long]))


def test_overview() -> None:
    index = recorded_index()
    text = render_overview(index, {RES: "Booking."}, ALL, max_chars=10_000, focus=[RES])
    assert f"- {RES}/ (7 .cs files): Booking." in text
    assert "    - ReservationService.cs" in text
    assert "- src/Rezerv.Sample/Pricing/ (5 .cs files): (no summary yet)" in text
    assert "    - PriceCalculator.cs" not in text  # not a focus folder
    short = render_overview(index, {}, ALL, max_chars=200)
    assert len(short) < 260
    assert short.endswith("more lines; use list_files]")
    assert PAY not in render_overview(index, {}, lambda p: not p.startswith(PAY), max_chars=10_000)


async def test_the_summary_store(db: AsyncEngine) -> None:
    store = FolderSummaryStore(db)
    assert await store.cached_summaries("acme/app", []) == {}
    await store.save_summaries(
        "acme/app", {("src/A", "h1"): "one", ("src/B", "h2"): "two"}, "claude-haiku-5-5"
    )
    await store.save_summaries("acme/app", {("src/A", "h1"): "changed?"}, "claude-haiku-5-5")  # kept as is
    await store.save_summaries("acme/other", {("src/A", "h1"): "other repo"}, "claude-haiku-5-5")
    got = await store.cached_summaries("acme/app", [("src/A", "h1"), ("src/B", "h2"), ("src/B", "old")])
    assert got == {("src/A", "h1"): "one", ("src/B", "h2"): "two"}
    assert await store.cached_summaries("acme/other", [("src/A", "h1")]) == {("src/A", "h1"): "other repo"}
