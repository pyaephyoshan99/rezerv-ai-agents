from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from rezerv_agents import __version__
from rezerv_agents.cli import app

runner = CliRunner()


def test_help_lists_commands() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "validate-config" in result.output
    assert "version" in result.output


def test_version() -> None:
    result = runner.invoke(app, ["version"])
    assert result.exit_code == 0
    assert result.output.strip() == __version__


def test_show_models_uses_config() -> None:
    result = runner.invoke(app, ["show-models"], env={"REZERV_MODELS__CODER": "custom-coder"})
    assert result.exit_code == 0
    assert "planner: claude-opus-5-5" in result.output
    assert "coder: custom-coder" in result.output


def test_validate_config_ok(sample_repo: Path) -> None:
    result = runner.invoke(app, ["validate-config", "--repo", str(sample_repo)])
    assert result.exit_code == 0, result.output
    assert result.output.startswith("ok:")


def test_validate_config_rejects_unknown_key(tmp_path: Path) -> None:
    (tmp_path / ".agents").mkdir()
    (tmp_path / ".agents" / "config.yaml").write_text("allow_everything: true\n")
    result = runner.invoke(app, ["validate-config", "--repo", str(tmp_path)])
    assert result.exit_code == 1


def test_validate_config_missing_file(tmp_path: Path) -> None:
    result = runner.invoke(app, ["validate-config", "--repo", str(tmp_path)])
    assert result.exit_code == 1


def test_missing_settings_file_exits_2(tmp_path: Path) -> None:
    result = runner.invoke(app, ["--config", str(tmp_path / "nope.yaml"), "version"])
    assert result.exit_code == 2


def test_plan_command_stops_at_the_plan(source_repo: Path, tmp_path: Path, database: str) -> None:
    """`plan` runs intake, baseline and the Planner, prints the plan, and leaves the run waiting."""
    from tests.unit import test_pipeline as tp

    obj = _run_ctx(tmp_path, [tp.step_planner(cost=0.12)], [tp.BASELINE], database)
    task_file = _task_file(tmp_path)
    args = ["plan", "--repo", str(source_repo), "--task-file", str(task_file), "--type", "bug"]
    result = runner.invoke(app, args, obj=obj)
    assert result.exit_code == 0, result.output
    assert "# Plan: Bookings crossing midnight fail" in result.output
    assert "Run R-0001: AWAITING_APPROVAL: plan v1 ready for approval" in result.output
    assert "Cost: $0.1200" in result.output
    assert "Decide with: rezerv-agents approve R-0001" in result.output
    assert (tmp_path / "ws" / "R-0001").is_dir()

    shown = runner.invoke(app, ["show", "R-0001"], obj=obj)
    assert "Run R-0001: AWAITING_APPROVAL" in shown.output


def test_plan_command_without_api_key_fails_cleanly(
    source_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rezerv_agents.cli import AppContext
    from rezerv_agents.config import Settings

    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    task_file = tmp_path / "task.md"
    task_file.write_text("# x\n")
    result = runner.invoke(
        app,
        ["plan", "--repo", str(source_repo), "--task-file", str(task_file)],
        obj=AppContext(settings=Settings(workspaces_dir=tmp_path / "ws", runs_dir=tmp_path / "runs")),
    )
    assert result.exit_code == 1
    assert "ANTHROPIC_API_KEY is not set" in result.output
    assert not (tmp_path / "ws").exists()  # nothing created before the check


def test_plan_command_on_a_non_git_repo_fails_the_run(
    tmp_path: Path, sample_repo: Path, database: str
) -> None:
    import shutil

    plain = tmp_path / "plain"
    shutil.copytree(sample_repo, plain, ignore=shutil.ignore_patterns("bin", "obj"))
    obj = _run_ctx(tmp_path, [], [], database)
    result = runner.invoke(
        app, ["plan", "--repo", str(plain), "--task-file", str(_task_file(tmp_path))], obj=obj
    )
    assert result.exit_code == 1
    assert "Run R-0001: FAILED: GitError" in result.output


# ---------------------------------------------------------------- run (M3)


@pytest.fixture
def database(db: object, pg_url: str) -> str:
    """The test database URL, emptied before the test."""
    return pg_url


def _run_ctx(tmp_path: Path, script: list[object], tests: list[object], database_url: str) -> object:
    from rezerv_agents.cli import AppContext
    from rezerv_agents.config import Settings
    from rezerv_agents.runtime.fake import FakeRuntime
    from tests.unit.test_pipeline import ScriptedChecks

    settings = Settings(
        workspaces_dir=tmp_path / "ws",
        runs_dir=tmp_path / "runs",
        transcripts_dir=tmp_path / "t",
        database_url=database_url,
    )
    fake = FakeRuntime(script)  # type: ignore[arg-type]
    checks = ScriptedChecks(tests=tests)  # type: ignore[arg-type]
    return AppContext(
        settings=settings,
        runtime_factory=lambda s: fake,
        checks_factory=lambda w, c, s: checks,
        knowledge_factory=lambda s, e: None,  # the context stage has its own tests (test_context_stage.py)
    )


def _task_file(tmp_path: Path) -> Path:
    task_file = tmp_path / "task.md"
    task_file.write_text("# Bookings crossing midnight fail\n\nA reservation from 23:00 to 01:00 throws.\n")
    return task_file


def test_run_command_approved_end_to_end(source_repo: Path, tmp_path: Path, database: str) -> None:
    import json

    from tests.unit import test_pipeline as tp

    obj = _run_ctx(
        tmp_path,
        [tp.step_planner(), tp.step_tester(), tp.step_coder(), tp.step_reviewer()],
        [tp.BASELINE, tp.FAIL_FIRST, tp.GREEN],
        database,
    )
    args = ["run", "--repo", str(source_repo), "--task-file", str(_task_file(tmp_path)), "--type", "bug"]
    result = runner.invoke(app, args, obj=obj, input="y\n")

    assert result.exit_code == 0, result.output
    assert "# Plan: Bookings crossing midnight fail" in result.output
    assert "Approve? [y/N/revise]" in result.output
    assert "Run R-0001: DONE" in result.output
    assert (
        "Branch: agent/R-0001-bookings-crossing-midnight-fail (local only, nothing pushed)" in result.output
    )
    saved = json.loads((tmp_path / "runs" / "R-0001" / "run.json").read_text())
    assert saved["outcome"] == "DONE"
    assert len(saved["commits"]) == 2
    assert saved["cost_usd"] == 0.5
    assert saved["cost_by_stage"]["reviewing"] == 0.2
    assert [s["stage"] for s in saved["stages"]][:3] == ["intake", "baseline", "planning"]
    assert (tmp_path / "runs" / "R-0001" / "plan.md").exists()


@pytest.mark.parametrize("answer", ["\n", "n\n", "no\n", "whatever\n"])
def test_run_command_default_is_stop(source_repo: Path, tmp_path: Path, answer: str, database: str) -> None:
    from tests.unit import test_pipeline as tp

    obj = _run_ctx(tmp_path, [tp.step_planner()], [tp.BASELINE], database)
    args = ["run", "--repo", str(source_repo), "--task-file", str(_task_file(tmp_path))]
    result = runner.invoke(app, args, obj=obj, input=answer)
    assert result.exit_code == 0, result.output
    assert "CANCELLED" in result.output


def test_run_command_revise(source_repo: Path, tmp_path: Path, database: str) -> None:
    from tests.unit import test_pipeline as tp

    obj = _run_ctx(tmp_path, [tp.step_planner(), tp.step_planner()], [tp.BASELINE], database)
    args = ["run", "--repo", str(source_repo), "--task-file", str(_task_file(tmp_path)), "--type", "bug"]
    result = runner.invoke(app, args, obj=obj, input="revise\nCover 00:00 too\nn\n")
    assert result.exit_code == 0, result.output
    assert result.output.count("# Plan: Bookings crossing midnight fail") == 2
    assert "What should the planner change?" in result.output


def test_run_command_needs_human_exit_code(source_repo: Path, tmp_path: Path, database: str) -> None:
    from tests.unit import test_pipeline as tp

    obj = _run_ctx(
        tmp_path,
        [tp.step_planner(), tp.step_tester(), tp.step_tester()],
        [tp.BASELINE, tp.PASSING_NEW, tp.PASSING_NEW],
        database,
    )
    args = ["run", "--repo", str(source_repo), "--task-file", str(_task_file(tmp_path)), "--type", "bug"]
    result = runner.invoke(app, args, obj=obj, input="y\n")
    assert result.exit_code == 3
    assert "NEEDS_HUMAN: fail-first check failed" in result.output


def test_run_command_without_api_key_fails_cleanly(
    source_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rezerv_agents.cli import AppContext
    from rezerv_agents.config import Settings

    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    result = runner.invoke(
        app,
        ["run", "--repo", str(source_repo), "--task-file", str(_task_file(tmp_path))],
        obj=AppContext(settings=Settings(workspaces_dir=tmp_path / "ws", runs_dir=tmp_path / "runs")),
    )
    assert result.exit_code == 1
    assert "ANTHROPIC_API_KEY is not set" in result.output
    assert not (tmp_path / "ws").exists()


def test_approval_discards_keys_typed_while_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression (M3 smoke test): an Enter pressed while the Planner ran was read as "N" and cancelled.

    Pending terminal input must be flushed right before the approval question is asked.
    """
    import asyncio
    import sys
    import termios

    from rezerv_agents import cli
    from rezerv_agents.domain.plan import Plan
    from tests.conftest import make_plan_dict

    events: list[str] = []

    class FakeTty:
        def isatty(self) -> bool:
            return True

        def fileno(self) -> int:
            return 0

    monkeypatch.setattr(sys, "stdin", FakeTty())
    monkeypatch.setattr(termios, "tcflush", lambda fd, how: events.append(f"flush {fd} {how}"))

    def fake_prompt(text: str, **_: object) -> str:
        events.append("prompt")
        return "y"

    monkeypatch.setattr(cli.typer, "prompt", fake_prompt)
    decision = asyncio.run(cli._terminal_approver(Plan.model_validate(make_plan_dict()), "# Plan"))
    assert decision.action == "approve"
    assert events == [f"flush 0 {termios.TCIFLUSH}", "prompt"]


def test_approval_without_a_terminal_does_not_flush(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    import io
    import sys
    import termios

    from rezerv_agents import cli
    from rezerv_agents.domain.plan import Plan
    from tests.conftest import make_plan_dict

    calls: list[object] = []
    monkeypatch.setattr(sys, "stdin", io.StringIO("y\n"))
    monkeypatch.setattr(termios, "tcflush", lambda *a: calls.append(a))
    monkeypatch.setattr(cli.typer, "prompt", lambda *a, **k: "y")
    asyncio.run(cli._terminal_approver(Plan.model_validate(make_plan_dict()), "# Plan"))
    assert calls == []


# ---------------------------------------------------------------- submit / approve / resume (M4a)


def test_submit_show_approve_resume(source_repo: Path, tmp_path: Path, database: str) -> None:
    """The plan can be approved from another command, and the run resumed later from the database."""
    import json

    from tests.unit import test_pipeline as tp

    obj = _run_ctx(
        tmp_path,
        [tp.step_planner(), tp.step_tester(), tp.step_coder(), tp.step_reviewer()],
        [tp.BASELINE, tp.FAIL_FIRST, tp.GREEN],
        database,
    )
    task = ["--repo", str(source_repo), "--task-file", str(_task_file(tmp_path)), "--type", "bug"]
    submitted = runner.invoke(app, ["submit", *task], obj=obj)
    assert submitted.exit_code == 0, submitted.output
    assert "R-0001 queued: Bookings crossing midnight fail" in submitted.output

    early = runner.invoke(app, ["approve", "R-0001"], obj=obj)
    assert early.exit_code == 1
    assert "R-0001 is RECEIVED, not waiting for plan approval" in early.output

    # resume runs the queued stages here; closing stdin at the approval prompt leaves the run waiting
    first = runner.invoke(app, ["resume", "R-0001"], obj=obj, input="")
    assert "Approve? [y/N/revise]" in first.output

    shown = runner.invoke(app, ["show", "R-0001"], obj=obj)
    assert shown.exit_code == 0, shown.output
    assert "Run R-0001: AWAITING_APPROVAL" in shown.output
    assert "PLANNING -> AWAITING_APPROVAL" in shown.output
    assert "# Plan: Bookings crossing midnight fail" in shown.output
    assert "Decide with: rezerv-agents approve R-0001 --plan-version 1" in shown.output

    approved = runner.invoke(app, ["approve", "R-0001"], obj=obj)
    assert approved.exit_code == 0, approved.output
    assert "R-0001: APPROVED" in approved.output

    resumed = runner.invoke(app, ["resume", "R-0001"], obj=obj)
    assert resumed.exit_code == 0, resumed.output
    assert "Run R-0001: DONE" in resumed.output
    saved = json.loads((tmp_path / "runs" / "R-0001" / "run.json").read_text())
    assert saved["outcome"] == "DONE"
    assert saved["plans"][0]["approved_by"]

    listed = runner.invoke(app, ["runs"], obj=obj)
    assert listed.exit_code == 0, listed.output
    assert "R-0001  DONE" in listed.output
    assert "$ 0.5000" in listed.output


def test_revise_and_stop_commands(source_repo: Path, tmp_path: Path, database: str) -> None:
    from tests.unit import test_pipeline as tp

    obj = _run_ctx(tmp_path, [tp.step_planner(), tp.step_planner()], [tp.BASELINE], database)
    task = ["--repo", str(source_repo), "--task-file", str(_task_file(tmp_path))]
    assert runner.invoke(app, ["submit", *task], obj=obj).exit_code == 0
    runner.invoke(app, ["resume", "R-0001"], obj=obj, input="")

    revised = runner.invoke(app, ["revise", "R-0001", "--feedback", "Cover 00:00"], obj=obj)
    assert revised.exit_code == 0, revised.output
    assert "R-0001: PLANNING" in revised.output
    runner.invoke(app, ["resume", "R-0001"], obj=obj, input="")

    shown = runner.invoke(app, ["show", "R-0001"], obj=obj)
    assert "Decide with: rezerv-agents approve R-0001 --plan-version 2" in shown.output
    stale = runner.invoke(app, ["approve", "R-0001", "--plan-version", "1"], obj=obj)
    assert stale.exit_code == 1
    assert "R-0001 now has plan v2, not v1" in stale.output
    unnamed = runner.invoke(app, ["approve", "R-0001"], obj=obj)
    assert unnamed.exit_code == 1
    assert "say which version you approve" in unnamed.output

    stopped = runner.invoke(app, ["stop", "R-0001"], obj=obj)
    assert stopped.exit_code == 0, stopped.output
    assert "R-0001: CANCELLED" in stopped.output
    again = runner.invoke(app, ["stop", "R-0001"], obj=obj)
    assert again.exit_code == 1


def test_show_unknown_run(database: str, tmp_path: Path) -> None:
    from tests.unit import test_pipeline as tp

    obj = _run_ctx(tmp_path, [], [tp.BASELINE], database)
    result = runner.invoke(app, ["show", "R-9999"], obj=obj)
    assert result.exit_code == 1
    assert "R-9999" in result.output


def test_database_unreachable_is_a_clear_error(tmp_path: Path) -> None:
    from rezerv_agents.cli import AppContext
    from rezerv_agents.config import Settings

    url = "postgresql+asyncpg://rezerv:secret-pw@127.0.0.1:1/nothing"
    result = runner.invoke(app, ["runs"], obj=AppContext(settings=Settings(database_url=url)))
    assert result.exit_code == 1
    assert "cannot reach the database at postgresql+asyncpg://rezerv:***@127.0.0.1:1/nothing" in result.output
    assert "secret-pw" not in result.output


# ---------------------------------------------------------------- kill switch (M4b)


def test_kill_switch_command(tmp_path: Path, database: str) -> None:
    obj = _run_ctx(tmp_path, [], [], database)
    assert "kill switch off" in runner.invoke(app, ["kill-switch"], obj=obj).output
    on = runner.invoke(app, ["kill-switch", "on"], obj=obj)
    assert on.exit_code == 0, on.output
    assert "kill switch ON: all model calls are refused (set by " in on.output
    assert "kill switch ON" in runner.invoke(app, ["kill-switch", "status"], obj=obj).output
    assert "kill switch off" in runner.invoke(app, ["kill-switch", "off"], obj=obj).output
    assert runner.invoke(app, ["kill-switch", "maybe"], obj=obj).exit_code == 2


def test_run_with_the_kill_switch_on_starts_nothing(source_repo: Path, tmp_path: Path, database: str) -> None:
    from tests.unit import test_pipeline as tp

    obj = _run_ctx(tmp_path, [tp.step_planner()], [tp.BASELINE], database)
    runner.invoke(app, ["kill-switch", "on"], obj=obj)
    args = ["run", "--repo", str(source_repo), "--task-file", str(_task_file(tmp_path))]
    result = runner.invoke(app, args, obj=obj)
    assert result.exit_code == 3
    assert "NEEDS_HUMAN: kill switch is on: the stage was not started" in result.output


def test_real_agents_need_the_key_for_the_gateway_only(monkeypatch: pytest.MonkeyPatch) -> None:
    from rezerv_agents.cli import AppContext, MissingCredentialsError, _agents
    from rezerv_agents.config import Settings
    from rezerv_agents.runtime.subprocess import SubprocessRuntime

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-key")
    agents = _agents(AppContext(settings=Settings()))
    assert isinstance(agents.runtime, SubprocessRuntime)
    assert agents.api_key == "sk-ant-test-key"
    assert "ANTHROPIC_API_KEY" not in str(vars(agents.runtime.settings))
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    with pytest.raises(MissingCredentialsError):
        _agents(AppContext(settings=Settings()))


async def test_real_agents_get_a_running_gateway(db: object, tmp_path: Path) -> None:
    import httpx
    from sqlalchemy.ext.asyncio import AsyncEngine

    from rezerv_agents.cli import Agents, AppContext, _agent_services
    from rezerv_agents.config import Settings
    from rezerv_agents.db.store import RunStore
    from rezerv_agents.runtime.subprocess import SubprocessRuntime

    assert isinstance(db, AsyncEngine)
    settings = Settings(transcripts_dir=tmp_path)
    agents = Agents(runtime=SubprocessRuntime(settings=settings), api_key="sk-ant-test-key")
    async with _agent_services(AppContext(settings=settings), agents, RunStore(db), port=0) as services:
        assert services.gateway is not None
        assert services.gateway.base_url.startswith("http://127.0.0.1:")
        async with httpx.AsyncClient() as client:
            response = await client.post(
                f"{services.gateway.base_url}/v1/messages",
                headers={"x-api-key": "rzg_not-a-real-token-at-all"},
                json={"model": "claude-sonnet-5-5", "messages": []},
            )
    assert response.status_code == 403
    assert response.json()["error"]["type"] == "permission_error"


async def test_fake_agents_get_no_gateway(db: object, tmp_path: Path) -> None:
    from sqlalchemy.ext.asyncio import AsyncEngine

    from rezerv_agents.cli import Agents, AppContext, _agent_services
    from rezerv_agents.config import Settings
    from rezerv_agents.db.store import RunStore
    from rezerv_agents.runtime.fake import FakeRuntime

    assert isinstance(db, AsyncEngine)
    agents = Agents(runtime=FakeRuntime([]), api_key=None)
    async with _agent_services(AppContext(settings=Settings()), agents, RunStore(db), port=0) as services:
        assert services.gateway is None
