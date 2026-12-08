"""Stages of a run as resumable jobs (BUILD_SPEC.md sections 5, 7.4, 12.4).

Each job runs one stage, reading everything it needs from the database (plan, earlier stage results, the run's
workspace on disk), and ends with one atomic ``Change``: stage results, state transitions (with audit events)
and the next job. Nothing waits in memory, so a run can sit at ``AWAITING_APPROVAL`` for days and resume in a
new process.

    job       starts in  does                                                   ends in
    intake    RECEIVED   workspace, intake rules, baseline build + tests        PLANNING (+plan), MANUAL_ONLY
    plan      PLANNING   Planner (with engineer feedback on revise)             AWAITING_APPROVAL
    (human)   AWAITING_  approve: APPROVED (+test), revise: PLANNING (+plan), stop: CANCELLED
    test      APPROVED   Tester + fail-first check (one retry), commit          CODING (+code 1)
    code n    CODING     Coder round n, guard, commit, build/tests/static       REVIEWING (+review n),
                                                                            CODING (+code n+1)
    review n  REVIEWING  Reviewer                                               DONE (local run),
                                                                            REVIEWING (+publish),
                                                                            CODING (+code n+1)
    publish   REVIEWING  push agent/* branch, open the draft PR or update it   PR_OPEN
    (human)   PR_OPEN    `/agent fix`: CODING (+code, a new cycle); merged: DONE; closed: CANCELLED

GitHub runs (``--repo owner/name``, one of ``github.repos``) are cloned with an installation token and end
in ``PR_OPEN``; local-path runs end in ``DONE`` with a local branch, as before.

Any stage may end in NEEDS_HUMAN (budget, early stop, rounds exhausted, guard, interrupted, push rejected,
GitHub errors) or FAILED (agent or workspace errors). Each cycle (the first, then each `/agent fix`) has at
most ``1 + max_review_rounds`` Coder rounds; the same failure 3 times in a run stops early.
Hand-offs between agents are structured outputs from ``stage_results``, never transcripts (section 12.2).
"""

from __future__ import annotations

import asyncio
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from rezerv_agents.agents.coder import run_coder
from rezerv_agents.agents.context import areas_for_package, complete_package, run_context
from rezerv_agents.agents.intake import assess_context, assess_plan, assess_task
from rezerv_agents.agents.planner import run_planner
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
from rezerv_agents.db.store import Change, NewStageResult, RunStore
from rezerv_agents.domain.plan import Plan
from rezerv_agents.domain.repo_config import RepoConfig, RepoConfigError, load_repo_config
from rezerv_agents.domain.results import CodeResult, ContextPackage, Review, ReviewIssue, TestResult
from rezerv_agents.domain.run import Job, JobKind, Run, StageName, StageResult
from rezerv_agents.gateway.store import GatewayStore
from rezerv_agents.integrations.github import GitHubError, PullRequest, clone_url
from rezerv_agents.knowledge.base import KnowledgeBase
from rezerv_agents.knowledge.index import KnowledgeError, install_index, read_index
from rezerv_agents.knowledge.summaries import ensure_summaries, folder_of, render_overview
from rezerv_agents.logs import get_logger
from rezerv_agents.policy import build_write_policy, matches_deny
from rezerv_agents.reporting import pr_title, render_fix_comment, render_pr_body
from rezerv_agents.rules import load_rules
from rezerv_agents.runtime.base import (
    AgentResult,
    AgentRuntime,
    AgentRuntimeError,
    BudgetExceededError,
    RunBudget,
    Usage,
    agent_budget,
)
from rezerv_agents.runtime.subprocess import GatewayCredentials, SubprocessRuntime
from rezerv_agents.statemachine import InvalidTransitionError, RunState
from rezerv_agents.workspace import (
    BranchDivergedError,
    PushRejectedError,
    Workspace,
    WorkspaceError,
)

EARLY_STOP_REPEATS = 3  # section 12.4
MAX_TESTER_ATTEMPTS = 2  # first try + one retry with the fail-first feedback (section 7.4)

_log = get_logger(__name__)

Notifier = Callable[[str], None]
ChecksFactory = Callable[[Path, RepoConfig, Settings], CheckRunner]

JOB_STAGE: dict[JobKind, StageName] = {
    "intake": "intake",
    "context": "context",
    "plan": "planning",
    "test": "testing",
    "code": "coding",
    "review": "reviewing",
    "publish": "publish",
}

EXPECTED_STATE: dict[JobKind, RunState] = {
    "intake": RunState.RECEIVED,
    "context": RunState.CONTEXT,
    "plan": RunState.PLANNING,
    "test": RunState.APPROVED,
    "code": RunState.CODING,
    "review": RunState.REVIEWING,
    "publish": RunState.REVIEWING,
}


def _ignore(_: str) -> None:
    return None


@dataclass(frozen=True)
class GatewayAccess:
    """The LLM gateway as stage jobs see it: where it listens, and its token store."""

    base_url: str
    store: GatewayStore


class GitHubApi(Protocol):
    """What stage jobs need from GitHub (``integrations.github.GitHubClient``; a fake in tests)."""

    async def git_env(self, repo: str) -> dict[str, str]: ...

    async def create_draft_pr(
        self, repo: str, *, head: str, base: str, title: str, body: str
    ) -> PullRequest: ...

    async def find_open_pr(self, repo: str, *, head: str) -> PullRequest | None: ...

    async def update_pr_body(self, repo: str, number: int, body: str) -> None: ...

    async def comment(self, repo: str, number: int, body: str) -> None: ...


@dataclass
class Services:
    """What stage jobs need besides the store. Passed explicitly (no global state).

    With a ``SubprocessRuntime`` (real agents) a ``gateway`` is required: each job gets its own gateway token,
    revoked when the job ends. Other runtimes (``FakeRuntime`` in tests) are used as they are.
    """

    settings: Settings
    runtime: AgentRuntime | SubprocessRuntime
    checks_factory: ChecksFactory
    notify: Notifier = _ignore
    gateway: GatewayAccess | None = None
    github: GitHubApi | None = None  # required for runs on a GitHub repo (section 8.2)
    knowledge: KnowledgeBase | None = None  # M9: None turns the context stage off


class StopRun(Exception):  # noqa: N818 - control flow, not an error
    def __init__(self, to: RunState, reason: str) -> None:
        super().__init__(reason)
        self.to = to
        self.reason = reason


@dataclass
class JobContext:
    run: Run
    job: Job
    store: RunStore
    services: Services
    spent_before: float
    results: list[NewStageResult] = field(default_factory=list)
    new_plan: Plan | None = None
    token: str | None = None
    _workspace: Workspace | None = None
    _repo_config: RepoConfig | None = None
    _runtime: AgentRuntime | None = None

    # ------------------------------------------------------------------ agents

    async def agent_runtime(self) -> AgentRuntime:
        """The runtime for this job's agents. Real agents get a gateway token for this job only."""
        if self._runtime is not None:
            return self._runtime
        runtime, gateway = self.services.runtime, self.services.gateway
        if not isinstance(runtime, SubprocessRuntime):
            self._runtime = runtime
            return runtime
        if gateway is None:
            raise AgentRuntimeError("agents run only through the LLM gateway, and no gateway is running")
        token = await gateway.store.issue(
            run_id=self.run.id,
            job_id=self.job.id,
            stage=JOB_STAGE[self.job.kind],
            run_limit_usd=self.repo_config.budget.max_cost_usd_per_run,
        )
        self.token = token
        bound = runtime.bind(
            GatewayCredentials(base_url=gateway.base_url, token=token), lambda: gateway.store.totals(token)
        )
        self._runtime = bound
        return bound

    async def gateway_refusal(self) -> str | None:
        """Why the gateway refused this job's calls (budget, kill switch), if it did."""
        gateway = self.services.gateway
        if gateway is None or self.token is None:
            return None
        return await gateway.store.refusal(self.token)

    async def revoke_token(self) -> None:
        gateway = self.services.gateway
        if gateway is not None and self.token is not None:
            await gateway.store.revoke(self.token)

    # ------------------------------------------------------------------ GitHub

    def github_repo(self) -> str | None:
        """``owner/name`` if this run works on a configured GitHub repo, else None (a local path)."""
        settings = self.services.settings.github
        return self.run.repo if settings.is_github_repo(self.run.repo) else None

    def github(self) -> GitHubApi:
        if self.services.github is None:  # a setup error, not something a person can fix on the PR
            raise StopRun(
                RunState.FAILED, f"{self.run.repo} is a GitHub repo, but GitHub is not set up in this process"
            )
        return self.services.github

    async def git_auth(self) -> dict[str, str] | None:
        repo = self.github_repo()
        return await self.github().git_env(repo) if repo else None

    async def fix_instruction(self, number: int | None) -> str | None:
        if not number:
            return None
        for result in await self.store.stage_results(self.run.id, "fix_request"):
            if result.attempt == number and result.output:
                return str(result.output.get("instruction", ""))
        raise StopRun(RunState.FAILED, f"/agent fix #{number} not found")

    # ------------------------------------------------------------------ workspace and config

    @property
    def workspace(self) -> Workspace:
        if self._workspace is None:
            run = self.run
            if not (run.workspace and run.branch and run.base_sha):
                raise WorkspaceError(f"{run.id} has no workspace yet")
            self._workspace = Workspace.open(
                path=Path(run.workspace),
                run_id=run.id,
                branch=run.branch,
                base_sha=run.base_sha,
                git=self.services.settings.git,
            )
        return self._workspace

    @property
    def repo_config(self) -> RepoConfig:
        if self._repo_config is None:
            self._repo_config = load_repo_config(self.workspace.path)
        return self._repo_config

    def checks(self) -> CheckRunner:
        return self.services.checks_factory(self.workspace.path, self.repo_config, self.services.settings)

    # ------------------------------------------------------------------ accounting

    @property
    def spent(self) -> float:
        return self.spent_before + sum(r.cost_usd for r in self.results)

    def budget(self) -> RunBudget:
        cap = self.repo_config.budget.max_cost_usd_per_run
        remaining = cap - self.spent
        if remaining <= 0:
            raise StopRun(RunState.NEEDS_HUMAN, f"budget exceeded: ${self.spent:.2f} spent of ${cap:.2f}")
        return agent_budget(self.repo_config, remaining)

    def record(
        self,
        stage: StageName,
        ok: bool,
        summary: str,
        *,
        attempt: int = 0,
        started: float,
        result: AgentResult[Any] | None = None,
        output: dict[str, Any] | None = None,
        ground_truth: dict[str, Any] | None = None,
    ) -> None:
        elapsed = time.monotonic() - started
        self.results.append(
            NewStageResult(
                stage=stage,
                status="ok" if ok else "failed",
                summary=summary,
                started_at=datetime.fromtimestamp(time.time() - elapsed, UTC),
                attempt=attempt,
                output=output if output is not None else (result.output.model_dump() if result else None),
                ground_truth=ground_truth,
                cost_usd=result.cost_usd if result else 0.0,
                turns=result.turns if result else 0,
                usage=result.usage if result else Usage(),
            )
        )
        mark = "ok" if ok else "FAILED"
        cost = f" (${result.cost_usd:.4f})" if result else ""
        label = f"{stage} {attempt}" if attempt else stage
        self.services.notify(f"[{self.run.id}] {label}: {mark}{cost} - {summary}")

    # ------------------------------------------------------------------ earlier results

    async def latest(self, stage: StageName, *, ok: bool | None = None) -> StageResult | None:
        results = await self.store.stage_results(self.run.id, stage)
        if ok is not None:
            results = [r for r in results if r.ok == ok]
        return results[-1] if results else None

    async def approved_plan(self) -> Plan:
        approved = [p for p in await self.store.plans(self.run.id) if p.approved_by]
        if not approved:
            raise StopRun(RunState.FAILED, "no approved plan found")
        return approved[-1].plan


# --------------------------------------------------------------------------------------------------
# Stage handlers
# --------------------------------------------------------------------------------------------------


async def handle_intake(ctx: JobContext) -> Change:
    run = await ctx.store.transition(ctx.run.id, RunState.INTAKE, reason="intake started")
    ctx.run = run
    started = time.monotonic()
    workspace: Workspace | None = None
    if ctx.github_repo() is None:
        source_config = load_repo_config(Path(run.repo))
    else:
        workspace, source_config = await _clone_github_repo(ctx)
    intake = assess_task(run.task, source_config)
    ctx.record(
        "intake",
        intake.decision == "proceed",
        f"{intake.decision}: {'; '.join(intake.reasons)}",
        started=started,
        output=intake.model_dump(),
    )
    if intake.decision != "proceed":
        if workspace is not None:
            await workspace.remove()
        raise StopRun(RunState.MANUAL_ONLY, f"intake decided {intake.decision}: {'; '.join(intake.reasons)}")

    if workspace is None:
        workspace = await Workspace.create(
            source=run.repo,
            run_id=run.id,
            title=run.task.title,
            base_branch=source_config.base_branch,
            workspaces_dir=ctx.services.settings.workspaces_dir,
            git=ctx.services.settings.git,
        )
    ctx.run = await ctx.store.apply(
        run.id,
        Change(
            run_fields={
                "workspace": str(workspace.path),
                "branch": workspace.branch,
                "base_sha": workspace.base_sha,
                "risk": intake.risk,
            }
        ),
    )
    ctx._workspace = workspace

    started = time.monotonic()
    checks = ctx.checks()
    build = await checks.build()
    report = await checks.tests() if build.ok else TestReport(ok=False)
    verdict = baseline_verdict(build, report)
    summary = report.counts() if verdict.ok else f"{verdict.reason}\n{verdict.feedback}".strip()
    ctx.record("baseline", verdict.ok, summary, started=started, ground_truth={"report": report.model_dump()})
    if not verdict.ok:
        raise StopRun(RunState.NEEDS_HUMAN, f"base branch is not green: {verdict.reason}")
    if ctx.services.knowledge is None:
        return Change(
            transitions=[
                (RunState.CONTEXT, "intake passed; base branch is green"),
                (RunState.PLANNING, "context step is off (knowledge layer disabled)"),
            ],
            next_job=("plan", {}),
        )
    return Change(
        transitions=[(RunState.CONTEXT, "intake passed; base branch is green")], next_job=("context", {})
    )


async def handle_context(ctx: JobContext) -> Change:
    """M9: symbol index, folder summaries, then the Context agent's package and the manual-only check.

    If the index cannot be built (no .NET SDK, indexer error), the run goes on to planning without context, as
    before M9: the knowledge layer saves tokens but is not required for correctness.
    """
    knowledge = ctx.services.knowledge
    if knowledge is None:  # turned off after the job was queued
        return Change(transitions=[(RunState.PLANNING, "context step is off")], next_job=("plan", {}))
    run, workspace, config = ctx.run, ctx.workspace, ctx.repo_config
    settings = ctx.services.settings
    started = time.monotonic()
    try:
        index_file = await knowledge.index_file(repo=run.repo, root=workspace.path, sha=workspace.base_sha)
        install_index(workspace.path, index_file)
        index = read_index(index_file, max_bytes=settings.knowledge.max_index_bytes)
    except KnowledgeError as exc:
        ctx.record("index", False, f"no symbol index: {exc}", started=started)
        return Change(
            transitions=[(RunState.PLANNING, "context step skipped: no symbol index")], next_job=("plan", {})
        )
    ctx.record(
        "index",
        True,
        f"{len(index.files)} files, {len(index.symbols)} symbols",
        started=started,
        output={"files": len(index.files), "symbols": len(index.symbols), "sha": workspace.base_sha},
    )

    blocked = build_write_policy(AgentRole.CONTEXT, workspace.path, config).blocked

    def visible(path: str) -> bool:
        return matches_deny(path, blocked) is None

    runtime = await ctx.agent_runtime()
    started = time.monotonic()
    outcome = await ensure_summaries(
        repo=run.repo,
        index=index,
        cache=knowledge,
        runtime=runtime,
        settings=settings,
        workspace=workspace.path,
        repo_config=config,
        visible=visible,
        remaining_usd=ctx.budget().max_cost_usd,
    )
    for number, summary_result in enumerate(outcome.results, start=1):
        ctx.record(
            "summaries",
            True,
            f"{len(summary_result.output.summaries)} folders summarised",
            attempt=number,
            started=started,
            result=summary_result,
        )
    max_chars = settings.knowledge.max_overview_chars
    overview = render_overview(index, outcome.summaries, visible, max_chars=max_chars)

    started = time.monotonic()
    budget = ctx.budget()
    result = await run_context(
        runtime=runtime,
        settings=settings,
        workspace=workspace.path,
        repo_config=config,
        task=run.task,
        overview=overview,
        budget=RunBudget(
            max_turns=budget.max_turns,
            max_cost_usd=min(budget.max_cost_usd, settings.knowledge.context_max_cost_usd),
        ),
    )
    paths = [f.path for f in result.output.relevant_files]
    package = complete_package(
        result.output,
        rules=load_rules(workspace.path, config, areas_for_package(result.output, run.task, config)),
        similar=await ctx.store.similar_runs(run.repo, paths, exclude=run.id),
    )
    planner_overview = render_overview(
        index,
        outcome.summaries,
        visible,
        max_chars=max_chars,
        focus=sorted({folder_of(p) for p in paths}),
    )
    ctx.record(
        "context",
        True,
        f"{len(package.relevant_files)} relevant files, {len(package.symbols)} symbols",
        started=started,
        result=result,
        output={
            "package": package.model_dump(),
            "overview": planner_overview,
            "folders_without_summary": outcome.missing,
        },
    )
    check = assess_context(package, run.task, config)
    if check.decision != "proceed":
        raise StopRun(
            RunState.NEEDS_HUMAN, f"the context step found {check.decision}: {'; '.join(check.reasons)}"
        )
    return Change(transitions=[(RunState.PLANNING, "context ready")], next_job=("plan", {}))


async def _context_for_planner(ctx: JobContext) -> tuple[ContextPackage | None, str | None]:
    latest = await ctx.latest("context", ok=True)
    if latest is None or not latest.output or "package" not in latest.output:
        return None, None
    overview = latest.output.get("overview")
    return ContextPackage.model_validate(latest.output["package"]), overview if isinstance(
        overview, str
    ) else None


async def handle_plan(ctx: JobContext) -> Change:
    run = ctx.run
    versions = await ctx.store.plans(run.id)
    previous = versions[-1] if versions else None
    context, overview = await _context_for_planner(ctx)
    started = time.monotonic()
    result = await run_planner(
        runtime=await ctx.agent_runtime(),
        settings=ctx.services.settings,
        workspace=ctx.workspace.path,
        repo_config=ctx.repo_config,
        task=run.task,
        feedback=previous.feedback if previous else None,
        previous_plan=previous.plan if previous else None,
        budget=ctx.budget(),
        context=context,
        overview=overview,
    )
    plan = result.output
    ctx.new_plan = plan
    version = len(versions) + 1
    ctx.record("planning", True, plan.summary, attempt=version, started=started, result=result)
    check = assess_plan(plan, run.task, ctx.repo_config)
    if check.decision != "proceed":
        raise StopRun(RunState.NEEDS_HUMAN, f"the plan {check.decision}: {'; '.join(check.reasons)}")
    return Change(transitions=[(RunState.AWAITING_APPROVAL, f"plan v{version} ready for approval")])


async def handle_test(ctx: JobContext) -> Change:
    ctx.run = await ctx.store.transition(ctx.run.id, RunState.TESTING, reason="testing started")
    run, workspace, repo_config = ctx.run, ctx.workspace, ctx.repo_config
    plan = await ctx.approved_plan()
    baseline_result = await ctx.latest("baseline", ok=True)
    if baseline_result is None or baseline_result.ground_truth is None:
        raise StopRun(RunState.FAILED, "no baseline test report found")
    baseline = TestReport.model_validate(baseline_result.ground_truth["report"])
    tester_policy = build_write_policy(AgentRole.TESTER, workspace.path, repo_config)
    checks = ctx.checks()

    feedback: str | None = None
    for attempt in range(1, MAX_TESTER_ATTEMPTS + 1):
        started = time.monotonic()
        result = await run_tester(
            runtime=await ctx.agent_runtime(),
            settings=ctx.services.settings,
            workspace=workspace.path,
            repo_config=repo_config,
            task=run.task,
            plan=plan,
            budget=ctx.budget(),
            check_feedback=feedback,
        )
        tests = result.output
        ctx.record(
            "testing",
            True,
            f"{len(tests.tests_added)} test(s): " + ", ".join(t.name for t in tests.tests_added),
            attempt=attempt,
            started=started,
            result=result,
        )

        started = time.monotonic()
        changed = [c.path for c in await workspace.changed_files()]
        problems = guard_changed_paths(changed, tester_policy, repo_config.risk.manual_only)
        if problems:
            ctx.record("fail_first", False, "; ".join(problems), attempt=attempt, started=started)
            raise StopRun(
                RunState.NEEDS_HUMAN, "the Tester changed files it may not change: " + "; ".join(problems)
            )
        report = await checks.tests()
        verdict = fail_first_verdict(
            report=report,
            baseline=baseline,
            tests_added=tests.tests_added,
            task_type=run.task.task_type,
            tester_paths=changed,
        )
        if verdict.ok:
            commit = await workspace.commit(
                AgentRole.TESTER, "add tests for " + ", ".join(ac.id for ac in plan.acceptance_criteria)
            )
            if commit is None:
                ctx.record("fail_first", False, "no files changed", attempt=attempt, started=started)
                raise StopRun(RunState.NEEDS_HUMAN, "the Tester reported tests but changed no files")
            ctx.record(
                "fail_first",
                True,
                verdict.reason,
                attempt=attempt,
                started=started,
                ground_truth={"commit": commit, "initial_failures": _initial_failures(report, baseline)},
            )
            return Change(
                transitions=[(RunState.CODING, "new tests fail before the change")],
                next_job=("code", {"round": 1}),
            )
        ctx.record(
            "fail_first",
            False,
            verdict.reason,
            attempt=attempt,
            started=started,
            ground_truth={"feedback": verdict.feedback},
        )
        feedback = f"{verdict.reason}\n{verdict.feedback}".strip()
    raise StopRun(
        RunState.NEEDS_HUMAN, f"fail-first check failed after {MAX_TESTER_ATTEMPTS} attempts: {feedback}"
    )


async def handle_code(ctx: JobContext) -> Change:
    cycle = Cycle.of(ctx.job.payload)
    round_number = cycle.round
    fix_instruction = await ctx.fix_instruction(cycle.fix)
    if cycle.fix and round_number == cycle.first_round:
        cycle = cycle.with_since(await _sync_branch_for_fix(ctx))
    run, workspace, repo_config = ctx.run, ctx.workspace, ctx.repo_config
    max_rounds = cycle.first_round + repo_config.budget.max_review_rounds
    plan = await ctx.approved_plan()
    tests_result = await ctx.latest("testing")
    fail_first = await ctx.latest("fail_first", ok=True)
    if (
        tests_result is None
        or tests_result.output is None
        or fail_first is None
        or fail_first.ground_truth is None
    ):
        raise StopRun(RunState.FAILED, "no accepted tests found")
    tests = TestResult.model_validate(tests_result.output)
    # The guard checks what the Coder changed: since the Tester's commit, or in a fix cycle since the branch
    # head the cycle started from (so commits a person pushed to the branch are not blamed on the Coder).
    guard_since = cycle.since or str(fail_first.ground_truth["commit"])

    all_checks = await ctx.store.stage_results(run.id, "checks")
    previous_check = next((c for c in reversed(all_checks) if c.attempt == round_number - 1), None)
    check_feedback = None
    if previous_check is not None and not previous_check.ok and previous_check.ground_truth:
        check_feedback = (
            f"{previous_check.summary}\n{previous_check.ground_truth.get('feedback', '')}".strip()
        )
    last_review = await ctx.latest("reviewing")
    review_issues: list[ReviewIssue] = []
    if last_review is not None and last_review.output is not None:
        review = Review.model_validate(last_review.output)
        if review.verdict == "request_changes":
            review_issues = list(review.issues)
    failures = str(fail_first.ground_truth.get("initial_failures", "")) if round_number == 1 else ""

    started = time.monotonic()
    result = await run_coder(
        runtime=await ctx.agent_runtime(),
        settings=ctx.services.settings,
        workspace=workspace.path,
        repo_config=repo_config,
        task=run.task,
        plan=plan,
        tests=tests,
        failures=failures,
        round_number=round_number,
        budget=ctx.budget(),
        review_issues=review_issues,
        check_feedback=check_feedback,
        fix_instruction=fix_instruction,
    )
    code: CodeResult = result.output

    coder_policy = build_write_policy(AgentRole.CODER, workspace.path, repo_config)
    changed = [c.path for c in await workspace.changed_files(since=guard_since)]
    problems = guard_changed_paths(changed, coder_policy, repo_config.risk.manual_only)
    if problems:
        ctx.record("coding", False, "; ".join(problems), attempt=round_number, started=started, result=result)
        raise StopRun(
            RunState.NEEDS_HUMAN, "the Coder changed files it may not change: " + "; ".join(problems)
        )
    commit = await workspace.commit(AgentRole.CODER, code.summary)
    ctx.record(
        "coding",
        True,
        code.summary,
        attempt=round_number,
        started=started,
        result=result,
        ground_truth={"commit": commit},
    )

    started = time.monotonic()
    verdict, check_results = await _post_code_checks(ctx.checks(), tests)
    ctx.record(
        "checks",
        verdict.ok,
        verdict.reason,
        attempt=round_number,
        started=started,
        ground_truth={
            "feedback": verdict.feedback,
            "signature": verdict.signature,
            "check_results": check_results,
        },
    )
    if verdict.ok:
        return Change(
            transitions=[(RunState.REVIEWING, f"round {round_number}: all checks pass")],
            next_job=("review", cycle.payload()),
        )
    seen = Counter(str((c.ground_truth or {}).get("signature") or c.summary) for c in all_checks if not c.ok)
    seen[verdict.signature or verdict.reason] += 1
    if seen[verdict.signature or verdict.reason] >= EARLY_STOP_REPEATS:
        raise StopRun(
            RunState.NEEDS_HUMAN,
            f"early stop: the same failure repeated {EARLY_STOP_REPEATS} times ({verdict.reason})",
        )
    if round_number + 1 > max_rounds:
        raise StopRun(
            RunState.NEEDS_HUMAN,
            f"review rounds exhausted ({repo_config.budget.max_review_rounds} rounds after the first): "
            f"checks still failing: {verdict.reason}",
        )
    return Change(next_job=("code", cycle.next_round().payload()))


async def handle_review(ctx: JobContext) -> Change:
    run, workspace, repo_config = ctx.run, ctx.workspace, ctx.repo_config
    cycle = Cycle.of(ctx.job.payload)
    round_number = cycle.round
    plan = await ctx.approved_plan()
    checks = await ctx.latest("checks", ok=True)
    check_results = str((checks.ground_truth or {}).get("check_results", "")) if checks else ""
    started = time.monotonic()
    result = await run_reviewer(
        runtime=await ctx.agent_runtime(),
        settings=ctx.services.settings,
        workspace=workspace.path,
        repo_config=repo_config,
        task=run.task,
        plan=plan,
        diff=await workspace.diff(),
        check_results=check_results,
        round_number=round_number,
        budget=ctx.budget(),
        fix_instruction=await ctx.fix_instruction(cycle.fix),
    )
    review = result.output
    ctx.record(
        "reviewing",
        review.verdict == "approve",
        f"{review.verdict}: {review.summary}",
        attempt=round_number,
        started=started,
        result=result,
    )
    if review.verdict == "approve":
        if ctx.github_repo() is not None:
            return Change(next_job=("publish", cycle.payload()))
        return Change(
            transitions=[
                (RunState.DONE, "local run: branch ready; the Reviewer approved and all checks pass")
            ]
        )
    if round_number + 1 > cycle.first_round + repo_config.budget.max_review_rounds:
        raise StopRun(
            RunState.NEEDS_HUMAN,
            f"review rounds exhausted ({repo_config.budget.max_review_rounds} rounds after the first): "
            f"the Reviewer still requests changes ({len(review.issues)} issue(s))",
        )
    return Change(
        transitions=[(RunState.CODING, f"the Reviewer requested changes ({len(review.issues)} issue(s))")],
        next_job=("code", cycle.next_round().payload()),
    )


async def handle_publish(ctx: JobContext) -> Change:
    """Push the branch and open the draft PR (or, after `/agent fix`, update it). Section 8.2."""
    run, workspace = ctx.run, ctx.workspace
    repo = ctx.github_repo()
    if repo is None:
        raise StopRun(RunState.FAILED, f"{run.repo} is not a GitHub repo; nothing to publish")
    github = ctx.github()
    cycle = Cycle.of(ctx.job.payload)
    started = time.monotonic()
    sha = await workspace.push(auth_env=await ctx.git_auth())
    versions = [v for v in await ctx.store.plans(run.id) if v.approved_by]
    if not versions:
        raise StopRun(RunState.FAILED, "no approved plan found")
    results = await ctx.store.stage_results(run.id)
    body = render_pr_body(run, versions[-1].plan, versions[-1].approved_by, results)

    number = run.pr_number
    if number is None:
        existing = await github.find_open_pr(repo, head=workspace.branch)
        if existing is None:
            pr = await github.create_draft_pr(
                repo, head=workspace.branch, base=ctx.repo_config.base_branch, title=pr_title(run), body=body
            )
            ctx.record(
                "publish",
                True,
                f"draft PR #{pr.number} opened: {pr.url}",
                started=started,
                ground_truth={"sha": sha, "pr": pr.number, "url": pr.url},
            )
            return Change(
                run_fields={"pr_number": pr.number},
                transitions=[(RunState.PR_OPEN, f"draft PR #{pr.number} opened")],
            )
        number = existing.number  # a retried publish: the PR was opened before the crash
    await github.update_pr_body(repo, number, body)
    if cycle.fix:
        await github.comment(repo, number, render_fix_comment(run, results, cycle.fix, sha))
    what = f"updated for /agent fix #{cycle.fix}" if cycle.fix else "updated"
    ctx.record(
        "publish",
        True,
        f"PR #{number} {what}",
        attempt=cycle.fix or 0,
        started=started,
        ground_truth={"sha": sha, "pr": number},
    )
    return Change(run_fields={"pr_number": number}, transitions=[(RunState.PR_OPEN, f"PR #{number} {what}")])


HANDLERS: dict[JobKind, Callable[[JobContext], Awaitable[Change]]] = {
    "intake": handle_intake,
    "context": handle_context,
    "plan": handle_plan,
    "test": handle_test,
    "code": handle_code,
    "review": handle_review,
    "publish": handle_publish,
}


# --------------------------------------------------------------------------------------------------
# Running one job
# --------------------------------------------------------------------------------------------------


async def process_job(store: RunStore, services: Services, job: Job) -> Run:
    """Run one stage job and persist its outcome atomically. Returns the run afterwards."""
    run = await store.get_run(job.run_id)
    log = _log.bind(run_id=run.id, stage=job.kind)
    if run.state != EXPECTED_STATE[job.kind]:
        reason = f"stale job: {job.kind} expects {EXPECTED_STATE[job.kind]} but the run is {run.state}"
        log.warning(reason)
        return await store.apply(run.id, Change(finish_job=job.id, job_error=reason))

    if (await store.kill_switch()).on:
        reason = "kill switch is on: the stage was not started"
        log.warning(reason)
        change = Change(transitions=[(RunState.NEEDS_HUMAN, reason)], finish_job=job.id, job_error=reason)
        updated = await store.apply(run.id, change)
        services.notify(f"[{run.id}] {updated.state.value}: {updated.reason}")
        return updated

    ctx = JobContext(
        run=run, job=job, store=store, services=services, spent_before=await store.spent_usd(run.id)
    )
    log.info("job started", extra={"job_id": job.id, "payload": job.payload})
    try:
        change = await HANDLERS[job.kind](ctx)
    except StopRun as stop:
        change = Change(transitions=[(stop.to, stop.reason)])
    except AgentRuntimeError as exc:
        refusal = await ctx.gateway_refusal()
        if refusal is not None:  # the gateway stopped it: budget or kill switch (section 11)
            change = Change(transitions=[(RunState.NEEDS_HUMAN, refusal)])
        elif isinstance(exc, BudgetExceededError):
            change = Change(transitions=[(RunState.NEEDS_HUMAN, f"budget exceeded: {exc}")])
        else:
            change = Change(transitions=[(RunState.FAILED, f"{type(exc).__name__}: {exc}")])
    except (PushRejectedError, BranchDivergedError, GitHubError) as exc:
        # The work is safe on the branch; a person decides what to do with the remote (section 8.2).
        change = Change(transitions=[(RunState.NEEDS_HUMAN, f"{type(exc).__name__}: {exc}")])
    except (WorkspaceError, RepoConfigError) as exc:
        change = Change(transitions=[(RunState.FAILED, f"{type(exc).__name__}: {exc}")])
    except asyncio.CancelledError:
        await asyncio.shield(ctx.revoke_token())
        await asyncio.shield(
            store.interrupt(job.id, run.id, job.kind, "stopped by the operator", results=ctx.results)
        )
        raise
    except Exception as exc:  # a bug: record it on the run, keep the traceback in the log
        log.exception("job crashed", extra={"job_id": job.id})
        change = Change(transitions=[(RunState.FAILED, f"internal error: {type(exc).__name__}: {exc}")])
    await ctx.revoke_token()
    change.results = ctx.results + change.results
    if ctx.new_plan is not None:
        change.plan = ctx.new_plan
    change.finish_job = job.id
    try:
        updated = await store.apply(run.id, change)
    except InvalidTransitionError as exc:
        # Someone moved the run while this job ran (e.g. its PR was merged or closed): keep the stage results,
        # end the job, and change nothing else.
        moved = await store.get_run(run.id)
        reason = f"the run moved to {moved.state.value} while the {job.kind} job ran ({exc})"
        log.warning(reason)
        updated = await store.apply(
            run.id, Change(results=change.results, finish_job=job.id, job_error=reason)
        )
        return updated
    log.info("job finished", extra={"state": updated.state.value, "reason": updated.reason})
    if updated.state != run.state or change.transitions:
        services.notify(f"[{run.id}] {updated.state.value}: {updated.reason}")
    return updated


# --------------------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Cycle:
    """Where a Coder/Reviewer job is: its round, the cycle's first round, and the `/agent fix` it serves.

    Rounds keep counting across cycles (so stage attempts stay unique); each cycle gets
    ``1 + max_review_rounds`` rounds. ``since`` is the branch head a fix cycle started from.
    """

    round: int = 1
    first_round: int = 1
    fix: int | None = None
    since: str | None = None

    @classmethod
    def of(cls, payload: dict[str, Any]) -> Cycle:
        round_number = int(payload.get("round", 1))
        fix = payload.get("fix")
        since = payload.get("since")
        return cls(
            round=round_number,
            first_round=int(payload.get("first_round", 1)),
            fix=int(fix) if fix else None,
            since=str(since) if since else None,
        )

    def payload(self) -> dict[str, Any]:
        data: dict[str, Any] = {"round": self.round}
        if self.first_round != 1:
            data["first_round"] = self.first_round
        if self.fix:
            data["fix"] = self.fix
        if self.since:
            data["since"] = self.since
        return data

    def next_round(self) -> Cycle:
        return Cycle(round=self.round + 1, first_round=self.first_round, fix=self.fix, since=self.since)

    def with_since(self, sha: str) -> Cycle:
        return Cycle(round=self.round, first_round=self.first_round, fix=self.fix, since=sha)


async def _clone_github_repo(ctx: JobContext) -> tuple[Workspace, RepoConfig]:
    """Clone a GitHub run's repo with an installation token; read ``.agents/config.yaml`` from the base.

    The default branch is cloned first. If the config names another base branch, the workspace is cloned
    again from that one, and its config is the one used.
    """
    run, settings = ctx.run, ctx.services.settings
    repo = ctx.github_repo()
    if repo is None:
        raise StopRun(RunState.FAILED, f"{run.repo} is not a GitHub repo")
    source = clone_url(settings.github, repo)
    base_branch: str | None = None
    for _ in range(2):
        workspace = await Workspace.create(
            source=source,
            run_id=run.id,
            title=run.task.title,
            base_branch=base_branch,
            workspaces_dir=settings.workspaces_dir,
            git=settings.git,
            auth_env=await ctx.git_auth(),
        )
        try:
            config = load_repo_config(workspace.path)
            cloned = await workspace.cloned_branch()
        except BaseException:
            await workspace.remove()
            raise
        if config.base_branch == cloned:
            return workspace, config
        await workspace.remove()
        base_branch = config.base_branch
    raise RepoConfigError(f"{repo}: base branch {base_branch!r} has a config naming another base branch")


async def _sync_branch_for_fix(ctx: JobContext) -> str:
    """Start of an `/agent fix` cycle: make sure the workspace exists and has what a person pushed."""
    run, settings = ctx.run, ctx.services.settings
    repo = ctx.github_repo()
    if repo is None or not (run.workspace and run.branch and run.base_sha):
        raise StopRun(RunState.FAILED, "/agent fix needs a GitHub run with a pushed branch")
    auth = await ctx.git_auth()
    if not (Path(run.workspace) / ".git").is_dir():
        ctx._workspace = await Workspace.clone_branch(
            source=clone_url(settings.github, repo),
            path=Path(run.workspace),
            run_id=run.id,
            branch=run.branch,
            base_sha=run.base_sha,
            git=settings.git,
            auth_env=auth,
        )
    return await ctx.workspace.sync_with_remote(auth_env=auth)


async def _post_code_checks(checks: CheckRunner, tests: TestResult) -> tuple[Verdict, str]:
    """Checks 1, 3 and 4 (section 7.4). Returns the verdict and a summary for the Reviewer."""
    build = await checks.build()
    if not build.ok:
        return pass_verdict(build=build, report=None, tests_added=tests.tests_added, static=None), ""
    report = await checks.tests()
    first = pass_verdict(build=build, report=report, tests_added=tests.tests_added, static=None)
    if not first.ok:
        return first, ""
    static = await checks.static_checks()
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
