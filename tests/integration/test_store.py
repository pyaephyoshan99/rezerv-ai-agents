"""RunStore against PostgreSQL: run numbers, atomic changes, refusals, job claiming."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from rezerv_agents.db.store import (
    Change,
    NewStageResult,
    NoPlanError,
    NotAwaitingApprovalError,
    RunStore,
    StoreError,
)
from rezerv_agents.domain.plan import Plan
from rezerv_agents.statemachine import InvalidTransitionError, RunState
from tests.conftest import make_plan_dict
from tests.unit.test_pipeline import TASK


def _result(cost: float, stage: str = "planning") -> NewStageResult:
    return NewStageResult(
        stage=stage,  # type: ignore[arg-type]
        status="ok",
        summary="s",
        started_at=datetime.now(UTC),
        cost_usd=cost,
    )


async def _at_approval(store: RunStore, *, with_plan: bool = True) -> str:
    run = await store.create_run(task=TASK, repo="/r", created_by="t")
    job = await store.claim_job("w")
    assert job is not None
    await store.apply(
        run.id,
        Change(
            plan=Plan.model_validate(make_plan_dict()) if with_plan else None,
            transitions=[
                (RunState.INTAKE, ""),
                (RunState.CONTEXT, ""),
                (RunState.PLANNING, ""),
                (RunState.AWAITING_APPROVAL, ""),
            ],
            finish_job=job.id,
        ),
    )
    return run.id


async def test_run_numbers_are_sequential_and_respect_min_number(db: AsyncEngine) -> None:
    store = RunStore(db)
    first = await store.create_run(task=TASK, repo="/r", created_by="t", min_number=7)
    second = await store.create_run(task=TASK, repo="/r", created_by="t")
    assert (first.id, second.id) == ("R-0008", "R-0009")


async def test_concurrent_submissions_get_distinct_numbers(db: AsyncEngine) -> None:
    store = RunStore(db)
    runs = await asyncio.gather(*(store.create_run(task=TASK, repo="/r", created_by="t") for _ in range(8)))
    assert sorted(r.number for r in runs) == list(range(1, 9))


async def test_a_change_with_an_invalid_transition_saves_nothing(db: AsyncEngine) -> None:
    store = RunStore(db)
    run = await store.create_run(task=TASK, repo="/r", created_by="t")
    with pytest.raises(InvalidTransitionError):
        await store.apply(run.id, Change(results=[_result(1.0)], transitions=[(RunState.DONE, "skip ahead")]))
    assert await store.stage_results(run.id) == []
    assert await store.spent_usd(run.id) == 0
    assert (await store.get_run(run.id)).state == RunState.RECEIVED


async def test_terminal_runs_cannot_move(db: AsyncEngine) -> None:
    store = RunStore(db)
    run = await store.create_run(task=TASK, repo="/r", created_by="t")
    await store.transition(run.id, RunState.FAILED, reason="x")
    with pytest.raises(InvalidTransitionError):
        await store.transition(run.id, RunState.NEEDS_HUMAN, reason="y")


async def test_unknown_run_fields_are_refused(db: AsyncEngine) -> None:
    store = RunStore(db)
    run = await store.create_run(task=TASK, repo="/r", created_by="t")
    with pytest.raises(StoreError):
        await store.apply(run.id, Change(run_fields={"state": "DONE"}))


async def test_spent_usd_sums_every_stage(db: AsyncEngine) -> None:
    store = RunStore(db)
    run = await store.create_run(task=TASK, repo="/r", created_by="t")
    await store.apply(run.id, Change(results=[_result(0.1234565), _result(2.5, "testing")]))
    assert await store.spent_usd(run.id) == pytest.approx(2.623457)


async def test_approve_needs_a_plan_and_the_right_state(db: AsyncEngine) -> None:
    store = RunStore(db)
    no_plan = await _at_approval(store, with_plan=False)
    with pytest.raises(NoPlanError):
        await store.decide(no_plan, "approve", actor="e")
    assert (await store.get_run(no_plan)).state == RunState.AWAITING_APPROVAL

    fresh = await store.create_run(task=TASK, repo="/r", created_by="t")
    for decision in ("approve", "revise", "stop"):
        with pytest.raises(NotAwaitingApprovalError, match="R-0002 is RECEIVED, not waiting"):
            await store.decide(fresh.id, decision, actor="e")  # type: ignore[arg-type]
    assert (await store.get_run(fresh.id)).state == RunState.RECEIVED


async def test_approve_records_who_and_queues_the_tester(db: AsyncEngine) -> None:
    store = RunStore(db)
    run_id = await _at_approval(store)
    run = await store.decide(run_id, "approve", actor="engineer@example.invalid")
    assert run.state == RunState.APPROVED
    plan = (await store.plans(run_id))[0]
    assert plan.approved_by == "engineer@example.invalid"
    assert plan.approved_at is not None
    job = await store.active_job(run_id)
    assert job is not None
    assert job.kind == "test"
    events = await store.events(run_id)
    assert (events[-1].actor, events[-1].reason) == ("engineer@example.invalid", "plan v1 approved")


async def test_stop_cancels_without_queueing(db: AsyncEngine) -> None:
    store = RunStore(db)
    run_id = await _at_approval(store)
    assert (await store.decide(run_id, "stop", actor="e")).state == RunState.CANCELLED
    assert await store.active_job(run_id) is None


async def test_a_job_is_claimed_by_one_worker_only(db: AsyncEngine) -> None:
    store = RunStore(db)
    await store.create_run(task=TASK, repo="/r", created_by="t")
    claims = await asyncio.gather(*(store.claim_job(f"w{i}") for i in range(5)))
    claimed = [c for c in claims if c is not None]
    assert len(claimed) == 1
    assert claimed[0].attempts == 1


async def test_claim_can_be_limited_to_one_run(db: AsyncEngine) -> None:
    store = RunStore(db)
    first = await store.create_run(task=TASK, repo="/r", created_by="t")
    second = await store.create_run(task=TASK, repo="/r", created_by="t")
    job = await store.claim_job("w", run_id=second.id)
    assert job is not None
    assert job.run_id == second.id
    queued = await store.active_job(first.id)
    assert queued is not None


async def test_jobs_wait_for_run_after(db: AsyncEngine) -> None:
    store = RunStore(db)
    await store.create_run(task=TASK, repo="/r", created_by="t")
    async with db.begin() as conn:
        await conn.execute(text("UPDATE jobs SET run_after = now() + interval '1 hour'"))
    assert await store.claim_job("w") is None
