"""Runs as resumable jobs: restart and resume, interruption, stale jobs, crashes, the serve loop (M4a)."""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from rezerv_agents.config import AgentRole, JobSettings
from rezerv_agents.db.engine import make_engine
from rezerv_agents.db.store import RunStore
from rezerv_agents.domain.plan import Plan
from rezerv_agents.jobs import Approval, JobRunner
from rezerv_agents.runtime.base import AgentResult
from rezerv_agents.runtime.fake import FakeRuntime
from rezerv_agents.statemachine import RunState
from tests.unit.test_pipeline import (
    BASELINE,
    FAIL_FIRST,
    GREEN,
    TASK,
    ScriptedChecks,
    git_log,
    outcome_of,
    services_for,
    settings_for,
    step_coder,
    step_planner,
    step_reviewer,
    step_tester,
)


async def _submit(store: RunStore, source_repo: Path) -> str:
    return (await store.create_run(task=TASK, repo=str(source_repo), created_by="tester")).id


async def test_run_survives_a_restart_at_plan_approval(
    db: AsyncEngine, pg_url: str, source_repo: Path, tmp_path: Path
) -> None:
    """Spec M4 done-when: stop at AWAITING_APPROVAL, restart the process, resume the run from the DB."""
    settings = settings_for(tmp_path)

    # process 1: intake, baseline, plan; then it exits while the run waits for a human
    store = RunStore(db)
    run_id = await _submit(store, source_repo)
    first = FakeRuntime([step_planner()])
    runner = JobRunner(store, services_for(settings, first, ScriptedChecks(tests=[BASELINE])), worker_id="p1")
    waiting = await runner.run_until_idle(run_id)
    assert waiting.state == RunState.AWAITING_APPROVAL
    assert await store.active_job(run_id) is None
    await db.dispose()

    # process 2: a new engine, store, runtime and checks; nothing is shared with process 1 except the DB
    engine = make_engine(pg_url)
    try:
        store2 = RunStore(engine)
        assert (await store2.get_run(run_id)).state == RunState.AWAITING_APPROVAL
        await store2.decide(run_id, "approve", actor="engineer@example.invalid", plan_version=1)
        second = FakeRuntime([step_tester(), step_coder(), step_reviewer()])
        checks = ScriptedChecks(tests=[FAIL_FIRST, GREEN])
        runner2 = JobRunner(store2, services_for(settings, second, checks), worker_id="p2")
        done = await runner2.run_until_idle(run_id)

        assert done.state == RunState.DONE, done.reason
        assert [c.role for c in second.calls] == [AgentRole.TESTER, AgentRole.CODER, AgentRole.REVIEWER]
        # the Tester used the baseline recorded by process 1 (no new baseline run)
        assert checks.calls == ["tests", "build", "tests", "static_checks"]
        report = await outcome_of(store2, run_id, settings)
        assert len(git_log(report.ws)) == 2
        assert report.cost_usd == 0.5
        plans = await store2.plans(run_id)
        assert plans[0].approved_by == "engineer@example.invalid"
        states = [e.to_state for e in await store2.events(run_id)]
        assert states == [
            RunState.RECEIVED,
            RunState.INTAKE,
            RunState.CONTEXT,
            RunState.PLANNING,
            RunState.AWAITING_APPROVAL,
            RunState.APPROVED,
            RunState.TESTING,
            RunState.CODING,
            RunState.REVIEWING,
            RunState.DONE,
        ]
    finally:
        await engine.dispose()


async def test_revise_from_another_process_sends_feedback_to_the_planner(
    db: AsyncEngine, source_repo: Path, tmp_path: Path
) -> None:
    store = RunStore(db)
    run_id = await _submit(store, source_repo)
    fake = FakeRuntime([step_planner(), step_planner()])
    runner = JobRunner(store, services_for(settings_for(tmp_path), fake, ScriptedChecks(tests=[BASELINE])))
    await runner.run_until_idle(run_id)
    await store.decide(run_id, "revise", actor="engineer", feedback="Also cover 00:00", plan_version=1)
    run = await runner.run_until_idle(run_id)

    assert run.state == RunState.AWAITING_APPROVAL
    assert "<engineer_feedback>\nAlso cover 00:00\n</engineer_feedback>" in fake.calls[1].task_input
    plans = await store.plans(run_id)
    assert [p.version for p in plans] == [1, 2]
    assert plans[0].feedback == "Also cover 00:00"


async def test_terminal_approval_of_a_plan_revised_meanwhile_shows_the_new_plan(
    db: AsyncEngine, source_repo: Path, tmp_path: Path
) -> None:
    """The engineer approves v1 in the terminal, but someone else had it revised to v2 in the meantime:
    v1's approval must not approve v2. The terminal shows v2 and asks again."""
    store = RunStore(db)
    run_id = await _submit(store, source_repo)
    fake = FakeRuntime([step_planner(), step_planner()])
    runner = JobRunner(store, services_for(settings_for(tmp_path), fake, ScriptedChecks(tests=[BASELINE])))
    shown: list[int] = []

    async def approver(plan: Plan, markdown: str) -> Approval:
        shown.append(len(await store.plans(run_id)))
        if len(shown) == 1:  # while v1 is on screen, another person asks for a revision and v2 arrives
            await store.decide(run_id, "revise", actor="other", feedback="more", plan_version=1)
            await runner.run_until_idle(run_id)
            return Approval(action="approve")
        return Approval(action="stop")

    run = await runner.drive(run_id, approver, actor="engineer")
    assert shown == [1, 2]
    assert run.state == RunState.CANCELLED
    assert all(p.approved_by is None for p in await store.plans(run_id))


async def test_interrupted_stage_needs_a_human(db: AsyncEngine, source_repo: Path, tmp_path: Path) -> None:
    """Ctrl-C (task cancellation) in a stage: the job fails, the run goes to NEEDS_HUMAN, nothing hangs."""
    started = asyncio.Event()

    class Hanging(FakeRuntime):
        async def run(self, **kwargs: Any) -> AgentResult[Any]:  # type: ignore[override]
            if kwargs["role"] is AgentRole.TESTER:
                started.set()
                await asyncio.Event().wait()
            return await super().run(**kwargs)

    store = RunStore(db)
    run_id = await _submit(store, source_repo)
    runner = JobRunner(
        store,
        services_for(settings_for(tmp_path), Hanging([step_planner()]), ScriptedChecks(tests=[BASELINE])),
    )
    await runner.run_until_idle(run_id)
    await store.decide(run_id, "approve", actor="engineer", plan_version=None)
    task = asyncio.create_task(runner.run_until_idle(run_id))
    await asyncio.wait_for(started.wait(), timeout=10)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task

    run = await store.get_run(run_id)
    assert run.state == RunState.NEEDS_HUMAN
    assert "interrupted while running the test stage" in run.reason
    assert await store.active_job(run_id) is None


async def test_jobs_of_a_dead_worker_are_recovered(
    db: AsyncEngine, source_repo: Path, tmp_path: Path
) -> None:
    store = RunStore(db)
    run_id = await _submit(store, source_repo)
    job = await store.claim_job("dead-worker")
    assert job is not None
    async with db.begin() as conn:
        await conn.execute(
            text("UPDATE jobs SET locked_at = now() - interval '4 hours' WHERE id = :id"), {"id": job.id}
        )
    messages: list[str] = []
    services = services_for(settings_for(tmp_path), FakeRuntime([]), ScriptedChecks(tests=[]))
    services.notify = messages.append
    recovered = await JobRunner(store, services).recover()

    assert recovered == [run_id]
    run = await store.get_run(run_id)
    assert run.state == RunState.NEEDS_HUMAN
    assert "worker dead-worker stopped responding" in run.reason
    assert messages == [f"[{run_id}] needs_human: its worker stopped responding"]


async def test_recent_running_jobs_are_left_alone(db: AsyncEngine, source_repo: Path, tmp_path: Path) -> None:
    store = RunStore(db)
    run_id = await _submit(store, source_repo)
    assert await store.claim_job("busy-worker") is not None
    services = services_for(settings_for(tmp_path), FakeRuntime([]), ScriptedChecks(tests=[]))
    assert await JobRunner(store, services).recover() == []
    assert (await store.get_run(run_id)).state == RunState.RECEIVED


async def test_job_for_a_run_in_another_state_is_dropped(
    db: AsyncEngine, source_repo: Path, tmp_path: Path
) -> None:
    store = RunStore(db)
    run_id = await _submit(store, source_repo)
    await store.transition(run_id, RunState.INTAKE, reason="someone else started it")
    fake = FakeRuntime([])
    checks = ScriptedChecks(tests=[])
    run = await JobRunner(store, services_for(settings_for(tmp_path), fake, checks)).run_once(run_id)

    assert run is not None
    assert run.state == RunState.INTAKE  # unchanged
    assert checks.calls == []
    assert await store.active_job(run_id) is None
    async with db.connect() as conn:
        status, error = (await conn.execute(text("SELECT status, last_error FROM jobs"))).one()
    assert status == "failed"
    assert "stale job: intake expects RECEIVED" in error


async def test_a_bug_in_a_stage_fails_the_run_and_keeps_the_runner_alive(
    db: AsyncEngine, source_repo: Path, tmp_path: Path
) -> None:
    class Broken(ScriptedChecks):
        async def build(self) -> Any:
            raise RuntimeError("boom")

    store = RunStore(db)
    run_id = await _submit(store, source_repo)
    runner = JobRunner(store, services_for(settings_for(tmp_path), FakeRuntime([]), Broken(tests=[])))
    run = await runner.run_until_idle(run_id)
    assert run.state == RunState.FAILED
    assert run.reason == "internal error: RuntimeError: boom"
    assert await store.active_job(run_id) is None


async def test_serve_runs_queued_jobs_until_stopped(
    db: AsyncEngine, source_repo: Path, tmp_path: Path
) -> None:
    store = RunStore(db)
    manual = TASK.model_copy(update={"description": "Refunds break in src/Payments/RefundService.cs"})
    first = (await store.create_run(task=manual, repo=str(source_repo), created_by="t")).id
    second = (await store.create_run(task=manual, repo=str(source_repo), created_by="t")).id
    settings = settings_for(tmp_path).model_copy(update={"jobs": JobSettings(poll_interval_seconds=0.05)})
    runner = JobRunner(store, services_for(settings, FakeRuntime([]), ScriptedChecks(tests=[])))
    stop = asyncio.Event()
    serving = asyncio.create_task(runner.serve(stop))

    async def both_done() -> None:
        while True:
            states = {(await store.get_run(r)).state for r in (first, second)}
            if states == {RunState.MANUAL_ONLY}:
                return
            await asyncio.sleep(0.05)

    await asyncio.wait_for(both_done(), timeout=10)
    stop.set()
    await asyncio.wait_for(serving, timeout=5)
