"""Deterministic Intake rules (BUILD_SPEC.md section 7.5)."""

from __future__ import annotations

from rezerv_agents.agents.intake import assess_plan, assess_task, paths_in_text
from rezerv_agents.domain.plan import Plan
from rezerv_agents.domain.repo_config import RepoConfig, RiskConfig
from rezerv_agents.domain.task import Task
from tests.conftest import make_plan_dict

CFG = RepoConfig()


def task(text: str, task_type: str = "bug") -> Task:
    return Task(title="t", description=text, task_type=task_type)  # type: ignore[arg-type]


def test_paths_in_text() -> None:
    text = "Crash in src/Reservations/Window.cs and src/Payments/Refund.cs. See src/Reservations/Window.cs."
    assert paths_in_text(text) == ["src/Reservations/Window.cs", "src/Payments/Refund.cs"]


def test_plain_task_proceeds() -> None:
    result = assess_task(task("Bookings crossing midnight fail"), CFG)
    assert result.decision == "proceed"
    assert result.task_type == "bug"


def test_manual_only_path_in_task_text() -> None:
    result = assess_task(task("Refunds are wrong in src/Payments/RefundService.cs"), CFG)
    assert result.decision == "manual_only"
    assert result.risk == "high"
    assert "src/Payments/**" in result.reasons[0]


def test_manual_only_is_case_insensitive_and_matches_migrations_anywhere() -> None:
    assert assess_task(task("edit SRC/AUTH/Login.cs"), CFG).decision == "manual_only"
    assert assess_task(task("add db/Migrations/2026_x.cs"), CFG).decision == "manual_only"


def test_too_many_files_means_split() -> None:
    cfg = RepoConfig(risk=RiskConfig(manual_only=[], max_files_changed=2))
    result = assess_task(task("touch src/a/1.cs src/a/2.cs src/a/3.cs"), cfg)
    assert result.decision == "split"
    assert result.estimated_files == 3


def test_manual_only_wins_over_split() -> None:
    cfg = RepoConfig(risk=RiskConfig(manual_only=["src/Payments/**"], max_files_changed=1))
    assert assess_task(task("src/a/1.cs src/Payments/2.cs"), cfg).decision == "manual_only"


def test_plan_files_are_checked_too() -> None:
    data = make_plan_dict()
    data["files"] = [{"path": "src/Payments/Refund.cs", "change": "modify", "risk": "high"}]
    plan = Plan.model_validate(data)
    assert assess_plan(plan, task("harmless text"), CFG).decision == "manual_only"
    assert assess_plan(Plan.model_validate(make_plan_dict()), task("x"), CFG).decision == "proceed"
