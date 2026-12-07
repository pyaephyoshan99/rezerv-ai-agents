"""Service settings: environment variables plus an optional YAML config file.

Precedence (highest first): explicit keyword arguments, environment variables (``REZERV_`` prefix,
``__`` for nesting, e.g. ``REZERV_MODELS__PLANNER``), the YAML config file, then the defaults below.

No secrets live here. Credentials (Claude API key, GitHub App key, Asana token) are read at runtime from
the environment or the secret store by the components that need them, never from a committed file.
"""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    YamlConfigSettingsSource,
)


class AgentRole(StrEnum):
    """Every role that makes model calls. Section 6.2 of BUILD_SPEC.md, plus rule drafting (9.4)."""

    INTAKE = "intake"
    CONTEXT = "context"
    PLANNER = "planner"
    TESTER = "tester"
    CODER = "coder"
    REVIEWER = "reviewer"
    RULE_DRAFTER = "rule_drafter"


class ModelSettings(BaseModel):
    """Model ID per agent role. Defaults follow BUILD_SPEC.md section 6.2; override per role via config."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    intake: str = "claude-haiku-5-5"
    context: str = "claude-haiku-5-5"
    planner: str = "claude-opus-5-5"
    tester: str = "claude-sonnet-5-5"
    coder: str = "claude-sonnet-5-5"
    reviewer: str = "claude-opus-5-5"
    rule_drafter: str = "claude-haiku-5-5"

    def for_role(self, role: AgentRole) -> str:
        model: str = getattr(self, role.value)
        return model


class CommandSettings(BaseModel):
    """Defaults for the safe command runner (BUILD_SPEC.md section 7.3)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    timeout_seconds: int = Field(default=600, gt=0)
    output_cap_bytes: int = Field(default=20_000, gt=0)
    env_allowlist: tuple[str, ...] = (
        "PATH",
        "HOME",
        "LANG",
        "LC_ALL",
        "TMPDIR",
        "DOTNET_CLI_TELEMETRY_OPTOUT",
        "DOTNET_NOLOGO",
        "DOTNET_CLI_HOME",
        "NUGET_PACKAGES",
    )


class GitSettings(BaseModel):
    """Identity used for agent commits in run workspaces."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    author_name: str = Field(default="rezerv-agents", min_length=1)
    author_email: str = Field(default="rezerv-agents@localhost", min_length=3)


class JobSettings(BaseModel):
    """The Postgres-backed job runner (stages as resumable jobs)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    poll_interval_seconds: float = Field(default=1.0, gt=0)
    # A job still "running" after this long belonged to a process that died; its run goes to NEEDS_HUMAN.
    stale_after_seconds: int = Field(default=3 * 60 * 60, gt=0)


# Local development database from docker/compose.dev.yml: bound to 127.0.0.1, no password (trust auth).
# Real deployments set REZERV_DATABASE_URL; credentials never live in code or config files.
DEV_DATABASE_URL = "postgresql+asyncpg://rezerv@127.0.0.1:5433/rezerv_agents"


class Settings(BaseSettings):
    """Top-level settings for the control service and CLI."""

    model_config = SettingsConfigDict(
        env_prefix="REZERV_",
        env_nested_delimiter="__",
        extra="forbid",
        frozen=True,
    )

    environment: Literal["local", "test", "staging", "production"] = "local"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    models: ModelSettings = ModelSettings()
    commands: CommandSettings = CommandSettings()
    git: GitSettings = GitSettings()
    transcripts_dir: Path = Path("var/transcripts")
    workspaces_dir: Path = Path("var/workspaces")
    runs_dir: Path = Path("var/runs")
    database_url: str = DEV_DATABASE_URL
    jobs: JobSettings = JobSettings()
    prompts_dir: Path = Field(default_factory=lambda: _default_prompts_dir())

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        # dotenv is deliberately not a source: .env files are a common way secrets end up in Git.
        return (
            init_settings,
            env_settings,
            YamlConfigSettingsSource(settings_cls),
            file_secret_settings,
        )


def _default_prompts_dir() -> Path:
    # src/rezerv_agents/config.py -> repository root /prompts (editable install and the worker image's
    # /opt/rezerv-agents layout). Override with REZERV_PROMPTS_DIR when installed elsewhere.
    return Path(__file__).resolve().parents[2] / "prompts"


class ConfigFileError(Exception):
    """The settings file is missing or unreadable."""


def load_settings(config_file: Path | None = None) -> Settings:
    """Build settings from the environment and, optionally, a YAML file.

    Returns a fresh object every call; callers pass it explicitly (no global settings).
    """
    if config_file is None:
        return Settings()
    if not config_file.is_file():
        raise ConfigFileError(f"settings file not found: {config_file}")

    class _FileSettings(Settings):
        model_config = SettingsConfigDict(yaml_file=config_file)

    return _FileSettings()
