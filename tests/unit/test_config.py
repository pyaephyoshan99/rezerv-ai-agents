from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from rezerv_agents.config import AgentRole, ConfigFileError, Settings, load_settings


def test_default_models_follow_spec() -> None:
    models = Settings().models
    assert models.for_role(AgentRole.INTAKE) == "claude-haiku-5-5"
    assert models.for_role(AgentRole.CONTEXT) == "claude-haiku-5-5"
    assert models.for_role(AgentRole.PLANNER) == "claude-opus-5-5"
    assert models.for_role(AgentRole.TESTER) == "claude-sonnet-5-5"
    assert models.for_role(AgentRole.CODER) == "claude-sonnet-5-5"
    assert models.for_role(AgentRole.REVIEWER) == "claude-opus-5-5"
    assert models.for_role(AgentRole.RULE_DRAFTER) == "claude-haiku-5-5"


def test_every_role_has_a_model() -> None:
    models = Settings().models
    for role in AgentRole:
        assert models.for_role(role)


def test_env_overrides_one_model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REZERV_MODELS__PLANNER", "claude-sonnet-5-5")
    settings = Settings()
    assert settings.models.planner == "claude-sonnet-5-5"
    assert settings.models.reviewer == "claude-opus-5-5"


def test_command_defaults_follow_spec() -> None:
    commands = Settings().commands
    assert commands.timeout_seconds == 600
    assert commands.output_cap_bytes == 20_000


def test_yaml_file_is_loaded_and_env_wins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = tmp_path / "settings.yaml"
    cfg.write_text("log_level: DEBUG\nmodels:\n  coder: model-from-file\n  tester: tester-from-file\n")
    monkeypatch.setenv("REZERV_MODELS__TESTER", "tester-from-env")

    settings = load_settings(cfg)

    assert settings.log_level == "DEBUG"
    assert settings.models.coder == "model-from-file"
    assert settings.models.tester == "tester-from-env"


def test_unknown_key_in_yaml_is_rejected(tmp_path: Path) -> None:
    cfg = tmp_path / "settings.yaml"
    cfg.write_text("modles:\n  coder: typo\n")
    with pytest.raises(ValidationError):
        load_settings(cfg)


def test_unknown_model_role_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REZERV_MODELS__DESIGNER", "x")
    with pytest.raises(ValidationError):
        Settings()


def test_missing_settings_file_raises(tmp_path: Path) -> None:
    with pytest.raises(ConfigFileError):
        load_settings(tmp_path / "nope.yaml")


def test_dotenv_file_is_ignored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".env").write_text("REZERV_LOG_LEVEL=DEBUG\n")
    monkeypatch.chdir(tmp_path)
    assert Settings().log_level == "INFO"


def test_settings_are_immutable() -> None:
    settings = Settings()
    with pytest.raises(ValidationError):
        settings.log_level = "DEBUG"  # type: ignore[misc]


def test_git_and_workspace_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Settings()
    assert settings.git.author_name == "rezerv-agents"
    assert settings.git.author_email == "rezerv-agents@localhost"
    assert settings.workspaces_dir == Path("var/workspaces")
    monkeypatch.setenv("REZERV_GIT__AUTHOR_NAME", "rezerv-bot")
    assert Settings().git.author_name == "rezerv-bot"


def test_asana_settings_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REZERV_ASANA__PROJECT_GID", "7001")
    monkeypatch.setenv(
        "REZERV_ASANA__FIELDS", '{"agent_status": "1", "repo": "2", "risk": "3", "run_id": "4"}'
    )
    monkeypatch.setenv("REZERV_ASANA__ALLOWED_USERS", '["2001"]')
    monkeypatch.setenv("REZERV_ASANA__REPOS", '{"Backend": "rezerv/rezerv-backend"}')
    settings = Settings()
    assert settings.asana.enabled
    assert settings.asana.fields is not None
    assert settings.asana.fields.run_id == "4"
    assert settings.asana.is_allowed("2001")
    assert settings.asana.repos == {"Backend": "rezerv/rezerv-backend"}


def test_asana_is_off_by_default() -> None:
    assert not Settings().asana.enabled
