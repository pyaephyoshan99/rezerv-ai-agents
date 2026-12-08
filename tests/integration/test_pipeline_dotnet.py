"""The pipeline with real ``dotnet`` checks on the sample repo; agents are FakeRuntime (no model calls).

Skipped when the .NET SDK is not installed. These prove the ground-truth checks (section 7.4) on real
build/test output: the fail-first check rejects a test that already passes, a bug test that does not compile
is rejected, a feature test that does not compile yet is accepted, and a correct test + fix ends ``done``
with commits on the local agent branch.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from rezerv_agents.checks import RESULTS_DIR, RepoCheckRunner
from rezerv_agents.config import AgentRole, CommandSettings, GitSettings
from rezerv_agents.db.store import RunStore
from rezerv_agents.domain.repo_config import load_repo_config
from rezerv_agents.domain.task import Task
from rezerv_agents.jobs import JobRunner
from rezerv_agents.pipeline import Services
from rezerv_agents.runtime.fake import FakeRuntime, ScriptedAttempt, ScriptedToolCall
from rezerv_agents.workspace import Workspace
from tests.unit.test_pipeline import (
    APPROVE,
    NEW_TEST,
    TASK,
    TEST_CODE,
    TEST_FILE,
    Outcome,
    ScriptedApprover,
    git_log,
    outcome_of,
    settings_for,
    step_coder,
    step_planner,
    step_reviewer,
    step_tester,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(shutil.which("dotnet") is None, reason=".NET SDK not installed"),
]

PASSING_TEST_CODE = TEST_CODE.replace(
    "new TimeOnly(23, 0), new TimeOnly(1, 0)", "new TimeOnly(18, 0), new TimeOnly(20, 0)"
)
NOT_COMPILING_TEST_CODE = TEST_CODE.replace(
    "ReservationWindow.FromLocalTimes(", "ReservationWindow.DoesNotExist("
)


@pytest.fixture
async def ws(source_repo: Path, tmp_path: Path) -> Workspace:
    return await Workspace.create(
        source=str(source_repo),
        run_id="R-0001",
        title=TASK.title,
        base_branch="main",
        workspaces_dir=tmp_path / "w",
        git=GitSettings(),
    )


def checks_for(ws: Workspace) -> RepoCheckRunner:
    return RepoCheckRunner(
        workspace=ws.path, repo_config=load_repo_config(ws.path), command_settings=CommandSettings()
    )


async def run_pipeline(
    db: AsyncEngine, source_repo: Path, tmp_path: Path, script: list[ScriptedAttempt], task: Task = TASK
) -> tuple[Outcome, FakeRuntime]:
    """Submit ``task`` and run it through the job runner with real dotnet checks in the run's workspace."""
    fake = FakeRuntime(script)
    settings = settings_for(tmp_path)
    services = Services(
        settings=settings,
        runtime=fake,
        checks_factory=lambda path, config, s: RepoCheckRunner(
            workspace=path, repo_config=config, command_settings=CommandSettings()
        ),
    )
    store = RunStore(db)
    run = await store.create_run(task=task, repo=str(source_repo), created_by="tester")
    await JobRunner(store, services).drive(run.id, ScriptedApprover(APPROVE), actor="engineer")
    return await outcome_of(store, run.id, settings), fake


RunArgs = tuple[AsyncEngine, Path, Path]


@pytest.fixture
def env(db: AsyncEngine, source_repo: Path, tmp_path: Path) -> RunArgs:
    return db, source_repo, tmp_path


async def test_repo_check_runner_on_the_base_branch(ws: Workspace) -> None:
    checks = checks_for(ws)
    assert (await checks.build()).ok
    report = await checks.tests()
    assert report.ok
    assert len(report.results) == 14
    assert {r.outcome for r in report.results} == {"passed"}
    assert all(r.name.startswith("Rezerv.Sample.Tests.") for r in report.results)
    assert "Rezerv.Sample.Tests.Reservations.ReservationWindowTests.Overlapping_windows_overlap" in {
        r.name for r in report.results
    }
    assert not (ws.path / RESULTS_DIR).exists()  # TRX files are cleaned up
    assert (await checks.static_checks()).ok


async def test_real_fail_first_rejects_a_passing_test_then_accepts_the_retry(env: RunArgs) -> None:
    """Spec M3 done-when, on real dotnet: a test that passes before the fix is rejected; the fix lands."""
    script = [
        step_planner(),
        step_tester(code=PASSING_TEST_CODE),  # 18:00-20:00 already works -> must be rejected
        step_tester(),  # 23:00-01:00 reproduces the bug
        step_coder(),
        step_reviewer(),
    ]
    report, fake = await run_pipeline(*env, script)

    assert report.outcome == "done", report.reason
    fail_first = [(s.attempt, s.ok, s.summary) for s in report.stages if s.stage == "fail_first"]
    assert fail_first[0][:2] == (1, False)
    assert "does not reproduce the requirement/bug" in fail_first[0][2]
    assert NEW_TEST in fail_first[0][2]
    assert fail_first[1][:2] == (2, True)

    coder_input = next(c for c in fake.calls if c.role is AgentRole.CODER).task_input
    assert "System.ArgumentException : End must be after start." in coder_input  # real failure output
    reviewer_input = fake.calls[-1].task_input
    assert "Tests: 15 tests: 15 passed, 0 failed, 0 skipped" in reviewer_input
    assert "Static checks: passed" in reviewer_input

    assert git_log(report.ws) == [
        "[agent:coder] R-0001: roll end over midnight",
        "[agent:tester] R-0001: add tests for AC1, AC2",
    ]
    # the branch really is green
    assert report.ws is not None
    assert (await checks_for(report.ws).tests()).ok


async def test_real_bug_test_that_does_not_compile_is_rejected(env: RunArgs) -> None:
    bad = step_tester(code=NOT_COMPILING_TEST_CODE)
    bad = bad.model_copy(
        update={
            "tool_calls": [
                ScriptedToolCall(
                    tool="write_file", args={"path": TEST_FILE, "content": NOT_COMPILING_TEST_CODE}
                )
            ]
        }
    )
    report, _ = await run_pipeline(*env, [step_planner(), bad, bad])
    assert report.outcome == "needs_human"
    assert "a bug reproduction must compile" in report.reason
    assert report.commits == []


FEATURE_TEST = """namespace Rezerv.Sample.Tests.Reservations;

using Rezerv.Sample.Reservations;

public class HoursTests
{
    [Fact]
    public void Hours_is_the_duration_in_hours()
    {
        var day = new DateOnly(2026, 12, 4);
        var w = ReservationWindow.FromLocalTimes(day, new TimeOnly(18, 0), new TimeOnly(19, 30));
        Assert.Equal(1.5, w.Hours);
    }
}
"""


async def test_real_feature_test_that_does_not_compile_yet_is_accepted(env: RunArgs) -> None:
    """Approved M3 rule: for features, compile errors only in the Tester's files count as failing tests."""
    path = "tests/Rezerv.Sample.Tests/Reservations/HoursTests.cs"
    feature_tester = ScriptedAttempt(
        role=AgentRole.TESTER,
        tool_calls=[ScriptedToolCall(tool="write_file", args={"path": path, "content": FEATURE_TEST})],
        output={
            "tests_added": [
                {"path": path, "name": "Hours_is_the_duration_in_hours", "covers": ["AC1", "AC2"]}
            ]
        },
    )
    add_hours = ScriptedToolCall(
        tool="edit_file",
        args={
            "path": "src/Rezerv.Sample/Reservations/ReservationWindow.cs",
            "old_text": "public TimeSpan Duration => End - Start;",
            "new_text": (
                "public TimeSpan Duration => End - Start;\n\n    public double Hours => Duration.TotalHours;"
            ),
        },
    )
    feature = TASK.model_copy(update={"task_type": "feature", "title": "Expose hours"})
    script = [
        step_planner(bug=False),
        feature_tester,
        step_coder(calls=[add_hours], summary="add Hours"),
        step_reviewer(),
    ]
    report, fake = await run_pipeline(*env, script, feature)

    assert report.outcome == "done", report.reason
    fail_first = next(s for s in report.stages if s.stage == "fail_first")
    assert "fail to compile only in the Tester's files" in fail_first.summary
    coder_input = next(c for c in fake.calls if c.role is AgentRole.CODER).task_input
    assert "error CS1061" in coder_input  # real compiler error handed to the Coder
    assert "HoursTests.cs" in coder_input
