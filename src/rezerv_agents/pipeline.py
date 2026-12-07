"""Orchestrates the stages of one run (BUILD_SPEC.md sections 5, 7.4, 12.4; CLI form for M3).

    intake (rules) -> baseline checks -> plan -> engineer approves / revises / stops
      -> Tester -> fail-first check (one retry) -> commit
      -> Coder -> guard + commit -> build, tests, static checks -> Reviewer
           approve          -> done
           request_changes  -> Coder again (review issues + current failures only)
           checks fail      -> Coder again (current failures only)
      at most 1 + max_review_rounds Coder rounds; the same failure 3 times -> needs_human

Every agent call gets what is left of the run's cost budget (``max_cost_usd_per_run``). Hand-offs between
agents are structured outputs only, never transcripts (section 12.2). The persisted state machine, resumable
stages and the gateway arrive in M4; here the whole run happens in one process.
"""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from rezerv_agents.agents.coder import run_coder
from rezerv_agents.agents.intake import assess_plan, assess_task
from rezerv_agents.agents.planner import render_plan_markdown, run_planner
from rezerv_agents.agents.reviewer import run_reviewer
from rezerv_agents.agents.tester import run_tester
from rezerv_agents.checks import (
    CheckRunner,
    TestReport,
    Verdict,
    baseline_verdict,
    fail_first_verdict,
    guard_changed_paths,
    new_results,
    pass_verdict,
    render_build_errors,
    render_failures,
)
from rezerv_agents.config import AgentRole, Settings
from rezerv_agents.domain.plan import Plan
from rezerv_agents.domain.repo_config import RepoConfig
from rezerv_agents.domain.results import CodeResult, ReviewIssue, TestResult
from rezerv_agents.domain.run import RunOutcome, RunReport, StageName, StageRecord
from rezerv_agents.domain.task import Task
from rezerv_agents.logs import get_logger
from rezerv_agents.policy import build_write_policy
from rezerv_agents.runtime.base import (
    AgentResult,
    AgentRuntime,
    AgentRuntimeError,
    BudgetExceededError,
    RunBudget,
    Usage,
    agent_budget,
)
from rezerv_agents.workspace import Workspace, WorkspaceError

EARLY_STOP_REPEATS = 3  # section 12.4
MAX_TESTER_ATTEMPTS = 2  # first try + one retry with the fail-first feedback (section 7.4)

_log = get_logger(__name__)


class ApprovalDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    action: Literal["approve", "revise", "stop"]
    feedback: str = ""


Approver = Callable[[Plan, str], Awaitable[ApprovalDecision]]
"""Shows the plan (as Markdown) to an engineer and returns their decision."""

Notifier = Callable[[str], None]


class StopRun(Exception):  # noqa: N818 - control flow, not an error
    def __init__(self, outcome: RunOutcome, reason: str) -> None:
        super().__init__(reason)
        self.outcome: RunOutcome = outcome
        self.reason = reason


def _ignore(_: str) -> None:
    return None


@dataclass
class Pipeline:
    runtime: AgentRuntime
    settings: Settings
    checks: CheckRunner
    approve: Approver
    notify: Notifier = _ignore
    _report: RunReport | None = field(default=None, init=False, repr=False)

    # ------------------------------------------------------------------ entry point

    async def run(self, workspace: Workspace, repo_config: RepoConfig, task: Task) -> RunReport:
        report = RunReport(
            run_id=workspace.run_id,
            task=task,
            workspace=str(workspace.path),
            branch=workspace.branch,
            base_sha=workspace.base_sha,
        )
        self._report = report
        log = _log.bind(run_id=workspace.run_id)
        try:
            await self._run(workspace, repo_config, task)
            report.outcome, report.reason = "done", "the Reviewer approved and all checks pass"
        except StopRun as stop:
            report.outcome, report.reason = stop.outcome, stop.reason
        except BudgetExceededError as exc:
            report.outcome, report.reason = "needs_human", f"budget exceeded: {exc}"
        except (AgentRuntimeError, WorkspaceError) as exc:
            report.outcome, report.reason = "failed", f"{type(exc).__name__}: {exc}"
        log.info(
            "run finished",
            extra={"outcome": report.outcome, "reason": report.reason, "cost_usd": report.cost_usd},
        )
        self.notify(f"[{report.run_id}] {report.outcome}: {report.reason}")
        return report

    # ------------------------------------------------------------------ helpers

    @property
    def report(self) -> RunReport:
        if self._report is None:
            raise RuntimeError("pipeline is not running")
        return self._report

    def _record(
        self,
        stage: StageName,
        ok: bool,
        summary: str,
        *,
        round_number: int = 0,
        started: float,
        result: AgentResult[Any] | None = None,
    ) -> None:
        self.report.stages.append(
            StageRecord(
                stage=stage,
                round=round_number,
                ok=ok,
                summary=summary,
                cost_usd=result.cost_usd if result else 0.0,
                turns=result.turns if result else 0,
                usage=result.usage if result else Usage(),
                duration_s=round(time.monotonic() - started, 1),
            )
        )
        mark = "ok" if ok else "FAILED"
        cost = f" (${result.cost_usd:.4f})" if result else ""
        label = f"{stage} {round_number}" if round_number else stage
        self.notify(f"[{self.report.run_id}] {label}: {mark}{cost} - {summary}")

    def _budget(self, repo_config: RepoConfig) -> RunBudget:
        remaining = repo_config.budget.max_cost_usd_per_run - self.report.cost_usd
        if remaining <= 0:
            raise StopRun(
                "needs_human",
                f"budget exceeded: ${self.report.cost_usd:.2f} spent of "
                f"${repo_config.budget.max_cost_usd_per_run:.2f}",
            )
        return agent_budget(repo_config, remaining)

    # ------------------------------------------------------------------ stages

    async def _run(self, workspace: Workspace, repo_config: RepoConfig, task: Task) -> None:
        self._intake(task, repo_config)
        baseline = await self._baseline()
        plan = await self._plan(workspace, repo_config, task)
        tests, failures, tester_commit = await self._test(workspace, repo_config, task, plan, baseline)
        await self._code_and_review(workspace, repo_config, task, plan, tests, failures, tester_commit)

    def _intake(self, task: Task, repo_config: RepoConfig) -> None:
        started = time.monotonic()
        intake = assess_task(task, repo_config)
        self.report.intake = intake
        ok = intake.decision == "proceed"
        self._record("intake", ok, f"{intake.decision}: {'; '.join(intake.reasons)}", started=started)
        if not ok:
            raise StopRun("manual_only", f"intake decided {intake.decision}: {'; '.join(intake.reasons)}")

    async def _baseline(self) -> TestReport:
        started = time.monotonic()
        build = await self.checks.build()
        report = await self.checks.tests() if build.ok else TestReport(ok=False)
        verdict = baseline_verdict(build, report)
        summary = report.counts() if verdict.ok else f"{verdict.reason}\n{verdict.feedback}".strip()
        self._record("baseline", verdict.ok, summary, started=started)
        if not verdict.ok:
            raise StopRun("needs_human", f"base branch is not green: {verdict.reason}")
        return report

    async def _plan(self, workspace: Workspace, repo_config: RepoConfig, task: Task) -> Plan:
        feedback: str | None = None
        previous: Plan | None = None
        attempt = 0
        while True:
            attempt += 1
            started = time.monotonic()
            result = await run_planner(
                runtime=self.runtime,
                settings=self.settings,
                workspace=workspace.path,
                repo_config=repo_config,
                task=task,
                feedback=feedback,
                previous_plan=previous,
                budget=self._budget(repo_config),
            )
            plan = result.output
            self.report.plan = plan
            self._record("planning", True, plan.summary, round_number=attempt, started=started, result=result)

            check = assess_plan(plan, task, repo_config)
            if check.decision != "proceed":
                self.report.intake = check
                raise StopRun("manual_only", f"the plan {check.decision}: {'; '.join(check.reasons)}")

            decision = await self.approve(plan, render_plan_markdown(plan, title=task.title))
            if decision.action == "approve":
                return plan
            if decision.action == "stop":
                raise StopRun("cancelled", "the engineer stopped the run at plan approval")
            feedback, previous = decision.feedback or "Please revise the plan.", plan

    async def _test(
        self,
        workspace: Workspace,
        repo_config: RepoConfig,
        task: Task,
        plan: Plan,
        baseline: TestReport,
    ) -> tuple[TestResult, str, str]:
        tester_policy = build_write_policy(AgentRole.TESTER, workspace.path, repo_config)
        feedback: str | None = None
        for attempt in range(1, MAX_TESTER_ATTEMPTS + 1):
            started = time.monotonic()
            result = await run_tester(
                runtime=self.runtime,
                settings=self.settings,
                workspace=workspace.path,
                repo_config=repo_config,
                task=task,
                plan=plan,
                budget=self._budget(repo_config),
                check_feedback=feedback,
            )
            tests = result.output
            self.report.tests = tests
            self._record(
                "testing",
                True,
                f"{len(tests.tests_added)} test(s): " + ", ".join(t.name for t in tests.tests_added),
                round_number=attempt,
                started=started,
                result=result,
            )

            started = time.monotonic()
            changed = [c.path for c in await workspace.changed_files()]
            problems = guard_changed_paths(changed, tester_policy, repo_config.risk.manual_only)
            if problems:
                self._record("fail_first", False, "; ".join(problems), round_number=attempt, started=started)
                raise StopRun(
                    "needs_human", "the Tester changed files it may not change: " + "; ".join(problems)
                )

            report = await self.checks.tests()
            verdict = fail_first_verdict(
                report=report,
                baseline=baseline,
                tests_added=tests.tests_added,
                task_type=task.task_type,
                tester_paths=changed,
            )
            self._record("fail_first", verdict.ok, verdict.reason, round_number=attempt, started=started)
            if verdict.ok:
                commit = await workspace.commit(
                    AgentRole.TESTER,
                    "add tests for " + ", ".join(ac.id for ac in plan.acceptance_criteria),
                )
                if commit is None:
                    raise StopRun("needs_human", "the Tester reported tests but changed no files")
                self.report.commits.append(commit)
                return tests, _initial_failures(report, baseline), commit
            feedback = f"{verdict.reason}\n{verdict.feedback}".strip()
        raise StopRun(
            "needs_human", f"fail-first check failed after {MAX_TESTER_ATTEMPTS} attempts: {feedback}"
        )

    async def _code_and_review(
        self,
        workspace: Workspace,
        repo_config: RepoConfig,
        task: Task,
        plan: Plan,
        tests: TestResult,
        failures: str,
        tester_commit: str,
    ) -> None:
        coder_policy = build_write_policy(AgentRole.CODER, workspace.path, repo_config)
        max_rounds = 1 + repo_config.budget.max_review_rounds
        seen: Counter[str] = Counter()
        review_issues: list[ReviewIssue] = []
        check_feedback: str | None = None
        last_problem = ""
        for round_number in range(1, max_rounds + 1):
            started = time.monotonic()
            result = await run_coder(
                runtime=self.runtime,
                settings=self.settings,
                workspace=workspace.path,
                repo_config=repo_config,
                task=task,
                plan=plan,
                tests=tests,
                failures=failures,
                round_number=round_number,
                budget=self._budget(repo_config),
                review_issues=review_issues,
                check_feedback=check_feedback,
            )
            code: CodeResult = result.output
            self._record(
                "coding", True, code.summary, round_number=round_number, started=started, result=result
            )

            started = time.monotonic()
            changed = [c.path for c in await workspace.changed_files(since=tester_commit)]
            problems = guard_changed_paths(changed, coder_policy, repo_config.risk.manual_only)
            if problems:
                self._record("checks", False, "; ".join(problems), round_number=round_number, started=started)
                raise StopRun(
                    "needs_human", "the Coder changed files it may not change: " + "; ".join(problems)
                )
            commit = await workspace.commit(AgentRole.CODER, code.summary)
            if commit is not None:
                self.report.commits.append(commit)

            verdict, check_results = await self._post_code_checks(tests)
            self._record("checks", verdict.ok, verdict.reason, round_number=round_number, started=started)
            if not verdict.ok:
                signature = verdict.signature or verdict.reason
                seen[signature] += 1
                if seen[signature] >= EARLY_STOP_REPEATS:
                    raise StopRun(
                        "needs_human",
                        f"early stop: the same failure repeated {EARLY_STOP_REPEATS} times "
                        f"({verdict.reason})",
                    )
                check_feedback = f"{verdict.reason}\n{verdict.feedback}".strip()
                failures = ""
                last_problem = f"checks still failing: {verdict.reason}"
                continue  # keep any pending review issues for the next round

            started = time.monotonic()
            review_result = await run_reviewer(
                runtime=self.runtime,
                settings=self.settings,
                workspace=workspace.path,
                repo_config=repo_config,
                task=task,
                plan=plan,
                diff=await workspace.diff(),
                check_results=check_results,
                round_number=round_number,
                budget=self._budget(repo_config),
            )
            review = review_result.output
            self.report.review = review
            self._record(
                "reviewing",
                review.verdict == "approve",
                f"{review.verdict}: {review.summary}",
                round_number=round_number,
                started=started,
                result=review_result,
            )
            if review.verdict == "approve":
                return
            review_issues = list(review.issues)
            check_feedback = None
            failures = ""
            last_problem = f"the Reviewer still requests changes ({len(review.issues)} issue(s))"
        raise StopRun(
            "needs_human",
            f"review rounds exhausted ({repo_config.budget.max_review_rounds} rounds after the first): "
            f"{last_problem}",
        )

    async def _post_code_checks(self, tests: TestResult) -> tuple[Verdict, str]:
        """Checks 1, 3 and 4 (section 7.4). Returns the verdict and a summary for the Reviewer."""
        build = await self.checks.build()
        if not build.ok:
            return pass_verdict(build=build, report=None, tests_added=tests.tests_added, static=None), ""
        report = await self.checks.tests()
        first = pass_verdict(build=build, report=report, tests_added=tests.tests_added, static=None)
        if not first.ok:
            return first, ""
        static = await self.checks.static_checks()
        verdict = pass_verdict(build=build, report=report, tests_added=tests.tests_added, static=static)
        summary = "\n".join(
            [
                "Build: passed",
                f"Tests: {report.counts()}",
                "New tests (all passing): " + ", ".join(t.name for t in tests.tests_added),
                "Static checks: " + ("passed" if static.ok else "FAILED"),
            ]
        )
        return verdict, summary


def _initial_failures(report: TestReport, baseline: TestReport) -> str:
    """What the Coder is told first: the new tests' failures (or, for features, the compile errors)."""
    if report.build_errors:
        return "The new tests do not compile yet (the API they use does not exist):\n" + render_build_errors(
            report.build_errors
        )
    return render_failures([r for r in new_results(report, baseline) if r.outcome == "failed"])
