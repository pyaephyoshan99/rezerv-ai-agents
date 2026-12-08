"""The real Roslyn indexer (M9) on the sample repo, and a pipeline run with the real knowledge layer.

Skipped when the .NET SDK is not installed. Agents are FakeRuntime (no model).
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from rezerv_agents.config import AgentRole, CommandSettings, KnowledgeSettings
from rezerv_agents.db.knowledge_store import FolderSummaryStore
from rezerv_agents.db.store import RunStore
from rezerv_agents.jobs import Approval, JobRunner
from rezerv_agents.knowledge.base import Knowledge
from rezerv_agents.knowledge.index import read_index
from rezerv_agents.knowledge.indexer import RoslynIndexer
from rezerv_agents.pipeline import Services
from rezerv_agents.runtime.fake import FakeRuntime
from tests.conftest import _git
from tests.unit.knowledge_fake import recorded_index, step_context, step_summaries
from tests.unit.test_pipeline import (
    BASELINE,
    TASK,
    ScriptedApprover,
    ScriptedChecks,
    settings_for,
    step_planner,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(shutil.which("dotnet") is None, reason=".NET SDK not installed"),
]


@pytest.fixture(scope="module")
def build_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("roslyn-indexer")


def _indexer(tmp_path: Path, build_dir: Path) -> RoslynIndexer:
    settings = KnowledgeSettings(cache_dir=tmp_path / "cache", indexer_build_dir=build_dir)
    return RoslynIndexer(settings, CommandSettings())


async def test_the_recorded_index_is_up_to_date(tmp_path: Path, build_dir: Path, source_repo: Path) -> None:
    """If this fails, re-record tests/fixtures/knowledge/sample-index.json (see PROGRESS.md, M9a)."""
    sha = _git(source_repo, "rev-parse", "HEAD").strip()
    path = await _indexer(tmp_path, build_dir).index(repo="sample", root=source_repo, sha=sha)
    assert read_index(path) == recorded_index()


async def test_cache_and_reindexing(tmp_path: Path, build_dir: Path, source_repo: Path) -> None:
    indexer = _indexer(tmp_path, build_dir)
    first = _git(source_repo, "rev-parse", "HEAD").strip()
    path = await indexer.index(repo="sample", root=source_repo, sha=first)
    stamp = path.stat().st_mtime_ns
    assert await indexer.index(repo="sample", root=source_repo, sha=first) == path
    assert path.stat().st_mtime_ns == stamp  # cached, not rebuilt

    window = source_repo / "src/Rezerv.Sample/Reservations/ReservationWindow.cs"
    window.write_text(window.read_text().replace("public TimeSpan Duration", "public TimeSpan Length"))
    _git(source_repo, "commit", "-qam", "rename Duration")
    second = _git(source_repo, "rev-parse", "HEAD").strip()
    index = read_index(await indexer.index(repo="sample", root=source_repo, sha=second))
    names = {s.qualified_name for s in index.symbols}
    assert "ReservationWindow.Length" in names
    assert "ReservationWindow.Duration" not in names


async def test_a_run_with_the_real_knowledge_layer(
    db: AsyncEngine, tmp_path: Path, build_dir: Path, source_repo: Path
) -> None:
    settings = settings_for(tmp_path)
    knowledge = Knowledge(_indexer(tmp_path, build_dir), FolderSummaryStore(db))
    fake = FakeRuntime([step_summaries(), step_context(), step_planner()])
    services = Services(
        settings=settings,
        runtime=fake,
        checks_factory=lambda w, c, s: ScriptedChecks(tests=[BASELINE]),
        knowledge=knowledge,
    )
    store = RunStore(db)
    run = await store.create_run(task=TASK, repo=str(source_repo), created_by="tester")
    await JobRunner(store, services).drive(run.id, ScriptedApprover(Approval(action="stop")), actor="e")

    assert [c.role for c in fake.calls] == [AgentRole.CONTEXT, AgentRole.CONTEXT, AgentRole.PLANNER]
    lookups = fake.calls[1].tool_results
    assert all(not result.is_error for _, result in lookups)
    assert "ReservationWindow.FromLocalTimes(DateOnly, TimeOnly, TimeOnly)" in lookups[0][1].text
    stages = {s.stage: s for s in await store.stage_results(run.id)}
    assert stages["index"].output is not None
    assert stages["index"].output["symbols"] == 110
    assert "<context_package>" in fake.calls[2].task_input


def test_the_index_command(tmp_path: Path, build_dir: Path, source_repo: Path) -> None:
    from typer.testing import CliRunner

    from rezerv_agents.cli import AppContext, app
    from rezerv_agents.config import Settings

    settings = Settings(
        knowledge=KnowledgeSettings(cache_dir=tmp_path / "cache", indexer_build_dir=build_dir)
    )
    result = CliRunner().invoke(app, ["index", "--repo", str(source_repo)], obj=AppContext(settings=settings))
    assert result.exit_code == 0, result.output
    assert "30 files, 110 symbols (56 method, 19 class" in result.output
    assert "Index: " in result.output
