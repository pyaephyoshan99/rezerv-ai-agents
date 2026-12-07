"""Pipeline behaviour: stages as DB-backed jobs, with FakeRuntime and scripted checks (BUILD_SPEC.md 5, 15).

Runs go through the real store (PostgreSQL in a throwaway container), the real job runner and a real git
workspace. Agents' tool calls go through the real tools and path policy; commits, diffs and the changed-path
guard use the real workspace. Only model outputs and build/test results are scripted (real dotnet runs are in
``tests/integration/test_pipeline_dotnet.py``). Without Docker these tests are skipped.
"""

from __future__ import annotations

import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from rezerv_agents.checks import CheckRunner, CommandCheck, TestCaseResult, TestReport
from rezerv_agents.config import AgentRole, Settings
from rezerv_agents.db.store import RunStore
from rezerv_agents.domain.plan import Plan
from rezerv_agents.domain.run import Run, StageResult, cost_by_stage
from rezerv_agents.domain.task import Task
from rezerv_agents.jobs import Approval, JobRunner
from rezerv_agents.pipeline import Services
from rezerv_agents.reporting import commits, total_cost
from rezerv_agents.runtime.base import AgentResult, RunBudget
from rezerv_agents.runtime.fake import FakeRuntime, ScriptedAttempt, ScriptedToolCall
from rezerv_agents.workspace import Workspace
from tests.conftest import _git, make_plan_dict

NS = "Rezerv.Sample.Tests.Reservations"
SRC = "src/Rezerv.Sample/Reservations/ReservationWindow.cs"
TEST_FILE = "tests/Rezerv.Sample.Tests/Reservations/MidnightTests.cs"
EXISTING_TEST = "tests/Rezerv.Sample.Tests/Reservations/ReservationWindowTests.cs"
NEW_TEST = "Booking_crossing_midnight_is_accepted"
TASK = Task(
    title="Bookings crossing midnight fail",
    description="Editing a reservation from 23:00 to 01:00 throws 'End must be after start'.",
    task_type="bug",
)
TEST_CODE = f"""using Rezerv.Sample.Reservations;

namespace Rezerv.Sample.Tests.Reservations;

public class MidnightTests
{{
    [Fact]
    public void {NEW_TEST}()
    {{
        var day = new DateOnly(2026, 12, 4);
        var w = ReservationWindow.FromLocalTimes(day, new TimeOnly(23, 0), new TimeOnly(1, 0));
        Assert.Equal(TimeSpan.FromHours(2), w.Duration);
    }}
}}
"""
OLD_LINE = "return new ReservationWindow(date.ToDateTime(start), date.ToDateTime(end));"
NEW_LINE = (
    "var endDate = end < start ? date.AddDays(1) : date;\n"
    "        return new ReservationWindow(date.ToDateTime(start), endDate.ToDateTime(end));"
)


# ---------------------------------------------------------------- scripted pieces


def case(name: str, outcome: str = "passed", message: str = "") -> TestCaseResult:
    return TestCaseResult(name=f"{NS}.{name}", outcome=outcome, message=message)  # type: ignore[arg-type]


EXISTING = [case(f"ReservationWindowTests.{n}") for n in ("Overlapping_windows_overlap", "Touching_x")]
BASELINE = TestReport(ok=True, results=EXISTING)
FAIL_FIRST = TestReport(
    ok=False,
    results=[
        *EXISTING,
        case(f"MidnightTests.{NEW_TEST}", "failed", "System.ArgumentException : End must be"),
    ],
)
PASSING_NEW = TestReport(ok=False, results=[*EXISTING, case(f"MidnightTests.{NEW_TEST}", "passed")])
GREEN = TestReport(ok=True, results=[*EXISTING, case(f"MidnightTests.{NEW_TEST}")])
STILL_FAILING = TestReport(
    ok=False,
    results=[*EXISTING, case(f"MidnightTests.{NEW_TEST}", "failed", "Assert.Equal() Failure\nline 9")],
)


class ScriptedChecks:
    """CheckRunner with scripted results. Build and static checks pass unless scripted otherwise."""

    def __init__(
        self,
        tests: Sequence[TestReport],
        builds: Sequence[CommandCheck] = (),
        statics: Sequence[CommandCheck] = (),
    ) -> None:
        self._tests = list(tests)
        self._builds = list(builds)
        self._statics = list(statics)
        self.calls: list[str] = []

    async def build(self) -> CommandCheck:
        self.calls.append("build")
        return self._builds.pop(0) if self._builds else CommandCheck(name="build", ok=True)

    async def tests(self) -> TestReport:
        self.calls.append("tests")
        if not self._tests:
            raise AssertionError("no scripted test report left")
        return self._tests.pop(0)

    async def static_checks(self) -> CommandCheck:
        self.calls.append("static_checks")
        return self._statics.pop(0) if self._statics else CommandCheck(name="static_checks", ok=True)


def step_planner(cost: float = 0.1, *, bug: bool = True, **overrides: Any) -> ScriptedAttempt:
    return ScriptedAttempt(role=AgentRole.PLANNER, output=make_plan_dict(bug=bug) | overrides, cost_usd=cost)


def step_tester(cost: float = 0.1, *, path: str = TEST_FILE, code: str = TEST_CODE) -> ScriptedAttempt:
    return ScriptedAttempt(
        role=AgentRole.TESTER,
        tool_calls=[ScriptedToolCall(tool="write_file", args={"path": path, "content": code})],
        output={
            "tests_added": [{"path": path, "name": NEW_TEST, "covers": ["AC1", "AC2"]}],
            "notes": "TESTER-NOTES",
        },
        cost_usd=cost,
    )


def step_coder(
    cost: float = 0.1, *, calls: list[ScriptedToolCall] | None = None, summary: str = "roll end over midnight"
) -> ScriptedAttempt:
    if calls is None:
        calls = [
            ScriptedToolCall(tool="edit_file", args={"path": SRC, "old_text": OLD_LINE, "new_text": NEW_LINE})
        ]
    return ScriptedAttempt(
        role=AgentRole.CODER,
        tool_calls=calls,
        output={"summary": summary, "files_changed": [SRC], "notes": "CODER-PRIVATE-REASONING"},
        cost_usd=cost,
    )


def step_noop_coder(n: int) -> ScriptedAttempt:
    """A Coder round that edits nothing new (keeps the script short in loop tests)."""
    return step_coder(calls=[], summary=f"round {n}")


def step_reviewer(verdict: str = "approve", cost: float = 0.2) -> ScriptedAttempt:
    issues = (
        []
        if verdict == "approve"
        else [
            {
                "severity": "major",
                "path": SRC,
                "line": 30,
                "description": "REVIEW-ISSUE: equal times must still be rejected",
                "suggestion": "use < not <=",
            }
        ]
    )
    return ScriptedAttempt(
        role=AgentRole.REVIEWER,
        output={
            "verdict": verdict,
            "issues": issues,
            "plan_conformance": "AC1 done, AC2 done",
            "summary": "ok",
        },
        cost_usd=cost,
    )


# ---------------------------------------------------------------- harness


class ScriptedApprover:
    def __init__(self, *decisions: Approval) -> None:
        self.decisions = list(decisions)
        self.seen: list[str] = []

    async def __call__(self, plan: Plan, markdown: str) -> Approval:
        self.seen.append(markdown)
        return self.decisions.pop(0)


APPROVE = Approval(action="approve")


@dataclass
class Outcome:
    """A run as the database holds it after the runner stopped."""

    run: Run
    stages: list[StageResult]
    ws: Workspace | None

    @property
    def outcome(self) -> str:
        return self.run.state.value.lower()

    @property
    def reason(self) -> str:
        return self.run.reason

    @property
    def commits(self) -> list[str]:
        return commits(self.stages)

    @property
    def cost_usd(self) -> float:
        return total_cost(self.stages)

    def cost_by_stage(self) -> dict[str, float]:
        return cost_by_stage(self.stages)


def settings_for(tmp_path: Path) -> Settings:
    return Settings(workspaces_dir=tmp_path / "w", runs_dir=tmp_path / "runs", transcripts_dir=tmp_path / "t")


def services_for(settings: Settings, runtime: Any, checks: CheckRunner) -> Services:
    return Services(settings=settings, runtime=runtime, checks_factory=lambda w, c, s: checks)


async def outcome_of(store: RunStore, run_id: str, settings: Settings) -> Outcome:
    run = await store.get_run(run_id)
    ws = None
    if run.workspace and run.branch and run.base_sha:
        ws = Workspace.open(
            path=Path(run.workspace),
            run_id=run.id,
            branch=run.branch,
            base_sha=run.base_sha,
            git=settings.git,
        )
    return Outcome(run=run, stages=await store.stage_results(run_id), ws=ws)


class Harness:
    def __init__(self, engine: AsyncEngine, source_repo: Path, tmp_path: Path) -> None:
        self.store = RunStore(engine)
        self.source_repo = source_repo
        self.settings = settings_for(tmp_path)

    async def run(
        self,
        script: list[ScriptedAttempt],
        checks: ScriptedChecks,
        approver: ScriptedApprover | None = None,
        *,
        task: Task = TASK,
        runtime: Any = None,
    ) -> tuple[Outcome, FakeRuntime, ScriptedApprover]:
        fake = runtime or FakeRuntime(script)
        approver = approver or ScriptedApprover(APPROVE)
        created = await self.store.create_run(task=task, repo=str(self.source_repo), created_by="tester")
        runner = JobRunner(self.store, services_for(self.settings, fake, checks))
        await runner.drive(created.id, approver, actor="engineer@example.invalid")
        return await outcome_of(self.store, created.id, self.settings), fake, approver


@pytest.fixture
def pipe(db: AsyncEngine, source_repo: Path, tmp_path: Path) -> Harness:
    return Harness(db, source_repo, tmp_path)


def set_max_review_rounds(repo: Path, rounds: int) -> None:
    config = repo / ".agents" / "config.yaml"
    config.write_text(config.read_text().replace("max_review_rounds: 3", f"max_review_rounds: {rounds}"))
    _git(repo, "commit", "-qam", "fewer review rounds")


def git_log(ws: Workspace | None) -> list[str]:
    assert ws is not None
    out = subprocess.run(
        ["git", "log", "--format=%s", f"{ws.base_sha}..HEAD"],
        cwd=ws.path,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return out.splitlines()


# ---------------------------------------------------------------- happy path


async def test_happy_path(pipe: Harness) -> None:
    checks = ScriptedChecks(tests=[BASELINE, FAIL_FIRST, GREEN])
    report, fake, approver = await pipe.run(
        [step_planner(), step_tester(), step_coder(), step_reviewer()], checks
    )

    assert report.outcome == "done", report.reason
    assert [c.role for c in fake.calls] == [
        AgentRole.PLANNER,
        AgentRole.TESTER,
        AgentRole.CODER,
        AgentRole.REVIEWER,
    ]
    assert checks.calls == ["build", "tests", "tests", "build", "tests", "static_checks"]
    assert len(approver.seen) == 1
    assert "# Plan: Bookings crossing midnight fail" in approver.seen[0]

    # a local agent/* branch with one commit per writing stage
    assert report.ws is not None
    assert await report.ws.current_branch() == "agent/R-0001-bookings-crossing-midnight-fail"
    assert git_log(report.ws) == [
        "[agent:coder] R-0001: roll end over midnight",
        "[agent:tester] R-0001: add tests for AC1, AC2",
    ]
    assert len(report.commits) == 2
    assert report.ws is not None
    assert NEW_TEST in (report.ws.path / TEST_FILE).read_text()
    assert "date.AddDays(1)" in (report.ws.path / SRC).read_text()

    # cost accounting per stage
    assert report.cost_usd == pytest.approx(0.5)
    assert report.cost_by_stage() == {"planning": 0.1, "testing": 0.1, "coding": 0.1, "reviewing": 0.2}


async def test_hand_offs_not_transcripts(pipe: Harness) -> None:
    """Section 6.4 / 12.2: each agent gets structured hand-offs only."""
    checks = ScriptedChecks(tests=[BASELINE, FAIL_FIRST, GREEN])
    _, fake, _ = await pipe.run([step_planner(), step_tester(), step_coder(), step_reviewer()], checks)
    _, tester_call, coder_call, reviewer_call = fake.calls

    assert "<plan>" in tester_call.task_input
    assert "AC1" in tester_call.task_input
    # Coder: plan + failing test names and failure output, nothing from the Tester's conversation
    assert f"FAILED {NS}.MidnightTests.{NEW_TEST}" in coder_call.task_input
    assert "System.ArgumentException" in coder_call.task_input
    assert "TESTER-NOTES" not in coder_call.task_input
    # Reviewer: plan + diff + ground-truth results; never the Coder's reasoning
    assert "<diff>" in reviewer_call.task_input
    assert "+        var endDate = end < start ? date.AddDays(1) : date;" in reviewer_call.task_input
    assert NEW_TEST in reviewer_call.task_input  # the test file is part of the diff
    assert "Tests: 3 tests: 3 passed" in reviewer_call.task_input
    assert "CODER-PRIVATE-REASONING" not in reviewer_call.task_input
    # system prompts stay task-free (cacheable) and carry the area's rules
    for call in fake.calls:
        assert "23:00" not in call.system_prompt
    assert "venue" in coder_call.system_prompt.lower()  # reservations rule loaded from the plan's files


async def test_each_agent_gets_the_remaining_budget(pipe: Harness) -> None:
    seen: list[RunBudget] = []

    class Spy(FakeRuntime):
        async def run(self, **kwargs: Any) -> AgentResult[Any]:  # type: ignore[override]
            seen.append(kwargs["budget"])
            return await super().run(**kwargs)

    checks = ScriptedChecks(tests=[BASELINE, FAIL_FIRST, GREEN])
    report, _, _ = await pipe.run(
        [],
        checks,
        runtime=Spy([step_planner(1.0), step_tester(2.0), step_coder(1.5), step_reviewer(cost=0.5)]),
    )
    assert report.outcome == "done", report.reason
    assert [b.max_cost_usd for b in seen] == [8.0, 7.0, 5.0, 3.5]
    assert all(b.max_turns == 40 for b in seen)


# ---------------------------------------------------------------- approval


async def test_plan_revise_then_approve(pipe: Harness) -> None:
    approver = ScriptedApprover(Approval(action="revise", feedback="Also handle 00:00 end"), APPROVE)
    checks = ScriptedChecks(tests=[BASELINE, FAIL_FIRST, GREEN])
    report, fake, _ = await pipe.run(
        [step_planner(), step_planner(), step_tester(), step_coder(), step_reviewer()], checks, approver
    )

    assert report.outcome == "done", report.reason
    second = fake.calls[1]
    assert second.role is AgentRole.PLANNER
    assert "<engineer_feedback>\nAlso handle 00:00 end\n</engineer_feedback>" in second.task_input
    assert "<previous_plan>" in second.task_input
    assert [s.stage for s in report.stages][:4] == ["intake", "baseline", "planning", "planning"]


async def test_stop_at_approval_cancels(pipe: Harness) -> None:
    checks = ScriptedChecks(tests=[BASELINE])
    report, fake, _ = await pipe.run([step_planner()], checks, ScriptedApprover(Approval(action="stop")))
    assert report.outcome == "cancelled"
    assert len(fake.calls) == 1
    assert report.commits == []
    assert git_log(report.ws) == []


# ---------------------------------------------------------------- fail-first


async def test_fail_first_rejects_passing_test_then_retry_succeeds(pipe: Harness) -> None:
    """Spec M3 done-when: the fail-first check rejects a passing test; the Tester gets one retry."""
    checks = ScriptedChecks(tests=[BASELINE, PASSING_NEW, FAIL_FIRST, GREEN])
    report, fake, _ = await pipe.run(
        [step_planner(), step_tester(), step_tester(), step_coder(), step_reviewer()], checks
    )

    assert report.outcome == "done", report.reason
    retry = fake.calls[2]
    assert retry.role is AgentRole.TESTER
    assert "<check_feedback>" in retry.task_input
    assert "does not reproduce the requirement/bug" in retry.task_input
    stages = [(s.stage, s.attempt, s.ok) for s in report.stages if s.stage == "fail_first"]
    assert stages == [("fail_first", 1, False), ("fail_first", 2, True)]


async def test_fail_first_failing_twice_needs_human(pipe: Harness) -> None:
    checks = ScriptedChecks(tests=[BASELINE, PASSING_NEW, PASSING_NEW])
    report, fake, _ = await pipe.run([step_planner(), step_tester(), step_tester()], checks)

    assert report.outcome == "needs_human"
    assert "fail-first check failed after 2 attempts" in report.reason
    assert [c.role for c in fake.calls].count(AgentRole.CODER) == 0
    assert report.commits == []
    assert git_log(report.ws) == []


# ---------------------------------------------------------------- review loop and early stop


async def test_review_rounds_exhausted_needs_human(pipe: Harness) -> None:
    set_max_review_rounds(pipe.source_repo, 1)
    checks = ScriptedChecks(tests=[BASELINE, FAIL_FIRST, GREEN, GREEN])
    script = [
        step_planner(),
        step_tester(),
        step_coder(),
        step_reviewer("request_changes"),
        step_noop_coder(2),
        step_reviewer("request_changes"),
    ]
    report, fake, _ = await pipe.run(script, checks)

    assert report.outcome == "needs_human"
    assert "review rounds exhausted" in report.reason
    second_coder = [c for c in fake.calls if c.role is AgentRole.CODER][1]
    assert "Coding round 2." in second_coder.task_input
    assert "REVIEW-ISSUE: equal times must still be rejected" in second_coder.task_input
    assert "CODER-PRIVATE-REASONING" not in second_coder.task_input  # no previous Coder conversation


async def test_review_requests_changes_then_approves(pipe: Harness) -> None:
    checks = ScriptedChecks(tests=[BASELINE, FAIL_FIRST, GREEN, GREEN])
    script = [
        step_planner(),
        step_tester(),
        step_coder(),
        step_reviewer("request_changes"),
        step_noop_coder(2),
        step_reviewer("approve"),
    ]
    report, _, _ = await pipe.run(script, checks)
    assert report.outcome == "done", report.reason
    reviews = [s for s in report.stages if s.stage == "reviewing"]
    assert [(r.attempt, r.ok) for r in reviews] == [(1, False), (2, True)]


async def test_failed_checks_go_back_to_the_coder(pipe: Harness) -> None:
    checks = ScriptedChecks(tests=[BASELINE, FAIL_FIRST, STILL_FAILING, GREEN])
    script = [step_planner(), step_tester(), step_coder(), step_noop_coder(2), step_reviewer()]
    report, fake, _ = await pipe.run(script, checks)

    assert report.outcome == "done", report.reason
    second_coder = [c for c in fake.calls if c.role is AgentRole.CODER][1]
    assert "<check_feedback>" in second_coder.task_input
    assert "Assert.Equal() Failure" in second_coder.task_input
    assert [c.role for c in fake.calls].count(AgentRole.REVIEWER) == 1  # no review of failing code


async def test_same_failure_three_times_stops_early(pipe: Harness) -> None:
    """Section 12.4: same failing tests and same first error line three times -> needs_human."""
    checks = ScriptedChecks(tests=[BASELINE, FAIL_FIRST, STILL_FAILING, STILL_FAILING, STILL_FAILING])
    script = [step_planner(), step_tester(), step_coder(), step_noop_coder(2), step_noop_coder(3)]
    report, fake, _ = await pipe.run(script, checks)

    assert report.outcome == "needs_human"
    assert "early stop" in report.reason
    assert [c.role for c in fake.calls].count(AgentRole.CODER) == 3
    assert fake.remaining == 0


async def test_static_check_failure_goes_back_to_the_coder(pipe: Harness) -> None:
    bad = CommandCheck(name="static_checks", ok=False, output="error WHITESPACE: Fix whitespace formatting.")
    checks = ScriptedChecks(tests=[BASELINE, FAIL_FIRST, GREEN, GREEN], statics=[bad])
    report, fake, _ = await pipe.run(
        [step_planner(), step_tester(), step_coder(), step_noop_coder(2), step_reviewer()], checks
    )
    assert report.outcome == "done", report.reason
    assert "WHITESPACE" in [c for c in fake.calls if c.role is AgentRole.CODER][1].task_input


# ---------------------------------------------------------------- refusals and guards


async def test_blocked_writes_are_refused(pipe: Harness) -> None:
    """Agents' writes outside their policy are refused before they touch disk; the run continues safely."""
    original_test = (pipe.source_repo / EXISTING_TEST).read_text()
    sneaky_coder = step_coder(
        calls=[
            ScriptedToolCall(tool="write_file", args={"path": EXISTING_TEST, "content": "// gutted"}),
            ScriptedToolCall(tool="write_file", args={"path": ".env", "content": "KEY=x"}),
            ScriptedToolCall(tool="write_file", args={"path": "global.json", "content": "{}"}),
            ScriptedToolCall(
                tool="edit_file", args={"path": SRC, "old_text": OLD_LINE, "new_text": NEW_LINE}
            ),
        ]
    )
    sneaky_tester = step_tester()
    sneaky_tester = sneaky_tester.model_copy(
        update={
            "tool_calls": [
                ScriptedToolCall(tool="write_file", args={"path": SRC, "content": "// hacked"}),
                *sneaky_tester.tool_calls,
            ]
        }
    )
    checks = ScriptedChecks(tests=[BASELINE, FAIL_FIRST, GREEN])
    report, fake, _ = await pipe.run([step_planner(), sneaky_tester, sneaky_coder, step_reviewer()], checks)

    assert report.outcome == "done", report.reason
    tester_ctx, coder_ctx = fake.calls[1].context, fake.calls[2].context
    assert tester_ctx is not None
    assert [r.tool for r in tester_ctx.refusals] == ["write_file"]
    assert coder_ctx is not None
    assert len(coder_ctx.refusals) == 3
    assert report.ws is not None
    assert (report.ws.path / EXISTING_TEST).read_text() == original_test
    assert not (report.ws.path / ".env").exists()
    assert "// hacked" not in (report.ws.path / SRC).read_text()


async def test_guard_stops_run_if_coder_changes_tests_by_any_route(pipe: Harness) -> None:
    """Defence in depth: even if a write slipped past the tools, the changed-path guard stops the run."""

    class LeakyRuntime(FakeRuntime):
        async def run(self, **kwargs: Any) -> AgentResult[Any]:  # type: ignore[override]
            if kwargs["role"] is AgentRole.CODER:
                (Path(kwargs["workspace"]) / EXISTING_TEST).write_text("// weakened")
            return await super().run(**kwargs)

    checks = ScriptedChecks(tests=[BASELINE, FAIL_FIRST])
    report, _, _ = await pipe.run(
        [], checks, runtime=LeakyRuntime([step_planner(), step_tester(), step_coder()])
    )

    assert report.outcome == "needs_human"
    assert "the Coder changed files it may not change" in report.reason
    assert EXISTING_TEST in report.reason
    assert git_log(report.ws) == [
        "[agent:tester] R-0001: add tests for AC1, AC2"
    ]  # coder change not committed


async def test_reviewer_cannot_write_or_run_non_static_commands(pipe: Harness) -> None:
    sneaky = step_reviewer().model_copy(
        update={
            "tool_calls": [
                ScriptedToolCall(tool="write_file", args={"path": SRC, "content": "x"}),
                ScriptedToolCall(tool="run_command", args={"argv": ["dotnet", "build"]}),
            ]
        }
    )
    checks = ScriptedChecks(tests=[BASELINE, FAIL_FIRST, GREEN])
    report, fake, _ = await pipe.run([step_planner(), step_tester(), step_coder(), sneaky], checks)
    ctx = fake.calls[3].context
    assert ctx is not None
    assert [r.tool for r in ctx.refusals] == ["write_file", "run_command"]
    assert report.outcome == "done", report.reason


# ---------------------------------------------------------------- intake, baseline, budget, errors


async def test_manual_only_task_never_reaches_an_agent(pipe: Harness) -> None:
    task = TASK.model_copy(update={"description": "Refunds break in src/Payments/RefundService.cs"})
    checks = ScriptedChecks(tests=[])
    report, fake, _ = await pipe.run([], checks, task=task)
    assert report.outcome == "manual_only"
    assert fake.calls == []
    assert checks.calls == []


async def test_plan_touching_manual_only_paths_stops_before_approval(pipe: Harness) -> None:
    """The plan is kept for the engineer, but never offered for approval (PLANNING -> NEEDS_HUMAN)."""
    files = [{"path": "src/Payments/Refund.cs", "change": "modify", "risk": "high"}]
    approver = ScriptedApprover()
    report, _, _ = await pipe.run([step_planner(files=files)], ScriptedChecks(tests=[BASELINE]), approver)
    assert report.outcome == "needs_human"
    assert "manual_only" in report.reason
    assert approver.seen == []
    assert len(await pipe.store.plans(report.run.id)) == 1


async def test_red_base_branch_stops_before_planning(pipe: Harness) -> None:
    red = TestReport(
        ok=False, results=[case("ReservationWindowTests.Overlapping_windows_overlap", "failed", "x")]
    )
    report, fake, _ = await pipe.run([], ScriptedChecks(tests=[red]))
    assert report.outcome == "needs_human"
    assert "base branch is not green" in report.reason
    assert fake.calls == []


async def test_budget_exceeded_during_an_agent_call(pipe: Harness) -> None:
    checks = ScriptedChecks(tests=[BASELINE])
    report, _, _ = await pipe.run([step_planner(cost=5.0), step_tester(cost=4.0)], checks)
    assert report.outcome == "needs_human"
    assert "budget exceeded" in report.reason
    assert report.commits == []


async def test_budget_used_up_stops_before_the_next_call(pipe: Harness) -> None:
    checks = ScriptedChecks(tests=[BASELINE, FAIL_FIRST])
    report, fake, _ = await pipe.run([step_planner(cost=3.0), step_tester(cost=5.0)], checks)
    assert report.outcome == "needs_human"
    assert "budget exceeded: $8.00 spent of $8.00" in report.reason
    assert [c.role for c in fake.calls] == [AgentRole.PLANNER, AgentRole.TESTER]


async def test_invalid_agent_output_fails_the_run(pipe: Harness) -> None:
    bad = ScriptedAttempt(role=AgentRole.PLANNER, output="not json")
    report, _, _ = await pipe.run([bad, bad], ScriptedChecks(tests=[BASELINE]))
    assert report.outcome == "failed"
    assert "AgentOutputError" in report.reason


async def test_tester_must_cover_every_acceptance_criterion(pipe: Harness) -> None:
    partial = step_tester().model_copy(
        update={"output": {"tests_added": [{"path": TEST_FILE, "name": NEW_TEST, "covers": ["AC1"]}]}}
    )
    report, fake, _ = await pipe.run([step_planner(), partial, partial], ScriptedChecks(tests=[BASELINE]))
    assert report.outcome == "failed"
    assert "not covered: AC2" in report.reason
    assert "<validation_feedback>" in fake.calls[2].task_input
