"""Stage jobs with the gateway: per-job tokens, budget and kill-switch refusals, the kill switch itself.

``GatewayFake`` stands in for ``SubprocessRuntime``: it receives the job's gateway token exactly as the real
one does, checks the token against the gateway store, and records each scripted call in ``llm_calls``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from rezerv_agents.config import AgentRole
from rezerv_agents.db.store import RunStore
from rezerv_agents.gateway.pricing import CallUsage
from rezerv_agents.gateway.store import GatewayStore, hash_token
from rezerv_agents.jobs import JobRunner
from rezerv_agents.pipeline import GatewayAccess, Services
from rezerv_agents.runtime.base import AgentResult, AgentRuntimeError
from rezerv_agents.runtime.fake import FakeRuntime
from rezerv_agents.runtime.subprocess import GatewayCredentials, Meter, SubprocessRuntime
from rezerv_agents.statemachine import RunState
from tests.unit.test_pipeline import (
    APPROVE,
    BASELINE,
    FAIL_FIRST,
    GREEN,
    TASK,
    ScriptedApprover,
    ScriptedChecks,
    settings_for,
    step_coder,
    step_planner,
    step_reviewer,
    step_tester,
)


class GatewayFake(SubprocessRuntime):
    def __init__(
        self, fake: FakeRuntime, store: GatewayStore, refuse: dict[AgentRole, str] | None = None
    ) -> None:
        super().__init__(settings=settings_for(Path("/unused")))
        self.fake = fake
        self.store = store
        self.refuse = refuse or {}
        self.tokens: list[tuple[str, str]] = []  # (role, token)

    def bind(self, credentials: GatewayCredentials, meter: Meter) -> Any:
        outer = self

        class Bound:
            async def run(self, **kwargs: Any) -> AgentResult[Any]:
                role: AgentRole = kwargs["role"]
                token = credentials.token
                outer.tokens.append((role.value, token))
                grant = await outer.store.grant(token)
                assert grant is not None, "the job's token must be valid while it runs"
                if role in outer.refuse:  # what the real gateway does on a refusal
                    await outer.store.refuse(hash_token(token), outer.refuse[role])
                    raise AgentRuntimeError("agent failed: error_during_execution (HTTP 403)")
                result = await outer.fake.run(**kwargs)
                await outer.store.record_call(
                    grant,
                    model=kwargs["model"],
                    status_code=200,
                    usage=CallUsage(input_tokens=100, output_tokens=10),
                    cost_usd=result.cost_usd,
                    duration_ms=1,
                )
                totals = await meter()
                return result.model_copy(update={"cost_usd": totals.cost_usd})

        return Bound()


async def _drive(
    db: AsyncEngine,
    source_repo: Path,
    tmp_path: Path,
    runtime: SubprocessRuntime,
    checks: ScriptedChecks,
    *,
    gateway: bool = True,
) -> str:
    store = RunStore(db)
    services = Services(
        settings=settings_for(tmp_path),
        runtime=runtime,
        checks_factory=lambda w, c, s: checks,
        gateway=GatewayAccess(base_url="http://gateway.invalid", store=GatewayStore(db)) if gateway else None,
    )
    run = await store.create_run(task=TASK, repo=str(source_repo), created_by="t")
    await JobRunner(store, services).drive(run.id, ScriptedApprover(APPROVE), actor="engineer")
    return run.id


async def test_every_job_gets_its_own_token_and_every_call_is_recorded(
    db: AsyncEngine, source_repo: Path, tmp_path: Path
) -> None:
    gw = GatewayStore(db)
    runtime = GatewayFake(
        FakeRuntime([step_planner(0.1), step_tester(0.2), step_coder(0.3), step_reviewer(cost=0.4)]), gw
    )
    run_id = await _drive(
        db, source_repo, tmp_path, runtime, ScriptedChecks(tests=[BASELINE, FAIL_FIRST, GREEN])
    )

    run = await RunStore(db).get_run(run_id)
    assert run.state == RunState.DONE, run.reason
    roles = [role for role, _ in runtime.tokens]
    assert roles == ["planner", "tester", "coder", "reviewer"]
    assert len({token for _, token in runtime.tokens}) == 4  # one token per job
    for _, token in runtime.tokens:
        assert await gw.grant(token) is None  # revoked when its job ended

    calls = await gw.calls(run_id)
    assert [c.stage for c in calls] == ["planning", "testing", "coding", "reviewing"]
    results = await RunStore(db).stage_results(run_id)
    assert sum(c.cost_usd for c in calls) == pytest.approx(1.0)
    assert sum(r.cost_usd for r in results) == pytest.approx(sum(c.cost_usd for c in calls))


async def test_budget_refusal_moves_the_run_to_needs_human(
    db: AsyncEngine, source_repo: Path, tmp_path: Path
) -> None:
    gw = GatewayStore(db)
    reason = "budget exceeded: $50.00 spent today (UTC) of the $50.00 daily limit"
    runtime = GatewayFake(FakeRuntime([step_planner()]), gw, refuse={AgentRole.TESTER: reason})
    run_id = await _drive(db, source_repo, tmp_path, runtime, ScriptedChecks(tests=[BASELINE]))

    run = await RunStore(db).get_run(run_id)
    assert run.state == RunState.NEEDS_HUMAN
    assert run.reason == reason


async def test_kill_switch_refusal_mid_stage_moves_the_run_to_needs_human(
    db: AsyncEngine, source_repo: Path, tmp_path: Path
) -> None:
    gw = GatewayStore(db)
    runtime = GatewayFake(
        FakeRuntime([]), gw, refuse={AgentRole.PLANNER: "kill switch is on: all model calls are stopped"}
    )
    run_id = await _drive(db, source_repo, tmp_path, runtime, ScriptedChecks(tests=[BASELINE]))
    run = await RunStore(db).get_run(run_id)
    assert run.state == RunState.NEEDS_HUMAN
    assert run.reason.startswith("kill switch is on")


async def test_kill_switch_stops_queued_stages_before_they_start(
    db: AsyncEngine, source_repo: Path, tmp_path: Path
) -> None:
    store = RunStore(db)
    await store.set_kill_switch(True, actor="ops")
    checks = ScriptedChecks(tests=[])
    fake = FakeRuntime([])
    run_id = await _drive(db, source_repo, tmp_path, GatewayFake(fake, GatewayStore(db)), checks)

    run = await store.get_run(run_id)
    assert run.state == RunState.NEEDS_HUMAN
    assert run.reason == "kill switch is on: the stage was not started"
    assert checks.calls == []
    assert fake.calls == []
    async with db.connect() as conn:
        status = (await conn.execute(text("SELECT status FROM jobs"))).scalar_one()
    assert status == "failed"


async def test_kill_switch_while_waiting_for_approval(
    db: AsyncEngine, source_repo: Path, tmp_path: Path
) -> None:
    store = RunStore(db)
    fake = FakeRuntime([step_planner(), step_tester()])
    services = Services(
        settings=settings_for(tmp_path),
        runtime=fake,
        checks_factory=lambda w, c, s: ScriptedChecks(tests=[BASELINE]),
    )
    runner = JobRunner(store, services)
    run = await store.create_run(task=TASK, repo=str(source_repo), created_by="t")
    assert (await runner.run_until_idle(run.id)).state == RunState.AWAITING_APPROVAL

    await store.set_kill_switch(True, actor="ops")
    await store.decide(run.id, "approve", actor="engineer", plan_version=None)
    after = await runner.run_until_idle(run.id)
    assert after.state == RunState.NEEDS_HUMAN
    assert [c.role for c in fake.calls] == [AgentRole.PLANNER]  # the Tester never started


async def test_kill_switch_is_recorded_with_who_and_when(db: AsyncEngine) -> None:
    store = RunStore(db)
    assert (await store.kill_switch()).on is False
    state = await store.set_kill_switch(True, actor="ops@example.invalid")
    assert state.on
    assert state.changed_by == "ops@example.invalid"
    assert state.changed_at is not None
    assert (await store.kill_switch()).on is True
    assert (await store.set_kill_switch(False, actor="ops")).on is False
    assert (await store.kill_switch()).on is False


async def test_real_agents_without_a_gateway_fail(db: AsyncEngine, source_repo: Path, tmp_path: Path) -> None:
    runtime = GatewayFake(FakeRuntime([]), GatewayStore(db))
    run_id = await _drive(db, source_repo, tmp_path, runtime, ScriptedChecks(tests=[BASELINE]), gateway=False)
    run = await RunStore(db).get_run(run_id)
    assert run.state == RunState.FAILED
    assert "no gateway is running" in run.reason
