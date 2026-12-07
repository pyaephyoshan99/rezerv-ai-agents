"""Schema for a target repo's ``.agents/config.yaml`` (BUILD_SPEC.md section 9.2).

Unknown keys are rejected at every level, so a typo can't silently disable a guardrail.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Annotated, Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, field_validator

AGENTS_DIR = ".agents"
CONFIG_FILENAME = "config.yaml"

NonEmptyStr = Annotated[str, StringConstraints(min_length=1, strip_whitespace=False)]
Argv = Annotated[list[NonEmptyStr], Field(min_length=1)]
Glob = NonEmptyStr

_AREA_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class CommandsConfig(_Strict):
    allowed: list[Argv] = Field(
        default_factory=lambda: [
            ["dotnet", "build"],
            ["dotnet", "test"],
            ["dotnet", "format", "--verify-no-changes"],
        ]
    )


class PathsConfig(_Strict):
    tester_can_write: list[Glob] = Field(default_factory=lambda: ["tests/**", "**/*.Tests/**"])
    coder_cannot_write: list[Glob] = Field(default_factory=lambda: ["tests/**", "**/*.Tests/**"])
    blocked: list[Glob] = Field(default_factory=list)


class RiskConfig(_Strict):
    manual_only: list[Glob] = Field(
        default_factory=lambda: ["src/Payments/**", "src/Auth/**", "**/Migrations/**"]
    )
    max_files_changed: int = Field(default=15, gt=0)


class BudgetConfig(_Strict):
    max_cost_usd_per_run: float = Field(default=8.0, gt=0)
    max_review_rounds: int = Field(default=3, ge=1)
    max_turns_per_agent: int = Field(default=40, gt=0)


class RepoConfig(_Strict):
    base_branch: NonEmptyStr = "main"
    build: list[Argv] = Field(default_factory=lambda: [["dotnet", "build", "--nologo"]])
    test: list[Argv] = Field(default_factory=lambda: [["dotnet", "test", "--nologo"]])
    static_checks: list[Argv] = Field(default_factory=lambda: [["dotnet", "format", "--verify-no-changes"]])
    commands: CommandsConfig = Field(default_factory=CommandsConfig)
    paths: PathsConfig = Field(default_factory=PathsConfig)
    risk: RiskConfig = Field(default_factory=RiskConfig)
    budget: BudgetConfig = Field(default_factory=BudgetConfig)
    areas: dict[str, list[Glob]] = Field(default_factory=dict)

    @field_validator("areas")
    @classmethod
    def _area_names_are_safe(cls, value: dict[str, list[str]]) -> dict[str, list[str]]:
        # Area names become rule file names (rules/<area>.md), so keep them to a safe charset.
        for name in value:
            if not _AREA_NAME.fullmatch(name):
                raise ValueError(f"invalid area name {name!r}: use lowercase letters, digits, '-' or '_'")
        return value


class RepoConfigError(Exception):
    """The target repo's ``.agents/config.yaml`` is missing, unreadable or invalid."""


def config_path(repo_root: Path) -> Path:
    return repo_root / AGENTS_DIR / CONFIG_FILENAME


def parse_repo_config(data: Any, *, source: str = "<data>") -> RepoConfig:
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise RepoConfigError(f"{source}: top level must be a mapping")
    try:
        return RepoConfig.model_validate(data)
    except ValidationError as exc:
        raise RepoConfigError(f"{source}: invalid config\n{exc}") from exc


def load_repo_config(repo_root: Path) -> RepoConfig:
    """Load and validate ``<repo_root>/.agents/config.yaml``."""
    path = config_path(repo_root)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise RepoConfigError(f"{path}: not found") from exc
    except OSError as exc:
        raise RepoConfigError(f"{path}: cannot read ({exc})") from exc
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise RepoConfigError(f"{path}: invalid YAML ({exc})") from exc
    return parse_repo_config(data, source=str(path))
