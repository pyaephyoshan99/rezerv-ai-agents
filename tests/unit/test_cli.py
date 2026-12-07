from __future__ import annotations

from pathlib import Path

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
