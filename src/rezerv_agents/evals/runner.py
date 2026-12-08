"""The eval runner: ``rezerv-agents eval --repo <path>`` (BUILD_SPEC.md M8).

Runs each task in ``.agents/evals/tasks.yaml`` through the normal pipeline, once per rule set (and per
``--repeat``), on its own copy of the repo at the task's ``base`` commit (``evals.sandbox``), then grades it
(``evals.grading``). Plans are approved automatically by ``eval:<eval-id>``; runs are local, so nothing is
pushed. Runs are stored like any other run, with ``created_by = eval:<eval-id>``.

Spending: every run has the usual per-run budget, and the gateway's daily/monthly budgets and kill switch
apply. On top of that, no new task starts once the eval has spent ``max_cost_usd``, or while the kill switch
is on. Tasks run one at a time; rule sets are interleaved per task, so an eval stopped early still compares
like with like.
"""

from __future__ import annotations

import asyncio
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from rezerv_agents.agents.rule_drafter import append_rule
from rezerv_agents.db.store import RunStore
from rezerv_agents.domain.plan import Plan
from rezerv_agents.domain.repo_config import RepoConfig, load_repo_config
from rezerv_agents.domain.rule_proposal import RuleProposal
from rezerv_agents.evals.grading import Grade, grade, hidden_tests
from rezerv_agents.evals.report import EvalReport, TaskResult, summarize
from rezerv_agents.evals.sandbox import (
    EvalSourceError,
    RuleSet,
    SourceRepo,
    prepare_source,
    rule_set_from_dir,
)
from rezerv_agents.evals.tasks import TASKS_PATH, EvalTask, EvalTaskError, parse_eval_tasks
from rezerv_agents.integrations.rules_repo import rule_file
from rezerv_agents.jobs import Approval, JobRunner
from rezerv_agents.logs import get_logger
from rezerv_agents.pipeline import Services
from rezerv_agents.statemachine import RunState
from rezerv_agents.workspace import WorkspaceError

DEFAULT_MAX_COST_USD = 25.0
BASELINE = "current"

_log = get_logger(__name__)


class EvalError(Exception):
    """The eval cannot start: bad options, tasks or repo."""


@dataclass(frozen=True)
class EvalPlan:
    eval_id: str
    repo: Path
    setup_commit: str
    base_branch: str
    config: RepoConfig
    tasks: list[EvalTask]
    descriptions: dict[str, str]
    rule_sets: list[RuleSet]
    repeat: int
    max_cost_usd: float
    out_dir: Path
    keep: bool = False


def new_eval_id(now: datetime | None = None) -> str:
    return (now or datetime.now(UTC)).strftime("E-%Y%m%d-%H%M%S")


def with_proposal(base: RuleSet, proposal: RuleProposal) -> RuleSet:
    """``base`` plus the proposal's drafted rule, appended to its area's file."""
    if proposal.rule_markdown is None or proposal.draft is None:
        raise EvalError(f"rule proposal #{proposal.id} has no drafted rule to evaluate ({proposal.status})")
    name = rule_file(proposal.draft.area).rsplit("/", 1)[1]
    files = dict(base.files)
    files[name] = append_rule(files.get(name), proposal.rule_markdown)
    return RuleSet(name=f"{base.name}+P{proposal.id}", files=files)


async def load_rule_set(source: SourceRepo, spec: str) -> RuleSet:
    """A rule set from a folder of ``<area>.md`` files, or from ``.agents/rules`` at a git ref."""
    path = Path(spec)
    if path.is_dir():
        return rule_set_from_dir(path)
    return await source.rule_set(await source.commit(spec), spec)


async def plan_eval(
    *,
    repo: Path,
    source: SourceRepo,
    eval_id: str,
    out_dir: Path,
    ref: str | None = None,
    rules: str | None = None,
    compare: str | None = None,
    proposal: RuleProposal | None = None,
    only: list[str] | None = None,
    repeat: int = 1,
    max_cost_usd: float = DEFAULT_MAX_COST_USD,
    keep: bool = False,
) -> EvalPlan:
    """Check everything an eval needs before any agent runs."""
    if repeat < 1 or max_cost_usd <= 0:
        raise EvalError("--repeat must be at least 1 and --max-cost-usd above 0")
    if compare is not None and proposal is not None:
        raise EvalError("use either --compare or --proposal, not both")
    try:
        base_branch = ref or load_repo_config(repo).base_branch
        setup = await source.commit(base_branch)
        config = await source.config(setup)
        tasks_text = await source.show(setup, TASKS_PATH)
        if tasks_text is None:
            raise EvalError(f"{repo}: no {TASKS_PATH} on {base_branch}")
        tasks = parse_eval_tasks(tasks_text).tasks
        if only:
            unknown = sorted(set(only) - {t.id for t in tasks})
            if unknown:
                raise EvalError(f"unknown task id(s): {', '.join(unknown)}")
            tasks = [t for t in tasks if t.id in only]
        if not tasks:
            raise EvalError(f"{TASKS_PATH} on {base_branch} has no tasks (the real ones are TODO(human))")
        descriptions: dict[str, str] = {}
        for task in tasks:
            await source.commit(task.base)
            await source.commit(task.fix)
            if task.task_file_path is not None:
                text = await source.show(setup, task.task_file_path)
                if text is None:
                    raise EvalError(f"task {task.id}: {task.task_file_path} not found on {base_branch}")
                descriptions[task.id] = text
            else:
                descriptions[task.id] = task.description or ""
        first = await load_rule_set(source, rules) if rules else await source.rule_set(setup, BASELINE)
        rule_sets = [first]
        if compare is not None:
            rule_sets.append(await load_rule_set(source, compare))
        if proposal is not None:
            rule_sets.append(with_proposal(first, proposal))
    except (EvalSourceError, EvalTaskError) as exc:
        raise EvalError(str(exc)) from exc
    if len(rule_sets) == 2 and rule_sets[0].name == rule_sets[1].name:
        rule_sets = [
            RuleSet(name=f"{rule_sets[0].name}-a", files=rule_sets[0].files),
            RuleSet(name=f"{rule_sets[1].name}-b", files=rule_sets[1].files),
        ]
    return EvalPlan(
        eval_id=eval_id,
        repo=repo.resolve(),
        setup_commit=setup,
        base_branch=config.base_branch,
        config=config,
        tasks=tasks,
        descriptions=descriptions,
        rule_sets=rule_sets,
        repeat=repeat,
        max_cost_usd=max_cost_usd,
        out_dir=out_dir,
        keep=keep,
    )


class EvalRunner:
    def __init__(
        self,
        *,
        store: RunStore,
        services: Services,
        plan: EvalPlan,
        source: SourceRepo,
        min_number: int = 0,
        notify: Callable[[str], None] | None = None,
    ) -> None:
        self._store = store
        self._services = services
        self._plan = plan
        self._source = source
        self._min_number = min_number
        self._notify = notify or (lambda _: None)
        self.actor = f"eval:{plan.eval_id}"

    async def run(self) -> EvalReport:
        plan = self._plan
        started = datetime.now(UTC)
        results: list[TaskResult] = []
        stopped: str | None = None
        hidden: dict[str, dict[str, str]] = {}
        for attempt in range(1, plan.repeat + 1):
            for task in plan.tasks:
                for index, rules in enumerate(plan.rule_sets):
                    stopped = await self._stop_reason(results)
                    if stopped:
                        break
                    if task.id not in hidden:
                        hidden[task.id] = await hidden_tests(self._source, task, plan.config)
                    self._notify(f"[{plan.eval_id}] {task.id} with rule set {rules.name} (#{attempt})")
                    result = await self._run_one(task, rules, index, attempt, hidden[task.id])
                    self._notify(
                        f"[{plan.eval_id}] {task.id}: {'PASS' if result.passed else 'fail'} ({result.reason})"
                    )
                    results.append(result)
                if stopped:
                    break
            if stopped:
                break
        report = EvalReport(
            eval_id=plan.eval_id,
            repo=str(plan.repo),
            setup_commit=plan.setup_commit,
            started_at=started,
            finished_at=datetime.now(UTC),
            rule_sets=[r.name for r in plan.rule_sets],
            tasks=[t.id for t in plan.tasks],
            repeat=plan.repeat,
            max_cost_usd=plan.max_cost_usd,
            stopped=stopped,
            results=results,
            summaries=[summarize(r.name, results) for r in plan.rule_sets],
        )
        plan.out_dir.mkdir(parents=True, exist_ok=True)
        (plan.out_dir / "report.json").write_text(report.model_dump_json(indent=2) + "\n", encoding="utf-8")
        return report

    async def _stop_reason(self, results: list[TaskResult]) -> str | None:
        if (await self._store.kill_switch()).on:
            return "the kill switch is on"
        spent = sum(r.cost_usd for r in results)
        if spent >= self._plan.max_cost_usd:
            return f"the eval has spent ${spent:.2f} of its ${self._plan.max_cost_usd:.2f} cap"
        return None

    async def _run_one(
        self, task: EvalTask, rules: RuleSet, index: int, attempt: int, hidden: dict[str, str]
    ) -> TaskResult:
        plan = self._plan
        folder = plan.out_dir / f"{task.id}-{index + 1}-{attempt}"
        settings = self._services.settings
        began = time.monotonic()

        def failed(reason: str, run_id: str | None = None, state: str = "SETUP_FAILED") -> TaskResult:
            return TaskResult(
                task_id=task.id,
                rule_set=rules.name,
                attempt=attempt,
                run_id=run_id,
                state=state,
                passed=False,
                reason=reason,
                duration_seconds=round(time.monotonic() - began, 1),
                hidden_tests=sorted(hidden),
            )

        try:
            source = await prepare_source(
                source=self._source,
                task=task,
                setup_commit=plan.setup_commit,
                base_branch=plan.base_branch,
                rules=rules,
                dest=folder / "source",
                git=settings.git,
            )
        except (EvalSourceError, WorkspaceError) as exc:
            return failed(f"setup failed: {exc}")
        run = await self._store.create_run(
            task=task.to_task(plan.descriptions[task.id]),
            repo=str(source),
            created_by=self.actor,
            min_number=self._min_number,
        )
        log = _log.bind(run_id=run.id, eval_id=plan.eval_id, task=task.id, rule_set=rules.name)
        try:
            final = await JobRunner(self._store, self._services).drive(run.id, _approve, actor=self.actor)
            stages = await self._store.stage_results(run.id)
            reviews = [s for s in stages if s.stage == "reviewing"]
            verdict = reviews[-1].output.get("verdict") if reviews and reviews[-1].output else None
            if final.state != RunState.DONE or not final.workspace:
                outcome = Grade(passed=False, reason=f"run ended {final.state.value}: {final.reason}")
            else:
                outcome = await grade(
                    workspace=Path(final.workspace),
                    hidden=hidden,
                    config=plan.config,
                    settings=settings,
                    checks_factory=self._services.checks_factory,
                    scratch=folder,
                )
            log.info("eval task finished", extra={"passed": outcome.passed, "state": final.state.value})
            return TaskResult(
                task_id=task.id,
                rule_set=rules.name,
                attempt=attempt,
                run_id=run.id,
                state=final.state.value,
                passed=outcome.passed,
                reason=outcome.reason,
                duration_seconds=round(time.monotonic() - began, 1),
                hidden_tests=sorted(hidden),
                reviewer_verdict=verdict if isinstance(verdict, str) else None,
                review_rounds=len(reviews),
                cost_usd=round(sum(s.cost_usd for s in stages), 6),
                turns=sum(s.turns for s in stages),
            )
        finally:
            if not plan.keep:
                await self._clean_up(run.id, folder)

    async def _clean_up(self, run_id: str, folder: Path) -> None:
        run = await self._store.get_run(run_id)
        root = self._services.settings.workspaces_dir.resolve()
        if run.workspace:
            path = Path(run.workspace).resolve()
            if path.parent == root and path.name == run.id:
                await asyncio.to_thread(shutil.rmtree, path, True)
        await asyncio.to_thread(shutil.rmtree, folder, True)


async def _approve(plan: Plan, markdown: str) -> Approval:
    return Approval(action="approve")
