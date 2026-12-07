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


def test_plan_command_with_fake_runtime(source_repo: Path, tmp_path: Path) -> None:
    import json

    from rezerv_agents.cli import AppContext
    from rezerv_agents.config import Settings
    from rezerv_agents.runtime.fake import FakeRuntime, ScriptedAttempt
    from tests.conftest import make_plan_dict

    settings = Settings(
        workspaces_dir=tmp_path / "ws", runs_dir=tmp_path / "runs", transcripts_dir=tmp_path / "t"
    )
    fake = FakeRuntime([ScriptedAttempt(output=make_plan_dict(bug=True), cost_usd=0.12)])
    task_file = tmp_path / "task.md"
    task_file.write_text("# Bookings crossing midnight fail\n\nA reservation from 23:00 to 01:00 throws.\n")

    result = runner.invoke(
        app,
        ["plan", "--repo", str(source_repo), "--task-file", str(task_file), "--type", "bug"],
        obj=AppContext(settings=settings, runtime_factory=lambda s: fake),
    )
    assert result.exit_code == 0, result.output
    assert "# Plan: Bookings crossing midnight fail" in result.output
    saved = json.loads((tmp_path / "runs" / "R-0001" / "plan.json").read_text())
    assert saved["run_id"] == "R-0001"
    assert saved["branch"] == "agent/R-0001-bookings-crossing-midnight-fail"
    assert saved["cost_usd"] == 0.12
    assert saved["plan"]["acceptance_criteria"][0]["id"] == "AC1"
    assert (tmp_path / "runs" / "R-0001" / "plan.md").exists()
    assert (tmp_path / "ws" / "R-0001").is_dir()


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


def test_plan_command_rejects_non_git_repo(tmp_path: Path, sample_repo: Path) -> None:
    import shutil

    from rezerv_agents.cli import AppContext
    from rezerv_agents.config import Settings
    from rezerv_agents.runtime.fake import FakeRuntime

    plain = tmp_path / "plain"
    shutil.copytree(sample_repo, plain, ignore=shutil.ignore_patterns("bin", "obj"))
    task_file = tmp_path / "task.md"
    task_file.write_text("# x\n")
    result = runner.invoke(
        app,
        ["plan", "--repo", str(plain), "--task-file", str(task_file)],
        obj=AppContext(
            settings=Settings(workspaces_dir=tmp_path / "ws", runs_dir=tmp_path / "runs"),
            runtime_factory=lambda s: FakeRuntime([]),
        ),
    )
    assert result.exit_code == 1
    assert "error:" in result.output
