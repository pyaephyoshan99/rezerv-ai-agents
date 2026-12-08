"""An eval with real ``dotnet`` build and tests on a generated past task; agents are FakeRuntime (no model).

Skipped when the .NET SDK is not installed. Proves grading on real output: the agents' fix passes with the fix
commit's hidden test, and a fix that does not solve the task fails on it.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from rezerv_agents.checks import RepoCheckRunner
from rezerv_agents.config import CommandSettings, Settings
from rezerv_agents.db.store import RunStore
from rezerv_agents.domain.repo_config import RepoConfig
from rezerv_agents.evals.runner import EvalRunner, plan_eval
from rezerv_agents.evals.sandbox import SourceRepo
from rezerv_agents.pipeline import Services
from rezerv_agents.runtime.fake import FakeRuntime
from tests.unit.evals_fake import happy_script, make_history
from tests.unit.test_pipeline import TEST_CODE, TEST_FILE

EXTRA = "Long_windows_are_refused"

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(shutil.which("dotnet") is None, reason=".NET SDK not installed"),
]


def real_checks(workspace: Path, config: RepoConfig, settings: Settings) -> RepoCheckRunner:
    return RepoCheckRunner(
        workspace=workspace, repo_config=config, command_settings=CommandSettings(timeout_seconds=600)
    )


async def run_eval(db: AsyncEngine, repo: Path, tmp_path: Path) -> object:
    settings = Settings(
        workspaces_dir=tmp_path / "ws", runs_dir=tmp_path / "runs", transcripts_dir=tmp_path / "t"
    )
    source = SourceRepo(repo, settings.git)
    plan = await plan_eval(
        repo=repo, source=source, eval_id="E-dotnet", out_dir=tmp_path / "evals" / "E-dotnet"
    )
    services = Services(settings=settings, runtime=FakeRuntime(happy_script()), checks_factory=real_checks)
    return await EvalRunner(store=RunStore(db), services=services, plan=plan, source=source).run()


async def test_the_agents_fix_passes_the_hidden_test(
    db: AsyncEngine, source_repo: Path, tmp_path: Path
) -> None:
    make_history(source_repo)
    report = await run_eval(db, source_repo, tmp_path)
    (result,) = report.results  # type: ignore[attr-defined]
    assert result.passed, result.reason
    assert result.hidden_tests == [TEST_FILE]


async def test_a_wrong_fix_fails_the_hidden_test(db: AsyncEngine, source_repo: Path, tmp_path: Path) -> None:
    # the fix commit's own test also refuses windows of 12 hours or more; the agents' fix accepts them
    stricter = (
        TEST_CODE.rstrip().removesuffix("}")
        + f"""
    [Fact]
    public void {EXTRA}() =>
        Assert.Throws<ArgumentException>(() => ReservationWindow.FromLocalTimes(
            new DateOnly(2026, 12, 4), new TimeOnly(9, 0), new TimeOnly(8, 0)));
}}
"""
    )
    make_history(source_repo, fix_test=stricter)
    report = await run_eval(db, source_repo, tmp_path)
    (result,) = report.results  # type: ignore[attr-defined]
    assert result.state == "DONE"  # the agents' own checks passed
    assert not result.passed
    assert EXTRA in result.reason
