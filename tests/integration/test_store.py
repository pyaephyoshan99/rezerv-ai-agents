"""RunStore against PostgreSQL: run numbers, atomic changes, refusals, job claiming."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from rezerv_agents.db.store import (
    Change,
    NewStageResult,
    NoPlanError,
    NotAwaitingApprovalError,
    RunStore,
    StalePlanError,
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
        await store.decide(no_plan, "approve", actor="e", plan_version=None)
    assert (await store.get_run(no_plan)).state == RunState.AWAITING_APPROVAL

    fresh = await store.create_run(task=TASK, repo="/r", created_by="t")
    for decision in ("approve", "revise", "stop"):
        with pytest.raises(NotAwaitingApprovalError, match="R-0002 is RECEIVED, not waiting"):
            await store.decide(fresh.id, decision, actor="e", plan_version=None)  # type: ignore[arg-type]
    assert (await store.get_run(fresh.id)).state == RunState.RECEIVED


async def test_approve_records_who_and_queues_the_tester(db: AsyncEngine) -> None:
    store = RunStore(db)
    run_id = await _at_approval(store)
    run = await store.decide(run_id, "approve", actor="engineer@example.invalid", plan_version=1)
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
    assert (await store.decide(run_id, "stop", actor="e", plan_version=1)).state == RunState.CANCELLED
    assert await store.active_job(run_id) is None


async def _revised(store: RunStore, run_id: str) -> None:
    """Send ``run_id``'s plan back for revision and post plan v2."""
    await store.decide(run_id, "revise", actor="other", feedback="more tests", plan_version=None)
    job = await store.claim_job("w", run_id=run_id)
    assert job is not None
    await store.apply(
        run_id,
        Change(
            plan=Plan.model_validate(make_plan_dict()),
            transitions=[(RunState.AWAITING_APPROVAL, "")],
            finish_job=job.id,
        ),
    )


async def test_approving_an_older_plan_version_changes_nothing(db: AsyncEngine) -> None:
    store = RunStore(db)
    run_id = await _at_approval(store)
    await _revised(store, run_id)  # the engineer is still looking at v1
    before = await store.events(run_id)
    with pytest.raises(StalePlanError, match=f"{run_id} now has plan v2, not v1") as caught:
        await store.decide(run_id, "approve", actor="e", plan_version=1)
    assert caught.value.latest == 2
    assert (await store.get_run(run_id)).state == RunState.AWAITING_APPROVAL
    assert all(p.approved_by is None for p in await store.plans(run_id))
    assert await store.active_job(run_id) is None  # the Tester is not queued
    assert await store.events(run_id) == before


async def test_approving_without_a_version_is_refused_once_the_plan_was_revised(db: AsyncEngine) -> None:
    store = RunStore(db)
    run_id = await _at_approval(store)
    await _revised(store, run_id)
    with pytest.raises(StalePlanError, match="say which version"):
        await store.decide(run_id, "approve", actor="e", plan_version=None)
    assert (await store.get_run(run_id)).state == RunState.AWAITING_APPROVAL
    run = await store.decide(run_id, "approve", actor="e", plan_version=2)
    assert run.state == RunState.APPROVED
    assert [p.approved_by for p in await store.plans(run_id)] == [None, "e"]


async def test_revising_an_older_plan_version_is_refused(db: AsyncEngine) -> None:
    store = RunStore(db)
    run_id = await _at_approval(store)
    await _revised(store, run_id)
    with pytest.raises(StalePlanError):
        await store.decide(run_id, "revise", actor="e", feedback="x", plan_version=1)
    assert (await store.get_run(run_id)).state == RunState.AWAITING_APPROVAL
    assert (await store.plans(run_id))[-1].feedback is None


async def test_stop_works_whatever_version_was_shown(db: AsyncEngine) -> None:
    store = RunStore(db)
    run_id = await _at_approval(store)
    await _revised(store, run_id)
    assert (await store.decide(run_id, "stop", actor="e", plan_version=1)).state == RunState.CANCELLED


async def test_a_revision_and_its_rule_proposal_are_saved_together(db: AsyncEngine) -> None:
    store = RunStore(db)
    run_id = await _at_approval(store)
    async with db.begin() as conn:  # make saving the proposal fail
        await conn.execute(
            text(
                "CREATE FUNCTION fail_proposal() RETURNS trigger LANGUAGE plpgsql AS "
                "$$ BEGIN RAISE EXCEPTION 'proposal insert failed'; END $$"
            )
        )
        await conn.execute(
            text(
                "CREATE TRIGGER fail_proposal BEFORE INSERT ON rule_proposals "
                "FOR EACH ROW EXECUTE FUNCTION fail_proposal()"
            )
        )
    try:
        with pytest.raises(DBAPIError):
            await store.revise_with_rule(run_id, actor="e", feedback="x", plan_version=1, rule="Use UTC.")
    finally:
        async with db.begin() as conn:
            await conn.execute(text("DROP TRIGGER fail_proposal ON rule_proposals"))
            await conn.execute(text("DROP FUNCTION fail_proposal()"))
    assert (await store.get_run(run_id)).state == RunState.AWAITING_APPROVAL  # nothing half-done
    assert (await store.plans(run_id))[-1].feedback is None
    run, proposal = await store.revise_with_rule(
        run_id, actor="e", feedback="x", plan_version=1, rule="Use UTC."
    )
    assert run.state == RunState.PLANNING
    (saved,) = await store.rule_proposals("/r")
    assert (saved["id"], saved["text"], saved["source"]) == (proposal, "Use UTC.", "console")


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
