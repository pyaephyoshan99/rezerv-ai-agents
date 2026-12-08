"""Persistence for runs: state transitions with audit events, stage results, plans and the job queue.

Every state change goes through ``check_transition`` (``statemachine.py``) while the run row is locked
(``SELECT ... FOR UPDATE``), and writes a ``run_events`` row in the same transaction. ``apply`` commits a
whole stage outcome (results, plan, transitions, run fields, job hand-off) atomically, so a crash never
leaves a run half-updated.

Jobs: ``claim_job`` uses ``FOR UPDATE SKIP LOCKED``, so several workers can share the queue. A partial unique
index allows at most one queued/running job per run.

Asana (M6): a run with an ``asana_task_gid`` gets an ``asana_outbox`` row for its creation and every
transition, in the same transaction, so the task's status and comments can never miss a change.
"""

from __future__ import annotations

import os
import socket
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic import BaseModel
from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from rezerv_agents.db.engine import make_sessionmaker
from rezerv_agents.db.models import (
    AsanaOutboxRow,
    JobRow,
    PlanRow,
    RuleProposalRow,
    RunEventRow,
    RunRow,
    SettingRow,
    StageResultRow,
    WebhookDeliveryRow,
)
from rezerv_agents.domain.plan import Plan
from rezerv_agents.domain.rule_proposal import RuleSource
from rezerv_agents.domain.run import (
    Decision,
    Job,
    JobKind,
    PlanVersion,
    Run,
    RunEvent,
    StageName,
    StageResult,
    StageStatus,
)
from rezerv_agents.domain.task import Task
from rezerv_agents.logs import get_logger
from rezerv_agents.runtime.base import Usage
from rezerv_agents.statemachine import TERMINAL, RunState, check_transition

SYSTEM = "system"
KILL_SWITCH_KEY = "kill_switch"
_RUN_ID_LOCK = 7_340_001  # pg_advisory_xact_lock key for allocating run numbers
_log = get_logger(__name__)


class KillSwitch(BaseModel):
    """``settings.kill_switch``: when on, the gateway refuses every model call and no stage starts."""

    on: bool
    changed_by: str | None = None
    changed_at: datetime | None = None


class StoreError(Exception):
    pass


class RunNotFoundError(StoreError):
    pass


class NotAwaitingApprovalError(StoreError):
    pass


class NoPlanError(StoreError):
    pass


class StalePlanError(StoreError):
    """A decision named a plan version that is no longer the latest, or named none after a revision.

    Nothing is recorded: the person must look at plan ``latest`` and decide again."""

    def __init__(self, run_id: str, latest: int, shown: int | None) -> None:
        if shown is None:
            message = (
                f"{run_id} has {latest} plan versions: say which version you approve "
                f"(the latest is v{latest})"
            )
        else:
            message = f"{run_id} now has plan v{latest}, not v{shown}: review v{latest} and decide again"
        super().__init__(message)
        self.run_id = run_id
        self.latest = latest
        self.shown = shown


class NotPrOpenError(StoreError):
    """An `/agent fix` arrived while the run is not waiting on its open PR."""


class TaskBusyError(StoreError):
    """A run for this Asana task is still active, so another one must not start."""

    def __init__(self, task_gid: str, run_id: str) -> None:
        super().__init__(f"{run_id} is already working on Asana task {task_gid}")
        self.task_gid = task_gid
        self.run_id = run_id


@dataclass(frozen=True)
class FixRequest:
    number: int  # 1 for the first `/agent fix` of a run
    first_round: int  # the Coder round this fix starts at (rounds keep counting across fixes)
    proposal_id: int | None = None  # the rule proposal saved with it, if one was asked for
    duplicate: bool = False  # this command was already handled (a retried delivery): nothing new was queued


def default_worker_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"


@dataclass
class NewStageResult:
    stage: StageName
    status: StageStatus
    summary: str
    started_at: datetime
    attempt: int = 0
    output: dict[str, Any] | None = None
    ground_truth: dict[str, Any] | None = None
    cost_usd: float = 0.0
    turns: int = 0
    usage: Usage = field(default_factory=Usage)


@dataclass
class Change:
    """Everything one job (or human decision) changes, applied in one transaction by ``RunStore.apply``."""

    results: list[NewStageResult] = field(default_factory=list)
    plan: Plan | None = None
    run_fields: dict[str, Any] = field(default_factory=dict)
    transitions: list[tuple[RunState, str]] = field(default_factory=list)  # (to, reason), in order
    next_job: tuple[JobKind, dict[str, Any]] | None = None
    finish_job: int | None = None
    job_error: str | None = None  # finish the job as failed with this error


_RUN_FIELDS = frozenset({"branch", "base_sha", "workspace", "risk", "pr_number"})


def _run(row: RunRow) -> Run:
    return Run(
        id=row.id,
        number=row.number,
        repo=row.repo,
        task=Task.model_validate(row.task_json),
        state=RunState(row.state),
        reason=row.reason,
        branch=row.branch,
        base_sha=row.base_sha,
        workspace=row.workspace,
        pr_number=row.pr_number,
        risk=row.risk,
        asana_task_gid=row.asana_task_gid,
        created_by=row.created_by,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _stage_result(row: StageResultRow) -> StageResult:
    return StageResult(
        stage=row.stage,  # type: ignore[arg-type]
        attempt=row.attempt,
        status=row.status,  # type: ignore[arg-type]
        summary=row.summary,
        output=row.output_json,
        ground_truth=row.ground_truth_json,
        cost_usd=float(row.cost_usd),
        turns=row.turns,
        usage=Usage.model_validate(row.usage_json or {}),
        started_at=row.started_at,
        finished_at=row.finished_at,
    )


def _outbox(session: AsyncSession, row: RunRow, actor: str) -> None:
    """Queue the run's new state for its Asana task (if it has one)."""
    if row.asana_task_gid:
        session.add(
            AsanaOutboxRow(
                run_id=row.id,
                task_gid=row.asana_task_gid,
                to_state=row.state,
                reason=row.reason,
                actor=actor,
                status="pending",
                attempts=0,
            )
        )


def _job(row: JobRow) -> Job:
    return Job(id=row.id, run_id=row.run_id, kind=row.kind, payload=row.payload, attempts=row.attempts)  # type: ignore[arg-type]


class RunStore:
    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine
        self._sessions = make_sessionmaker(engine)

    # ------------------------------------------------------------------ runs

    async def create_run(
        self,
        *,
        task: Task,
        repo: str,
        created_by: str,
        min_number: int = 0,
        asana_task_gid: str | None = None,
    ) -> Run:
        """Create a run in ``RECEIVED`` and queue its intake job.

        ``min_number`` keeps new IDs above runs that already exist on disk (CLI runs from M2/M3).
        An Asana task has at most one active run: if one is still active, raises ``TaskBusyError``. The check
        runs under the same lock that allocates run numbers, so two triggers at once cannot both start one.
        """
        async with self._sessions() as session, session.begin():
            await session.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _RUN_ID_LOCK})
            if asana_task_gid is not None:
                active = (
                    await session.execute(
                        select(RunRow.id)
                        .where(
                            RunRow.asana_task_gid == asana_task_gid,
                            RunRow.state.not_in([s.value for s in TERMINAL]),
                        )
                        .order_by(RunRow.number.desc())
                        .limit(1)
                    )
                ).scalar_one_or_none()
                if active is not None:
                    raise TaskBusyError(asana_task_gid, active)
            highest = (await session.execute(select(func.max(RunRow.number)))).scalar_one_or_none() or 0
            number = max(highest, min_number) + 1
            row = RunRow(
                id=f"R-{number:04d}",
                number=number,
                repo=repo,
                task_type=task.task_type,
                title=task.title,
                task_json=task.model_dump(),
                state=RunState.RECEIVED.value,
                reason="submitted",
                created_by=created_by,
                asana_task_gid=asana_task_gid,
            )
            session.add(row)
            await session.flush()
            session.add(
                RunEventRow(
                    run_id=row.id, from_state=None, to_state=row.state, actor=created_by, reason="submitted"
                )
            )
            _outbox(session, row, created_by)
            session.add(JobRow(run_id=row.id, kind="intake", payload={}, status="queued", attempts=0))
            await session.flush()
            await session.refresh(row)
            return _run(row)

    async def get_run(self, run_id: str) -> Run:
        async with self._sessions() as session:
            row = await session.get(RunRow, run_id)
            if row is None:
                raise RunNotFoundError(f"run not found: {run_id}")
            return _run(row)

    async def list_runs(self, limit: int = 20) -> list[Run]:
        async with self._sessions() as session:
            rows = (
                await session.execute(select(RunRow).order_by(RunRow.number.desc()).limit(limit))
            ).scalars()
            return [_run(r) for r in rows]

    async def runs_with_cost(
        self, *, limit: int = 50, states: Sequence[RunState] | None = None
    ) -> list[tuple[Run, float]]:
        """Newest runs (optionally only in ``states``) with their total cost, in one query."""
        cost = (
            select(func.coalesce(func.sum(StageResultRow.cost_usd), 0))
            .where(StageResultRow.run_id == RunRow.id)
            .scalar_subquery()
        )
        query = select(RunRow, cost).order_by(RunRow.number.desc()).limit(limit)
        if states is not None:
            query = query.where(RunRow.state.in_([s.value for s in states]))
        async with self._sessions() as session:
            rows = (await session.execute(query)).all()
            return [(_run(row), float(total)) for row, total in rows]

    async def events(self, run_id: str) -> list[RunEvent]:
        async with self._sessions() as session:
            rows = (
                await session.execute(
                    select(RunEventRow).where(RunEventRow.run_id == run_id).order_by(RunEventRow.id)
                )
            ).scalars()
            return [
                RunEvent(
                    from_state=RunState(r.from_state) if r.from_state else None,
                    to_state=RunState(r.to_state),
                    actor=r.actor,
                    reason=r.reason,
                    created_at=r.created_at,
                )
                for r in rows
            ]

    async def stage_results(self, run_id: str, stage: StageName | None = None) -> list[StageResult]:
        async with self._sessions() as session:
            query = select(StageResultRow).where(StageResultRow.run_id == run_id)
            if stage is not None:
                query = query.where(StageResultRow.stage == stage)
            rows = (await session.execute(query.order_by(StageResultRow.id))).scalars()
            return [_stage_result(r) for r in rows]

    # ------------------------------------------------------------------ kill switch (settings.kill_switch)

    async def kill_switch(self) -> KillSwitch:
        async with self._sessions() as session:
            row = await session.get(SettingRow, KILL_SWITCH_KEY)
            if row is None:
                return KillSwitch(on=False)
            return KillSwitch.model_validate(row.value)

    async def set_kill_switch(self, on: bool, *, actor: str) -> KillSwitch:
        state = KillSwitch(on=on, changed_by=actor, changed_at=datetime.now(UTC))
        value = state.model_dump(mode="json")
        async with self._sessions() as session, session.begin():
            await session.execute(
                pg_insert(SettingRow)
                .values(key=KILL_SWITCH_KEY, value=value)
                .on_conflict_do_update(
                    index_elements=[SettingRow.key], set_={"value": value, "updated_at": func.now()}
                )
            )
        _log.warning("kill switch changed", extra={"on": on, "actor": actor})
        return state

    async def spent_usd(self, run_id: str) -> float:
        async with self._sessions() as session:
            total = (
                await session.execute(
                    select(func.coalesce(func.sum(StageResultRow.cost_usd), 0)).where(
                        StageResultRow.run_id == run_id
                    )
                )
            ).scalar_one()
            return float(total)

    async def similar_runs(
        self, repo: str, paths: Sequence[str], *, exclude: str, limit: int = 5, scan: int = 300
    ) -> list[str]:
        """Earlier runs on ``repo`` whose approved plan touched any of ``paths``, most overlap first (M9).

        Only the newest ``scan`` approved plans are looked at; ties go to the most recent run.
        """
        wanted = set(paths)
        if not wanted:
            return []
        async with self._sessions() as session:
            rows = (
                await session.execute(
                    select(PlanRow.run_id, PlanRow.plan_json)
                    .join(RunRow, RunRow.id == PlanRow.run_id)
                    .where(RunRow.repo == repo, RunRow.id != exclude, PlanRow.approved_by.is_not(None))
                    .order_by(PlanRow.approved_at.desc())
                    .limit(scan)
                )
            ).all()
        scores: dict[str, int] = {}
        for run_id, plan_json in rows:
            touched = {f.get("path") for f in plan_json.get("files", [])}
            touched |= {p for step in plan_json.get("steps", []) for p in step.get("files", [])}
            overlap = len(wanted & touched)
            if overlap and run_id not in scores:
                scores[run_id] = overlap
        ranked = sorted(scores.items(), key=lambda item: -item[1])  # stable: recency breaks ties
        return [run_id for run_id, _ in ranked[:limit]]

    async def plans(self, run_id: str) -> list[PlanVersion]:
        async with self._sessions() as session:
            rows = (
                await session.execute(
                    select(PlanRow).where(PlanRow.run_id == run_id).order_by(PlanRow.version)
                )
            ).scalars()
            return [
                PlanVersion(
                    version=r.version,
                    plan=Plan.model_validate(r.plan_json),
                    feedback=r.feedback,
                    approved_by=r.approved_by,
                    approved_at=r.approved_at,
                    created_at=r.created_at,
                )
                for r in rows
            ]

    async def update_run(self, run_id: str, **fields: Any) -> None:
        await self.apply(run_id, Change(run_fields=fields))

    async def transition(self, run_id: str, to: RunState, *, actor: str = SYSTEM, reason: str) -> Run:
        return await self.apply(run_id, Change(transitions=[(to, reason)]), actor=actor)

    # ------------------------------------------------------------------ atomic changes

    async def _locked_run(self, session: AsyncSession, run_id: str) -> RunRow:
        row = (
            await session.execute(select(RunRow).where(RunRow.id == run_id).with_for_update())
        ).scalar_one_or_none()
        if row is None:
            raise RunNotFoundError(f"run not found: {run_id}")
        return row

    @staticmethod
    def _transition(session: AsyncSession, row: RunRow, to: RunState, actor: str, reason: str) -> None:
        current = RunState(row.state)
        check_transition(row.id, current, to)
        session.add(
            RunEventRow(
                run_id=row.id, from_state=current.value, to_state=to.value, actor=actor, reason=reason
            )
        )
        row.state = to.value
        row.reason = reason
        row.updated_at = datetime.now(UTC)
        _outbox(session, row, actor)

    async def apply(self, run_id: str, change: Change, *, actor: str = SYSTEM) -> Run:
        unknown = set(change.run_fields) - _RUN_FIELDS
        if unknown:
            raise StoreError(f"cannot update run fields: {sorted(unknown)}")
        async with self._sessions() as session, session.begin():
            row = await self._locked_run(session, run_id)
            for result in change.results:
                session.add(
                    StageResultRow(
                        run_id=run_id,
                        stage=result.stage,
                        attempt=result.attempt,
                        status=result.status,
                        summary=result.summary,
                        output_json=result.output,
                        ground_truth_json=result.ground_truth,
                        cost_usd=round(result.cost_usd, 6),
                        turns=result.turns,
                        usage_json=result.usage.model_dump(),
                        started_at=result.started_at,
                    )
                )
            if change.plan is not None:
                version = (
                    await session.execute(
                        select(func.coalesce(func.max(PlanRow.version), 0)).where(PlanRow.run_id == run_id)
                    )
                ).scalar_one() + 1
                session.add(
                    PlanRow(run_id=run_id, version=version, plan_json=change.plan.model_dump(mode="json"))
                )
            for key, value in change.run_fields.items():
                setattr(row, key, value)
            if change.run_fields:
                row.updated_at = datetime.now(UTC)
            for to, reason in change.transitions:
                self._transition(session, row, to, actor, reason)
            if change.finish_job is not None:
                await session.execute(
                    update(JobRow)
                    .where(JobRow.id == change.finish_job)
                    .values(
                        status="failed" if change.job_error else "done",
                        last_error=change.job_error,
                        finished_at=func.now(),
                    )
                )
            if change.next_job is not None:
                kind, payload = change.next_job
                await session.flush()  # the finished job must be inactive before the next one is queued
                session.add(JobRow(run_id=run_id, kind=kind, payload=payload, status="queued", attempts=0))
            await session.flush()
            await session.refresh(row)
            return _run(row)

    async def decide(
        self,
        run_id: str,
        decision: Decision,
        *,
        actor: str,
        plan_version: int | None,
        feedback: str = "",
    ) -> Run:
        """A human's answer at ``AWAITING_APPROVAL``: approve, revise (with feedback) or stop.

        ``plan_version`` is the version the person was shown. If a newer plan exists, approve and revise
        raise ``StalePlanError`` and nothing is recorded. Approving with no version is accepted only while
        the run has a single plan, so a person who never saw a revision cannot approve it. Stop always
        works: stopping is safe whatever the person was shown.
        """
        async with self._sessions() as session, session.begin():
            return await self._decide(session, run_id, decision, actor, plan_version, feedback)

    async def revise_with_rule(
        self, run_id: str, *, actor: str, plan_version: int, feedback: str, rule: str
    ) -> tuple[Run, int]:
        """Revise like ``decide`` and save ``rule`` as a proposal in the same transaction.

        Returns the run and the proposal ID. If either part fails, neither is saved."""
        async with self._sessions() as session, session.begin():
            run = await self._decide(session, run_id, "revise", actor, plan_version, feedback)
            proposal = await _add_proposal(
                session,
                repo=run.repo,
                text=rule,
                proposed_by=actor,
                source_run_id=run.id,
                source="console",
                source_key=None,
            )
            return run, proposal

    async def _decide(
        self,
        session: AsyncSession,
        run_id: str,
        decision: Decision,
        actor: str,
        plan_version: int | None,
        feedback: str,
    ) -> Run:
        row = await self._locked_run(session, run_id)
        if row.state != RunState.AWAITING_APPROVAL.value:
            raise NotAwaitingApprovalError(f"{run_id} is {row.state}, not waiting for plan approval")
        latest = (
            await session.execute(
                select(PlanRow).where(PlanRow.run_id == run_id).order_by(PlanRow.version.desc()).limit(1)
            )
        ).scalar_one_or_none()
        if latest is not None and decision != "stop":
            stale = plan_version is not None and plan_version != latest.version
            unnamed = plan_version is None and decision == "approve" and latest.version > 1
            if stale or unnamed:
                raise StalePlanError(run_id, latest.version, plan_version)
        if decision == "approve":
            if latest is None:
                raise NoPlanError(f"{run_id} has no plan to approve")
            self._transition(session, row, RunState.APPROVED, actor, f"plan v{latest.version} approved")
            latest.approved_by = actor
            latest.approved_at = datetime.now(UTC)
            session.add(JobRow(run_id=run_id, kind="test", payload={}, status="queued", attempts=0))
        elif decision == "revise":
            text_feedback = feedback.strip() or "Please revise the plan."
            self._transition(session, row, RunState.PLANNING, actor, "plan revision requested")
            if latest is not None:
                latest.feedback = text_feedback
            session.add(JobRow(run_id=run_id, kind="plan", payload={}, status="queued", attempts=0))
        else:
            self._transition(session, row, RunState.CANCELLED, actor, "stopped at plan approval")
        await session.flush()
        await session.refresh(row)
        return _run(row)

    # ------------------------------------------------------------------ GitHub (M5)

    async def find_run_by_pr(self, repo: str, pr_number: int) -> Run | None:
        async with self._sessions() as session:
            row = (
                await session.execute(
                    select(RunRow)
                    .where(RunRow.repo == repo, RunRow.pr_number == pr_number)
                    .order_by(RunRow.number.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            return _run(row) if row is not None else None

    async def record_delivery(self, delivery_id: str, *, source: str, event: str) -> bool:
        """Remember a webhook delivery. False if it was seen before (a redelivery: do nothing)."""
        async with self._sessions() as session, session.begin():
            inserted = (
                await session.execute(
                    pg_insert(WebhookDeliveryRow)
                    .values(delivery_id=delivery_id, source=source, event=event, outcome="processing")
                    .on_conflict_do_nothing(index_elements=[WebhookDeliveryRow.delivery_id])
                    .returning(WebhookDeliveryRow.delivery_id)
                )
            ).scalar_one_or_none()
            return inserted is not None

    async def finish_delivery(self, delivery_id: str, outcome: str) -> None:
        async with self._sessions() as session, session.begin():
            await session.execute(
                update(WebhookDeliveryRow)
                .where(WebhookDeliveryRow.delivery_id == delivery_id)
                .values(outcome=outcome[:2000])
            )

    async def forget_delivery(self, delivery_id: str) -> None:
        """Processing failed: let GitHub's redelivery try again."""
        async with self._sessions() as session, session.begin():
            row = await session.get(WebhookDeliveryRow, delivery_id)
            if row is not None:
                await session.delete(row)

    async def delivery_outcome(self, delivery_id: str) -> str | None:
        async with self._sessions() as session:
            row = await session.get(WebhookDeliveryRow, delivery_id)
            return row.outcome if row is not None else None

    async def add_rule_proposal(
        self,
        *,
        repo: str,
        text: str,
        proposed_by: str,
        source_run_id: str | None,
        source: RuleSource = "remember",
        source_key: str | None = None,
    ) -> int:
        """A new rule proposal (section 9.4), status ``proposed``: ``serve`` drafts it, a person decides.

        With ``source_key`` (the command that asked for it), a retried command returns the proposal it
        already saved instead of saving a second one."""
        async with self._sessions() as session, session.begin():
            return await _add_proposal(
                session,
                repo=repo,
                text=text,
                proposed_by=proposed_by,
                source_run_id=source_run_id,
                source=source,
                source_key=source_key,
            )

    async def rule_proposals(self, repo: str | None = None) -> list[dict[str, Any]]:
        async with self._sessions() as session:
            query = select(RuleProposalRow).order_by(RuleProposalRow.id)
            if repo is not None:
                query = query.where(RuleProposalRow.repo == repo)
            return [
                {
                    "id": r.id,
                    "repo": r.repo,
                    "text": r.text,
                    "proposed_by": r.proposed_by,
                    "source": r.source,
                    "source_run_id": r.source_run_id,
                    "status": r.status,
                }
                for r in (await session.execute(query)).scalars()
            ]

    async def request_fix(
        self,
        run_id: str,
        *,
        actor: str,
        instruction: str,
        source: str,
        source_key: str | None = None,
        rule_repo: str | None = None,
    ) -> FixRequest:
        """`/agent fix`: record the instruction, move ``PR_OPEN -> CODING``, queue the Coder and, with
        ``rule_repo``, save the instruction as a rule proposal (section 9.4). All in one transaction.

        ``source_key`` identifies the command: if it was already handled (a retried delivery), the earlier
        fix is returned with ``duplicate=True`` and nothing changes."""
        async with self._sessions() as session, session.begin():
            row = await self._locked_run(session, run_id)
            if source_key is not None:
                earlier = (
                    await session.execute(
                        select(StageResultRow).where(
                            StageResultRow.run_id == run_id,
                            StageResultRow.stage == "fix_request",
                            StageResultRow.output_json["source_key"].as_string() == source_key,
                        )
                    )
                ).scalar_one_or_none()
                if earlier is not None:
                    proposal_id = (
                        await session.execute(
                            select(RuleProposalRow.id).where(RuleProposalRow.source_key == source_key)
                        )
                    ).scalar_one_or_none()
                    return FixRequest(
                        number=earlier.attempt,
                        first_round=int((earlier.output_json or {}).get("first_round") or 0),
                        proposal_id=proposal_id,
                        duplicate=True,
                    )
            if row.state != RunState.PR_OPEN.value:
                raise NotPrOpenError(f"{run_id} is {row.state}, not waiting on its open PR")
            stats = (
                await session.execute(
                    select(StageResultRow.stage, func.max(StageResultRow.attempt))
                    .where(
                        StageResultRow.run_id == run_id,
                        StageResultRow.stage.in_(("coding", "fix_request")),
                    )
                    .group_by(StageResultRow.stage)
                )
            ).all()
            highest: dict[str, int | None] = {str(stage): attempt for stage, attempt in stats}
            fix = FixRequest(
                number=int(highest.get("fix_request") or 0) + 1,
                first_round=int(highest.get("coding") or 0) + 1,
            )
            session.add(
                StageResultRow(
                    run_id=run_id,
                    stage="fix_request",
                    attempt=fix.number,
                    status="ok",
                    summary=instruction[:500],
                    output_json={
                        "instruction": instruction,
                        "requested_by": actor,
                        "source": source,
                        "source_key": source_key,
                        "first_round": fix.first_round,
                    },
                    cost_usd=0,
                    turns=0,
                    usage_json=Usage().model_dump(),
                    started_at=datetime.now(UTC),
                )
            )
            self._transition(session, row, RunState.CODING, actor, f"/agent fix #{fix.number} requested")
            session.add(
                JobRow(
                    run_id=run_id,
                    kind="code",
                    payload={"round": fix.first_round, "first_round": fix.first_round, "fix": fix.number},
                    status="queued",
                    attempts=0,
                )
            )
            if rule_repo is None:
                return fix
            proposal_id = await _add_proposal(
                session,
                repo=rule_repo,
                text=instruction,
                proposed_by=actor,
                source_run_id=run_id,
                source="agent_fix",
                source_key=source_key,
            )
            return FixRequest(number=fix.number, first_round=fix.first_round, proposal_id=proposal_id)

    async def close_pr(self, run_id: str, *, merged: bool, actor: str) -> Run | None:
        """The run's PR was merged or closed. Returns the run if its state changed.

        ``PR_OPEN`` moves to ``DONE`` (merged) or ``CANCELLED``. A run busy with an `/agent fix` moves to
        ``NEEDS_HUMAN`` (its job then finds the run moved and stops). Finished runs are left alone.
        """
        what = "merged" if merged else "closed without merging"
        async with self._sessions() as session, session.begin():
            row = await self._locked_run(session, run_id)
            state = RunState(row.state)
            if state == RunState.PR_OPEN:
                to = RunState.DONE if merged else RunState.CANCELLED
                self._transition(session, row, to, actor, f"PR #{row.pr_number} {what}")
            elif state in TERMINAL:
                return None
            else:
                self._transition(
                    session,
                    row,
                    RunState.NEEDS_HUMAN,
                    actor,
                    f"PR #{row.pr_number} was {what} while the run was {state.value}",
                )
            await session.flush()
            await session.refresh(row)
            return _run(row)

    # ------------------------------------------------------------------ Asana (M6)

    async def runs_for_task(self, task_gid: str) -> list[Run]:
        """Runs started from an Asana task, newest first."""
        async with self._sessions() as session:
            rows = (
                await session.execute(
                    select(RunRow).where(RunRow.asana_task_gid == task_gid).order_by(RunRow.number.desc())
                )
            ).scalars()
            return [_run(r) for r in rows]

    # ------------------------------------------------------------------ jobs

    async def claim_job(self, worker: str, run_id: str | None = None) -> Job | None:
        """Take the oldest queued job (optionally only for ``run_id``) and mark it running."""
        async with self._sessions() as session, session.begin():
            query = (
                select(JobRow.id)
                .where(JobRow.status == "queued", JobRow.run_after <= func.now())
                .order_by(JobRow.id)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            if run_id is not None:
                query = query.where(JobRow.run_id == run_id)
            job_id = (await session.execute(query)).scalar_one_or_none()
            if job_id is None:
                return None
            row = (
                await session.execute(
                    update(JobRow)
                    .where(JobRow.id == job_id)
                    .values(
                        status="running",
                        locked_at=func.now(),
                        locked_by=worker,
                        attempts=JobRow.attempts + 1,
                    )
                    .returning(JobRow)
                )
            ).scalar_one()
            return _job(row)

    async def active_job(self, run_id: str) -> Job | None:
        async with self._sessions() as session:
            row = (
                await session.execute(
                    select(JobRow).where(JobRow.run_id == run_id, JobRow.status.in_(("queued", "running")))
                )
            ).scalar_one_or_none()
            return _job(row) if row is not None else None

    async def recover_stale_jobs(self, older_than_seconds: int) -> list[str]:
        """Jobs left ``running`` by a process that died: fail them and move their runs to NEEDS_HUMAN."""
        cutoff = datetime.now(UTC) - timedelta(seconds=older_than_seconds)
        async with self._sessions() as session:
            stale: Sequence[JobRow] = (
                (
                    await session.execute(
                        select(JobRow).where(JobRow.status == "running", JobRow.locked_at < cutoff)
                    )
                )
                .scalars()
                .all()
            )
        recovered: list[str] = []
        for job in stale:
            await self.interrupt(job.id, job.run_id, job.kind, f"worker {job.locked_by} stopped responding")
            recovered.append(job.run_id)
        return recovered

    async def interrupt(
        self, job_id: int, run_id: str, kind: str, why: str, results: list[NewStageResult] | None = None
    ) -> Run:
        reason = (
            f"interrupted while running the {kind} stage ({why}); the workspace may contain partial changes"
        )
        _log.warning("job interrupted", extra={"run_id": run_id, "job_id": job_id, "reason": reason})
        return await self.apply(
            run_id,
            Change(
                results=results or [],
                transitions=[(RunState.NEEDS_HUMAN, reason)],
                finish_job=job_id,
                job_error=reason,
            ),
        )


async def _add_proposal(
    session: AsyncSession,
    *,
    repo: str,
    text: str,
    proposed_by: str,
    source_run_id: str | None,
    source: RuleSource,
    source_key: str | None,
) -> int:
    """Insert a rule proposal, or return the one already saved for ``source_key``."""
    inserted = (
        await session.execute(
            pg_insert(RuleProposalRow)
            .values(
                repo=repo,
                text=text,
                proposed_by=proposed_by,
                source_run_id=source_run_id,
                source=source,
                source_key=source_key,
                status="proposed",
            )
            .on_conflict_do_nothing(index_elements=[RuleProposalRow.source_key])
            .returning(RuleProposalRow.id)
        )
    ).scalar_one_or_none()
    if inserted is not None:
        return int(inserted)
    existing = (
        await session.execute(select(RuleProposalRow.id).where(RuleProposalRow.source_key == source_key))
    ).scalar_one()
    return int(existing)
