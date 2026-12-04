from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from rezerv_agents.domain.repo_config import (
    RepoConfig,
    RepoConfigError,
    load_repo_config,
    parse_repo_config,
)

SPEC_EXAMPLE = """
base_branch: main
build: [["dotnet", "build", "--nologo"]]
test: [["dotnet", "test", "--nologo"]]
static_checks: [["dotnet", "format", "--verify-no-changes"]]
commands:
  allowed:
    - ["dotnet", "build"]
    - ["dotnet", "test"]
    - ["dotnet", "format", "--verify-no-changes"]
paths:
  tester_can_write: ["tests/**", "**/*.Tests/**"]
  coder_cannot_write: ["tests/**", "**/*.Tests/**"]
  blocked: []
risk:
  manual_only: ["src/Payments/**", "src/Auth/**", "**/Migrations/**"]
  max_files_changed: 15
budget:
  max_cost_usd_per_run: 8
  max_review_rounds: 3
  max_turns_per_agent: 40
areas:
  reservations: ["src/Reservations/**", "src/Waitlist/**"]
  api: ["src/Api/**"]
"""


def _write(repo: Path, text: str) -> Path:
    (repo / ".agents").mkdir(parents=True, exist_ok=True)
    (repo / ".agents" / "config.yaml").write_text(text)
    return repo


def test_spec_example_parses(tmp_path: Path) -> None:
    cfg = load_repo_config(_write(tmp_path, SPEC_EXAMPLE))
    assert cfg.base_branch == "main"
    assert cfg.commands.allowed[2] == ["dotnet", "format", "--verify-no-changes"]
    assert cfg.risk.max_files_changed == 15
    assert cfg.budget.max_cost_usd_per_run == 8
    assert cfg.areas["reservations"] == ["src/Reservations/**", "src/Waitlist/**"]


def test_fixture_repo_config_is_valid(sample_repo: Path) -> None:
    cfg = load_repo_config(sample_repo)
    assert "reservations" in cfg.areas


def test_empty_file_gives_spec_defaults(tmp_path: Path) -> None:
    cfg = load_repo_config(_write(tmp_path, ""))
    assert cfg == RepoConfig()
    assert cfg.paths.tester_can_write == ["tests/**", "**/*.Tests/**"]
    assert cfg.paths.coder_cannot_write == ["tests/**", "**/*.Tests/**"]
    assert cfg.budget.max_review_rounds == 3


@pytest.mark.parametrize(
    "data",
    [
        {"unknown_top_level": 1},
        {"paths": {"tester_can_write": ["tests/**"], "testr_can_write": ["src/**"]}},
        {"commands": {"allowed": [["dotnet", "test"]], "allow_all": True}},
        {"budget": {"max_cost_usd": 100}},
        {"risk": {"manual_only": [], "auto_approve": True}},
    ],
)
def test_unknown_keys_are_rejected(data: dict[str, Any]) -> None:
    with pytest.raises(RepoConfigError):
        parse_repo_config(data)


@pytest.mark.parametrize(
    "data",
    [
        {"commands": {"allowed": [[]]}},  # empty argv prefix would allow every command
        {"commands": {"allowed": [[""]]}},
        {"commands": {"allowed": ["dotnet test"]}},  # shell string, not argv
        {"build": [[]]},
        {"budget": {"max_cost_usd_per_run": 0}},
        {"budget": {"max_cost_usd_per_run": -1}},
        {"budget": {"max_review_rounds": 0}},
        {"risk": {"max_files_changed": 0}},
        {"paths": {"blocked": [""]}},
        {"base_branch": ""},
    ],
)
def test_invalid_values_are_rejected(data: dict[str, Any]) -> None:
    with pytest.raises(RepoConfigError):
        parse_repo_config(data)


@pytest.mark.parametrize("name", ["../secrets", "Reservations", "a/b", "", "-x"])
def test_unsafe_area_names_are_rejected(name: str) -> None:
    with pytest.raises(RepoConfigError):
        parse_repo_config({"areas": {name: ["src/**"]}})


def test_non_mapping_top_level_is_rejected() -> None:
    with pytest.raises(RepoConfigError):
        parse_repo_config(["base_branch", "main"])


def test_missing_file_raises(tmp_path: Path) -> None:
    with pytest.raises(RepoConfigError, match="not found"):
        load_repo_config(tmp_path)


def test_invalid_yaml_raises(tmp_path: Path) -> None:
    with pytest.raises(RepoConfigError, match="invalid YAML"):
        load_repo_config(_write(tmp_path, "base_branch: [unclosed\n"))


def test_yaml_tags_are_not_executed(tmp_path: Path) -> None:
    with pytest.raises(RepoConfigError):
        load_repo_config(_write(tmp_path, "base_branch: !!python/object/apply:os.system ['true']\n"))
