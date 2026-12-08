"""The eval runner (M8b): whole pipeline runs on generated past tasks with ``FakeRuntime``, grading, the cost
cap and kill switch, rule proposals, the CLI, and the M8 "done when": **an eval run compares two rule sets**.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine
from typer.testing import CliRunner

from rezerv_agents.cli import AppContext, app
from rezerv_agents.config import AgentRole, Settings
from rezerv_agents.db.engine import make_engine
from rezerv_agents.db.rule_store import RuleStore
from rezerv_agents.db.store import RunStore
from rezerv_agents.domain.rule_proposal import RuleDraft
from rezerv_agents.evals.report import render_report
from rezerv_agents.evals.runner import EvalError, EvalRunner, plan_eval, with_proposal
from rezerv_agents.evals.sandbox import RuleSet, SourceRepo
from rezerv_agents.pipeline import Services
from rezerv_agents.runtime.fake import FakeRuntime
from tests.conftest import _git
from tests.unit.evals_fake import EvalChecks, happy_script, make_history
from tests.unit.rules_fake import draft_dict, make_proposal
from tests.unit.test_pipeline import BASELINE, FAIL_FIRST, GREEN, STILL_FAILING, step_reviewer

EXTRA_RULE = "## Name every eval rule set\n- Rule sets are compared by name.\n- Status: active\n"


def settings_for(tmp_path: Path, database_url: str | None = None) -> Settings:
    extra = {"database_url": database_url} if database_url else {}
    return Settings(
        workspaces_dir=tmp_path / "ws",
        runs_dir=tmp_path / "runs",
        transcripts_dir=tmp_path / "t",
        evals_dir=tmp_path / "evals",
        **extra,
    )


class Rig:
    def __init__(self, db: AsyncEngine, repo: Path, tmp_path: Path) -> None:
        self.store = RunStore(db)
        self.repo = repo
        self.tmp_path = tmp_path
        self.settings = settings_for(tmp_path)
        self.source = SourceRepo(repo, self.settings.git)

    async def run(self, script: list[Any], checks: EvalChecks, **options: Any) -> tuple[Any, FakeRuntime]:
        runtime = FakeRuntime(script)
        plan = await plan_eval(
            repo=self.repo,
            source=self.source,
            eval_id="E-test",
            out_dir=self.settings.evals_dir / "E-test",
            **options,
        )
        services = Services(settings=self.settings, runtime=runtime, checks_factory=checks)
        report = await EvalRunner(store=self.store, services=services, plan=plan, source=self.source).run()
        return report, runtime


@pytest.fixture
def rig(db: AsyncEngine, source_repo: Path, tmp_path: Path) -> Rig:
    make_history(source_repo)
    return Rig(db, source_repo, tmp_path)


def pipeline_reports(times: int) -> list[Any]:
    return [BASELINE, FAIL_FIRST, GREEN] * times


# ---------------------------------------------------------------- one rule set


async def test_a_task_passes(rig: Rig) -> None:
    checks = EvalChecks(pipeline=pipeline_reports(1), grading=[GREEN])
    report, runtime = await rig.run(happy_script(), checks)
    (result,) = report.results
    assert (result.task_id, result.rule_set, result.passed, result.state) == (
        "midnight",
        "current",
        True,
        "DONE",
    )
    assert (result.reviewer_verdict, result.review_rounds) == ("approve", 1)
    assert result.cost_usd == pytest.approx(0.5)
    assert result.hidden_tests == ["tests/Rezerv.Sample.Tests/Reservations/MidnightTests.cs"]
    assert checks.seen_hidden[0].endswith("// the fix's own version\n")  # graded with the fix's test
    (summary,) = report.summaries
    assert (summary.passed, summary.runs, summary.pass_rate) == (1, 1, 1.0)
    # the run is an ordinary run, owned by the eval, approved automatically
    run = await rig.store.get_run(result.run_id)
    assert run.created_by == "eval:E-test"
    assert run.task.source == "eval:midnight"
    assert any(e.actor == "eval:E-test" for e in await rig.store.events(run.id))
    # the report is saved; the task copy and workspace are removed
    saved = json.loads((rig.settings.evals_dir / "E-test" / "report.json").read_text())
    assert saved["results"][0]["passed"] is True
    assert not (rig.settings.evals_dir / "E-test" / "midnight-1-1").exists()
    assert not (rig.settings.workspaces_dir / run.id).exists()
    assert [c.role for c in runtime.calls] == [
        AgentRole.PLANNER,
        AgentRole.TESTER,
        AgentRole.CODER,
        AgentRole.REVIEWER,
    ]
    assert "PASS" in render_report(report)


async def test_the_agents_work_from_the_base_commit(rig: Rig) -> None:
    checks = EvalChecks(pipeline=pipeline_reports(1), grading=[GREEN])
    report, _ = await rig.run(happy_script(), checks, keep=True)
    run = await rig.store.get_run(report.results[0].run_id)
    assert run.workspace is not None
    log = _git(Path(run.workspace), "log", "--format=%s").splitlines()
    assert "Fix bookings crossing midnight (#42)" not in log  # the fix is not in the agents' history
    assert log[2].startswith("[eval] midnight: .agents from")
    assert (rig.settings.evals_dir / "E-test" / "midnight-1-1" / "source").is_dir()  # --keep


async def test_hidden_test_failure_fails_the_task(rig: Rig) -> None:
    checks = EvalChecks(pipeline=pipeline_reports(1), grading=[STILL_FAILING])
    report, _ = await rig.run(happy_script(), checks)
    (result,) = report.results
    assert (result.state, result.passed) == ("DONE", False)
    assert result.reason.startswith("tests failed with the hidden tests")


async def test_a_run_that_does_not_finish_fails_without_grading(rig: Rig) -> None:
    # the Reviewer asks for changes and the scripted Coder has nothing left: the run fails
    script = [*happy_script()[:3], step_reviewer("request_changes")]
    checks = EvalChecks(pipeline=pipeline_reports(1), grading=[])
    report, _ = await rig.run(script, checks)
    (result,) = report.results
    assert (result.state, result.passed, result.review_rounds) == ("FAILED", False, 1)
    assert result.reviewer_verdict == "request_changes"
    assert result.reason.startswith("run ended FAILED")
    assert checks.grading_paths == []


# ---------------------------------------------------------------- M8 "done when": compare two rule sets


async def test_an_eval_run_compares_two_rule_sets(rig: Rig, tmp_path: Path) -> None:
    folder = tmp_path / "rules-b"
    folder.mkdir()
    for path in (rig.repo / ".agents" / "rules").glob("*.md"):
        (folder / path.name).write_text(path.read_text())
    (folder / "general.md").write_text((folder / "general.md").read_text() + "\n" + EXTRA_RULE)
    checks = EvalChecks(pipeline=pipeline_reports(2), grading=[GREEN, STILL_FAILING])
    report, runtime = await rig.run(happy_script() * 2, checks, compare=str(folder))

    assert report.rule_sets == ["current", "rules-b"]
    assert [(r.rule_set, r.passed) for r in report.results] == [("current", True), ("rules-b", False)]
    a, b = report.summaries
    assert (a.rule_set, a.pass_rate, b.rule_set, b.pass_rate) == ("current", 1.0, "rules-b", 0.0)
    # each rule set reached the agents: only the second set's runs saw the extra rule
    planners = [c for c in runtime.calls if c.role == AgentRole.PLANNER]
    assert "Name every eval rule set" not in planners[0].system_prompt
    assert "Name every eval rule set" in planners[1].system_prompt
    text = render_report(report)
    assert "Comparison (rules-b vs current): pass rate -100%" in text
    assert "Tasks whose result changed: midnight 1/1 -> 0/1" in text


async def test_a_rule_proposal_is_compared_with_the_current_rules(rig: Rig) -> None:
    proposal = make_proposal(
        status="drafted", draft=RuleDraft.model_validate(draft_dict()), rule_markdown=EXTRA_RULE.strip()
    )
    checks = EvalChecks(pipeline=pipeline_reports(2), grading=[GREEN, GREEN])
    report, runtime = await rig.run(happy_script() * 2, checks, proposal=proposal)
    assert report.rule_sets == ["current", "current+P7"]
    assert all(r.passed for r in report.results)
    coder_prompts = [c.system_prompt for c in runtime.calls if c.role == AgentRole.CODER]
    assert "Name every eval rule set" not in coder_prompts[0]
    assert "Name every eval rule set" in coder_prompts[1]  # reservations.md, an area the task touches


def test_with_proposal_appends_to_the_area_file() -> None:
    base = RuleSet(name="current", files={"reservations.md": "## Old\n- Status: active\n"})
    proposal = make_proposal(
        draft=RuleDraft.model_validate(draft_dict()), rule_markdown="## New\n- Status: active"
    )
    merged = with_proposal(base, proposal)
    assert merged.files["reservations.md"] == "## Old\n- Status: active\n\n## New\n- Status: active\n"
    assert base.files["reservations.md"] == "## Old\n- Status: active\n"  # unchanged
    with pytest.raises(EvalError, match="no drafted rule"):
        with_proposal(base, make_proposal())


# ---------------------------------------------------------------- limits


async def test_the_cost_cap_stops_new_tasks(rig: Rig, tmp_path: Path) -> None:
    checks = EvalChecks(pipeline=pipeline_reports(1), grading=[GREEN])
    report, _ = await rig.run(happy_script(), checks, compare="main", max_cost_usd=0.4)
    assert len(report.results) == 1  # $0.50 spent: the second rule set never started
    assert report.stopped == "the eval has spent $0.50 of its $0.40 cap"
    assert "STOPPED EARLY" in render_report(report)


async def test_the_kill_switch_stops_the_eval(rig: Rig) -> None:
    await rig.store.set_kill_switch(True, actor="ops")
    report, runtime = await rig.run([], EvalChecks(pipeline=[], grading=[]))
    assert report.results == []
    assert report.stopped == "the kill switch is on"
    assert runtime.calls == []


async def test_repeat_runs_each_task_again(rig: Rig) -> None:
    checks = EvalChecks(pipeline=pipeline_reports(2), grading=[GREEN, STILL_FAILING])
    report, _ = await rig.run(happy_script() * 2, checks, repeat=2)
    assert [(r.attempt, r.passed) for r in report.results] == [(1, True), (2, False)]
    assert report.summaries[0].pass_rate == 0.5


# ---------------------------------------------------------------- refusals before any agent runs


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"only": ["nope"]}, "unknown task id"),
        ({"compare": "main", "proposal": make_proposal()}, "either --compare or --proposal"),
        ({"repeat": 0}, "--repeat"),
        ({"max_cost_usd": 0}, "--max-cost-usd"),
        ({"compare": "no-such-branch"}, "no commit"),
        ({"ref": "-x"}, "invalid git ref"),
    ],
)
async def test_bad_options_are_refused(rig: Rig, options: dict[str, Any], message: str) -> None:
    with pytest.raises(EvalError, match=message):
        await rig.run([], EvalChecks(pipeline=[], grading=[]), **options)


async def test_no_tasks_is_refused(db: AsyncEngine, source_repo: Path, tmp_path: Path) -> None:
    rig = Rig(db, source_repo, tmp_path)  # the sample's tasks.yaml is empty (real tasks are TODO(human))
    with pytest.raises(EvalError, match="has no tasks"):
        await rig.run([], EvalChecks(pipeline=[], grading=[]))


async def test_a_task_whose_commit_is_missing_is_refused(
    db: AsyncEngine, source_repo: Path, tmp_path: Path
) -> None:
    make_history(
        source_repo,
        tasks_yaml=lambda base, fix: (
            f"""tasks:
  - id: gone
    title: T
    type: bug
    description: D
    base: "{"0" * 40}"
    fix: {fix}
"""
        ),
    )
    with pytest.raises(EvalError, match="no commit"):
        await Rig(db, source_repo, tmp_path).run([], EvalChecks(pipeline=[], grading=[]))


# ---------------------------------------------------------------- the CLI


@pytest.fixture
def database(db: object, pg_url: str) -> str:
    return pg_url


def cli_context(tmp_path: Path, database: str, script: list[Any], checks: EvalChecks) -> AppContext:
    runtime = FakeRuntime(script)
    return AppContext(
        settings=settings_for(tmp_path, database),
        runtime_factory=lambda s: runtime,
        checks_factory=checks,
        knowledge_factory=lambda s, e: None,
    )


def test_eval_command(source_repo: Path, tmp_path: Path, database: str) -> None:
    make_history(source_repo)
    obj = cli_context(
        tmp_path, database, happy_script(), EvalChecks(pipeline=pipeline_reports(1), grading=[GREEN])
    )
    result = CliRunner().invoke(app, ["eval", "--repo", str(source_repo)], obj=obj)
    assert result.exit_code == 0, result.output
    assert "midnight" in result.output
    assert "1/1" in result.output
    reports = list((tmp_path / "evals").glob("E-*/report.json"))
    assert len(reports) == 1
    assert f"Full report: {reports[0]}" in result.output


def test_eval_command_stores_the_result_on_the_proposal(
    db: AsyncEngine, source_repo: Path, tmp_path: Path, database: str
) -> None:
    import asyncio

    make_history(source_repo)

    async def seed() -> int:
        engine = make_engine(database)  # this test's own event loop
        runs, rules = RunStore(engine), RuleStore(engine)
        run = await runs.create_run(task=make_task(), repo=str(source_repo), created_by="t")
        pid = await runs.add_rule_proposal(
            repo=str(source_repo), text="x", proposed_by="github:a", source_run_id=run.id
        )
        await rules.claim_for_drafting(lease_seconds=60)
        await rules.save_draft(
            pid,
            draft=RuleDraft.model_validate(draft_dict()),
            status="drafted",
            rule_markdown=EXTRA_RULE.strip(),
        )
        await engine.dispose()
        return pid

    async def stored() -> dict[str, Any] | None:
        engine = make_engine(database)
        try:
            return (await RuleStore(engine).get(pid)).eval_result
        finally:
            await engine.dispose()

    pid = asyncio.run(seed())
    obj = cli_context(
        tmp_path,
        database,
        happy_script() * 2,
        EvalChecks(pipeline=pipeline_reports(2), grading=[GREEN, GREEN]),
    )
    result = CliRunner().invoke(app, ["eval", "--repo", str(source_repo), "--proposal", str(pid)], obj=obj)
    assert result.exit_code == 0, result.output
    result_json = asyncio.run(stored())
    assert result_json is not None
    assert [s["rule_set"] for s in result_json["summaries"]] == ["current", f"current+P{pid}"]
    assert result_json["report"].endswith("report.json")


def test_eval_command_errors(source_repo: Path, tmp_path: Path, database: str) -> None:
    obj = cli_context(tmp_path, database, [], EvalChecks(pipeline=[], grading=[]))
    result = CliRunner().invoke(app, ["eval", "--repo", str(source_repo)], obj=obj)
    assert result.exit_code == 1
    assert "has no tasks" in result.output
    unknown = CliRunner().invoke(app, ["eval", "--repo", str(source_repo), "--proposal", "999"], obj=obj)
    assert unknown.exit_code == 1
    assert "rule proposal #999 not found" in unknown.output


def make_task() -> Any:
    from tests.unit.test_pipeline import TASK

    return TASK
