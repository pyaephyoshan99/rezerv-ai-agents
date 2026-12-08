"""The context stage in the pipeline (M9).

Index, summaries, Context agent, the manual-only check, and what the Planner gets.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from rezerv_agents.config import AgentRole
from rezerv_agents.db.store import RunStore
from rezerv_agents.jobs import Approval, JobRunner
from rezerv_agents.pipeline import Services
from rezerv_agents.runtime.fake import FakeRuntime, ScriptedAttempt
from rezerv_agents.runtime.tools import KNOWLEDGE_TOOLS
from tests.unit.knowledge_fake import (
    DEPOSITS,
    SERVICE,
    WINDOW,
    FakeKnowledge,
    context_output,
    step_context,
    step_summaries,
)
from tests.unit.test_pipeline import (
    APPROVE,
    BASELINE,
    FAIL_FIRST,
    GREEN,
    TASK,
    Outcome,
    ScriptedApprover,
    ScriptedChecks,
    outcome_of,
    settings_for,
    step_coder,
    step_planner,
    step_reviewer,
    step_tester,
)

STOP = Approval(action="stop")


class Rig:
    def __init__(self, engine: AsyncEngine, source_repo: Path, tmp_path: Path) -> None:
        self.store = RunStore(engine)
        self.repo = source_repo
        self.settings = settings_for(tmp_path)
        self.knowledge = FakeKnowledge()

    async def run(
        self,
        script: list[ScriptedAttempt],
        *decisions: Approval,
        tests: list[object] | None = None,
        knowledge: FakeKnowledge | None = None,
    ) -> tuple[Outcome, FakeRuntime]:
        fake = FakeRuntime(script)
        checks = ScriptedChecks(tests=tests if tests is not None else [BASELINE])  # type: ignore[arg-type]
        services = Services(
            settings=self.settings,
            runtime=fake,
            checks_factory=lambda w, c, s: checks,
            knowledge=knowledge or self.knowledge,
        )
        created = await self.store.create_run(task=TASK, repo=str(self.repo), created_by="tester")
        approver = ScriptedApprover(*(decisions or (STOP,)))
        await JobRunner(self.store, services).drive(created.id, approver, actor="engineer@example.invalid")
        return await outcome_of(self.store, created.id, self.settings), fake


@pytest.fixture
def rig(db: AsyncEngine, source_repo: Path, tmp_path: Path) -> Rig:
    return Rig(db, source_repo, tmp_path)


def stage(report: Outcome, name: str):  # type: ignore[no-untyped-def]
    found = [s for s in report.stages if s.stage == name]
    assert found, f"no {name} stage in {[s.stage for s in report.stages]}"
    return found[-1]


async def test_the_planner_starts_from_the_context_package(rig: Rig) -> None:
    script = [step_summaries(), step_context(), step_planner(), step_tester(), step_coder(), step_reviewer()]
    report, fake = await rig.run(script, APPROVE, tests=[BASELINE, FAIL_FIRST, GREEN])

    assert report.outcome == "done", report.reason
    assert [c.role for c in fake.calls] == [
        AgentRole.CONTEXT,  # folder summaries
        AgentRole.CONTEXT,  # the Context agent
        AgentRole.PLANNER,
        AgentRole.TESTER,
        AgentRole.CODER,
        AgentRole.REVIEWER,
    ]
    assert [s.stage for s in report.stages][:5] == ["intake", "baseline", "index", "summaries", "context"]
    assert stage(report, "index").output == {"files": 30, "symbols": 110, "sha": report.run.base_sha}

    # the Context agent: overview in the system prompt, lookup tools that work
    context_call = fake.calls[1]
    assert "# Repository overview" in context_call.system_prompt
    assert "SUMMARY of src/Rezerv.Sample/Reservations" in context_call.system_prompt
    assert set(KNOWLEDGE_TOOLS) <= set(context_call.allowed_tools)
    assert "write_file" not in context_call.allowed_tools
    assert all(not result.is_error for _, result in context_call.tool_results)
    assert "return new ReservationWindow(date.ToDateTime(start)" in context_call.tool_results[1][1].text
    assert "<task>" in context_call.task_input

    # the package, completed by the service
    package = stage(report, "context").output["package"]
    assert [f["path"] for f in package["relevant_files"]][:2] == [SERVICE, WINDOW]
    assert "rules/reservations.md#always-compare-booking-times-in-the-venues-time-zone" in package["rules"]
    assert "rules/general.md#keep-changes-small-and-focused" in package["rules"]
    assert package["similar_past_runs"] == []

    # the Planner: overview instead of the file list, package in its input, lookup tools
    planner = fake.calls[2]
    assert "# Repository overview" in planner.system_prompt
    assert "# Repository files" not in planner.system_prompt
    assert "Directory.Build.props" not in planner.system_prompt
    assert "    - ReservationService.cs" in planner.system_prompt  # a focus folder lists its files
    assert "<context_package>" in planner.task_input
    assert "CONTEXT-NOTES" in planner.task_input
    assert set(KNOWLEDGE_TOOLS) <= set(planner.allowed_tools)
    # the Tester, Coder and Reviewer can look up symbols too
    assert all(set(KNOWLEDGE_TOOLS) <= set(c.allowed_tools) for c in fake.calls[3:])

    costs = report.cost_by_stage()
    assert costs["summaries"] == pytest.approx(0.01)
    assert costs["context"] == pytest.approx(0.02)

    # the index lives in .git: never in the agents' commits
    assert report.ws is not None
    assert (report.ws.path / ".git" / "rezerv-knowledge" / "index.json").is_file()


async def test_summaries_are_reused_and_past_runs_are_found(rig: Rig) -> None:
    first, _ = await rig.run([step_summaries(), step_context(), step_planner()], APPROVE, STOP)
    assert first.run.id == "R-0001"
    # R-0001 got as far as an approved plan touching ReservationWindow.cs
    second, fake = await rig.run([step_context(WINDOW), step_planner()])  # no summary call this time
    assert [c.role for c in fake.calls] == [AgentRole.CONTEXT, AgentRole.PLANNER]
    package = stage(second, "context").output["package"]
    assert package["similar_past_runs"] == ["R-0001"]
    assert "SUMMARY of src/Rezerv.Sample/Reservations" in fake.calls[0].system_prompt


async def test_a_manual_only_path_found_by_context_stops_the_run(rig: Rig) -> None:
    report, fake = await rig.run([step_summaries(), step_context(SERVICE, DEPOSITS)])
    assert report.outcome == "needs_human"
    assert "the context step found manual_only" in report.reason
    assert f"touches {DEPOSITS} (manual_only: **/Payments/**)" in report.reason
    assert [c.role for c in fake.calls] == [AgentRole.CONTEXT, AgentRole.CONTEXT]  # no Planner call
    assert stage(report, "context").output["package"]["relevant_files"][1]["path"] == DEPOSITS


async def test_without_an_index_planning_goes_on_as_before(rig: Rig) -> None:
    report, fake = await rig.run([step_planner()], knowledge=FakeKnowledge(error="dotnet not found"))
    assert report.outcome == "cancelled"  # the approver stopped at the plan
    index = stage(report, "index")
    assert not index.ok
    assert "no symbol index: dotnet not found" in index.summary
    assert [c.role for c in fake.calls] == [AgentRole.PLANNER]
    planner = fake.calls[0]
    assert "# Repository files" in planner.system_prompt
    assert "<context_package>" not in planner.task_input
    assert not set(KNOWLEDGE_TOOLS) & set(planner.allowed_tools)


async def test_a_package_naming_missing_files_is_retried(rig: Rig) -> None:
    bad = ScriptedAttempt(role=AgentRole.CONTEXT, output=context_output("src/Nowhere.cs"))
    report, fake = await rig.run([step_summaries(), bad, step_context(lookups=False), step_planner()])
    assert report.outcome == "cancelled"
    retry_input = fake.calls[2].task_input
    assert "src/Nowhere.cs: no such file" in retry_input


async def test_the_model_cannot_fill_rules_or_past_runs(rig: Rig) -> None:
    sneaky = context_output() | {"similar_past_runs": ["R-9999"], "rules": ["rules/x.md#y"]}
    script = [
        step_summaries(),
        ScriptedAttempt(role=AgentRole.CONTEXT, output=sneaky),
        step_context(lookups=False),
        step_planner(),
    ]
    report, _ = await rig.run(script)
    package = stage(report, "context").output["package"]
    assert package["similar_past_runs"] == []
    assert "rules/x.md#y" not in package["rules"]


async def test_a_revised_plan_reuses_the_context(rig: Rig) -> None:
    revise = Approval(action="revise", feedback="smaller please")
    report, fake = await rig.run(
        [step_summaries(), step_context(), step_planner(), step_planner()], revise, STOP
    )
    assert [c.role for c in fake.calls] == [
        AgentRole.CONTEXT,
        AgentRole.CONTEXT,
        AgentRole.PLANNER,
        AgentRole.PLANNER,
    ]
    assert "<context_package>" in fake.calls[3].task_input
    assert len([s for s in report.stages if s.stage == "context"]) == 1


async def test_the_context_agent_has_its_own_cost_cap(rig: Rig) -> None:
    expensive = ScriptedAttempt(role=AgentRole.CONTEXT, output=context_output(), cost_usd=0.6)
    report, _ = await rig.run([step_summaries(), expensive])
    assert report.outcome == "needs_human"
    assert "budget exceeded" in report.reason
    assert "exceeds $0.50" in report.reason
