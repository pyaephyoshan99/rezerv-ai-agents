"""Knowledge layer (M9): the symbol index files, lookups, and the agents' lookup tools."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from rezerv_agents.config import AgentRole, CommandSettings, KnowledgeSettings
from rezerv_agents.domain.repo_config import PathsConfig, RepoConfig
from rezerv_agents.knowledge.index import (
    INDEX_IN_WORKSPACE,
    KnowledgeError,
    has_workspace_index,
    install_index,
    parse_index,
    read_index,
    repo_key,
    source_fingerprint,
    write_index,
)
from rezerv_agents.knowledge.indexer import RoslynIndexer
from rezerv_agents.knowledge.lookup import best_matches, find_symbols
from rezerv_agents.policy import build_write_policy
from rezerv_agents.runtime.tools import KNOWLEDGE_TOOLS, ToolContext, default_tools_for, execute_tool
from tests.unit.knowledge_fake import DEPOSITS, RECORDED_INDEX, SERVICE, WINDOW, recorded_index

ALL = lambda path: True  # noqa: E731


# ---------------------------------------------------------------- index files


def test_the_recorded_index_parses() -> None:
    index = recorded_index()
    assert index.version == 1
    assert WINDOW in index.file_hashes()
    window = next(s for s in index.symbols if s.qualified_name == "ReservationWindow.FromLocalTimes")
    assert window.kind == "method"
    assert window.signature == "ReservationWindow.FromLocalTimes(DateOnly, TimeOnly, TimeOnly)"
    assert window.summary == "Builds a window from a venue-local date and start/end times of day."
    assert {r.path for r in window.references} >= {SERVICE}


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda d: d.update(version=2), "index format 2"),
        (lambda d: d.update(extra=1), "not a valid symbol index"),
        (lambda d: d["files"][0].update(sha256="zz"), "not a valid symbol index"),
        (lambda d: d["symbols"][0].update(line=0), "not a valid symbol index"),
        (lambda d: d["symbols"][0].update(kind="macro"), "not a valid symbol index"),
    ],
)
def test_a_bad_index_is_refused(change: object, message: str) -> None:
    data = json.loads(RECORDED_INDEX.read_text())
    change(data)  # type: ignore[operator]
    with pytest.raises(KnowledgeError, match=message):
        parse_index(json.dumps(data), source="test")


def test_read_index_refuses_oversized_files(tmp_path: Path) -> None:
    with pytest.raises(KnowledgeError, match=r"index is \d+ bytes, more than 10$"):
        read_index(RECORDED_INDEX, max_bytes=10)
    with pytest.raises(KnowledgeError, match="No such file"):
        read_index(tmp_path / "missing.json")


def test_write_and_read_round_trip(tmp_path: Path) -> None:
    write_index(recorded_index(), tmp_path / "a" / "b.json")
    assert read_index(tmp_path / "a" / "b.json") == recorded_index()


def test_install_index_needs_a_git_folder(tmp_path: Path, source_repo: Path) -> None:
    with pytest.raises(KnowledgeError, match=r"no \.git folder"):
        install_index(tmp_path, RECORDED_INDEX)
    assert not has_workspace_index(source_repo)
    target = install_index(source_repo, RECORDED_INDEX)
    assert target == source_repo / INDEX_IN_WORKSPACE
    assert has_workspace_index(source_repo)


def test_a_symlinked_index_does_not_count(tmp_path: Path, source_repo: Path) -> None:
    target = source_repo / INDEX_IN_WORKSPACE
    target.parent.mkdir(parents=True)
    os.symlink(RECORDED_INDEX, target)
    assert not has_workspace_index(source_repo)


def test_repo_keys_are_safe_and_distinct() -> None:
    assert repo_key("acme/rezerv-backend").startswith("acme_rezerv-backend-")
    assert repo_key("/Users/me/../etc") != repo_key("/Users/me/etc")
    assert "/" not in repo_key("../../etc/passwd")
    assert ".." not in repo_key("../..")


def test_the_fingerprint_matches_the_indexer(source_repo: Path) -> None:
    """Same files and hashes as the recorded index: same skip rules as the indexer."""
    (source_repo / "src" / "Rezerv.Sample" / "bin").mkdir()
    (source_repo / "src" / "Rezerv.Sample" / "bin" / "Generated.cs").write_text("class G {}")
    os.symlink(source_repo / "src", source_repo / "linked")
    assert source_fingerprint(source_repo) == recorded_index().file_hashes()


# ---------------------------------------------------------------- the indexer's cache


def _indexer(tmp_path: Path) -> RoslynIndexer:
    settings = KnowledgeSettings(cache_dir=tmp_path / "cache", indexer_build_dir=tmp_path / "build")
    return RoslynIndexer(settings, CommandSettings(), dotnet=str(tmp_path / "no-dotnet"))


async def test_a_cached_index_is_used_without_dotnet(tmp_path: Path, source_repo: Path) -> None:
    indexer = _indexer(tmp_path)
    cached = indexer.cache_path("acme/app", "a" * 40)
    write_index(recorded_index(), cached)
    assert await indexer.index(repo="acme/app", root=source_repo, sha="a" * 40) == cached


async def test_a_new_commit_reuses_the_index_when_no_cs_file_changed(
    tmp_path: Path, source_repo: Path
) -> None:
    indexer = _indexer(tmp_path)
    write_index(recorded_index(), indexer.cache_path("acme/app", "a" * 40))
    (source_repo / "README.md").write_text("docs only\n")
    path = await indexer.index(repo="acme/app", root=source_repo, sha="b" * 40)
    assert path == indexer.cache_path("acme/app", "b" * 40)
    assert read_index(path) == recorded_index()


async def test_a_changed_cs_file_needs_the_indexer(tmp_path: Path, source_repo: Path) -> None:
    indexer = _indexer(tmp_path)
    write_index(recorded_index(), indexer.cache_path("acme/app", "a" * 40))
    (source_repo / WINDOW).write_text("// changed\n")
    with pytest.raises(KnowledgeError, match=r"indexer project not found|cannot run"):
        await indexer.index(repo="acme/app", root=source_repo, sha="b" * 40)


def test_cache_paths_refuse_non_shas(tmp_path: Path) -> None:
    indexer = _indexer(tmp_path)
    for bad in ("../../x", "main", "A" * 40, ""):
        with pytest.raises(KnowledgeError, match="not a commit SHA"):
            indexer.cache_path("acme/app", bad)


def test_the_indexer_gets_no_credentials(tmp_path: Path) -> None:
    settings = KnowledgeSettings(cache_dir=tmp_path)
    host = {"PATH": "/usr/bin", "ANTHROPIC_API_KEY": "x", "GITHUB_PRIVATE_KEY": "y", "HOME": "/home/me"}
    env = RoslynIndexer(settings, CommandSettings(), host_env=host)._env()
    assert env["PATH"] == "/usr/bin"
    assert "ANTHROPIC_API_KEY" not in env
    assert "GITHUB_PRIVATE_KEY" not in env
    assert env["DOTNET_CLI_TELEMETRY_OPTOUT"] == "1"


# ---------------------------------------------------------------- lookups


def test_find_symbols_ranks_exact_names_first() -> None:
    index = recorded_index()
    found = find_symbols(index, "reservationwindow", visible=ALL)
    assert found[0].qualified_name == "ReservationWindow"
    assert found[0].kind == "record"
    assert [s.qualified_name for s in find_symbols(index, "Book", visible=ALL)][:1] == [
        "ReservationService.Book"
    ]
    assert find_symbols(index, "   ", visible=ALL) == []
    methods = find_symbols(index, "Window", visible=ALL, kind="method")
    assert methods
    assert all(s.kind == "method" for s in methods)


def test_best_matches_reports_ambiguity() -> None:
    index = recorded_index()
    assert [s.qualified_name for s in best_matches(index, "ReservationService.Book", visible=ALL)] == [
        "ReservationService.Book"
    ]
    assert len(best_matches(index, "Apply", visible=ALL)) > 1  # PeakHourSurcharge.Apply, PartySizeDiscount…


# ---------------------------------------------------------------- tools


def _ctx(ws: Path, role: AgentRole = AgentRole.PLANNER, config: RepoConfig | None = None) -> ToolContext:
    return ToolContext(
        policy=build_write_policy(role, ws, config or RepoConfig()),
        runner=None,
        allowed_tools=frozenset(default_tools_for(role, ws)),
    )


@pytest.fixture
def indexed(source_repo: Path) -> Path:
    install_index(source_repo, RECORDED_INDEX)
    return source_repo


def test_lookup_tools_are_offered_only_with_an_index(source_repo: Path) -> None:
    assert not set(KNOWLEDGE_TOOLS) & set(default_tools_for(AgentRole.PLANNER, source_repo))
    install_index(source_repo, RECORDED_INDEX)
    for role in (AgentRole.CONTEXT, AgentRole.PLANNER, AgentRole.TESTER, AgentRole.CODER, AgentRole.REVIEWER):
        assert set(KNOWLEDGE_TOOLS) <= set(default_tools_for(role, source_repo))
    for role in (AgentRole.INTAKE, AgentRole.RULE_DRAFTER):
        assert default_tools_for(role, source_repo) == []


async def test_find_symbol(indexed: Path) -> None:
    out = await execute_tool(_ctx(indexed), "find_symbol", {"query": "FromLocalTimes"})
    assert not out.is_error
    assert "M:Rezerv.Sample.Reservations.ReservationWindow.FromLocalTimes" in out.text
    assert f"[{WINDOW}:28-31" in out.text
    out = await execute_tool(_ctx(indexed), "find_symbol", {"query": "NoSuchThing"})
    assert out.text == "no symbol matches 'NoSuchThing'"


async def test_show_symbol_shows_the_code_and_its_doc_comment(indexed: Path) -> None:
    out = await execute_tool(_ctx(indexed), "show_symbol", {"name": "ReservationWindow.FromLocalTimes"})
    assert not out.is_error, out.text
    assert "/// Builds a window from a venue-local date" in out.text
    assert "return new ReservationWindow(date.ToDateTime(start), date.ToDateTime(end));" in out.text
    assert "Overlaps" not in out.text  # only that method
    assert "changed since it was indexed" not in out.text


async def test_show_symbol_by_id_and_ambiguity(indexed: Path) -> None:
    ctx = _ctx(indexed)
    out = await execute_tool(ctx, "show_symbol", {"name": "Apply"})
    assert out.is_error
    assert "symbols match 'Apply'; pass one of these ids" in out.text
    first_id = out.text.splitlines()[1][2:].split(": ", 1)[0]
    assert first_id.startswith("M:Rezerv.Sample.Pricing.")
    out = await execute_tool(ctx, "show_symbol", {"name": first_id})
    assert not out.is_error, out.text
    assert "Money Apply(Money price, Reservation reservation)" in out.text


async def test_show_symbol_warns_when_the_file_changed(indexed: Path) -> None:
    path = indexed / WINDOW
    path.write_text(path.read_text().replace("Builds a window", "Makes a window"))
    out = await execute_tool(_ctx(indexed), "show_symbol", {"name": "ReservationWindow.FromLocalTimes"})
    assert f"Note: {WINDOW} changed since it was indexed" in out.text


async def test_find_references(indexed: Path) -> None:
    out = await execute_tool(_ctx(indexed), "find_references", {"name": "ReservationWindow.Overlaps"})
    assert not out.is_error, out.text
    assert f"{SERVICE}:79: .Where(r => r.IsActive && r.Id != ignore && r.Window.Overlaps(window))" in out.text
    assert "ReservationWindowTests.cs:15: Assert.True(a.Overlaps(b));" in out.text


async def test_blocked_files_never_show(indexed: Path) -> None:
    config = RepoConfig(paths=PathsConfig(blocked=["src/Rezerv.Sample/Payments/**"]))
    ctx = _ctx(indexed, config=config)
    out = await execute_tool(ctx, "find_symbol", {"query": "DepositPolicy"})
    assert out.text == "no symbol matches 'DepositPolicy'"
    out = await execute_tool(ctx, "show_symbol", {"name": "DepositPolicy.DepositFor"})
    assert out.is_error
    out = await execute_tool(ctx, "find_references", {"name": "Money.Multiply"})
    assert DEPOSITS not in out.text  # a reference from a blocked file
    assert "PartySizeDiscount.cs" in out.text
    # without the block it is there
    out = await execute_tool(_ctx(indexed), "find_references", {"name": "Money.Multiply"})
    assert DEPOSITS in out.text


async def test_without_an_index_the_tools_say_so(source_repo: Path) -> None:
    ctx = ToolContext(
        policy=build_write_policy(AgentRole.PLANNER, source_repo, RepoConfig()),
        runner=None,
        allowed_tools=frozenset(KNOWLEDGE_TOOLS),
    )
    out = await execute_tool(ctx, "find_symbol", {"query": "Book"})
    assert out.is_error
    assert "no symbol index; use search_code and read_file" in out.text


async def test_agents_cannot_read_or_change_the_index(indexed: Path) -> None:
    rel = INDEX_IN_WORKSPACE.as_posix()
    out = await execute_tool(_ctx(indexed, AgentRole.CODER), "write_file", {"path": rel, "content": "{}"})
    assert out.is_error
    assert "refused by policy" in out.text
    out = await execute_tool(_ctx(indexed), "read_file", {"path": rel})
    assert "refused by policy" in out.text
    assert read_index(indexed / INDEX_IN_WORKSPACE) == recorded_index()


async def test_lookup_arguments_are_validated(indexed: Path) -> None:
    out = await execute_tool(_ctx(indexed), "find_symbol", {"query": ""})
    assert out.is_error
    assert "invalid arguments" in out.text
    out = await execute_tool(_ctx(indexed), "show_symbol", {"name": "x" * 301})
    assert "invalid arguments" in out.text


def test_the_cli_builds_the_knowledge_layer_only_when_enabled(tmp_path: Path) -> None:
    from rezerv_agents.cli import default_knowledge_factory
    from rezerv_agents.config import Settings
    from rezerv_agents.db.engine import make_engine
    from rezerv_agents.knowledge.base import Knowledge

    engine = make_engine("postgresql+asyncpg://u:p@127.0.0.1:1/none")  # never connected
    assert default_knowledge_factory(Settings(knowledge=KnowledgeSettings(enabled=False)), engine) is None
    assert isinstance(default_knowledge_factory(Settings(), engine), Knowledge)
