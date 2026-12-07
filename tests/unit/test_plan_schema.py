from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from rezerv_agents.domain.plan import Plan
from tests.conftest import make_plan_dict


def test_valid_plan_parses() -> None:
    plan = Plan.model_validate(make_plan_dict())
    assert plan.acceptance_criteria[0].id == "AC1"
    assert plan.root_cause is None


def test_bug_plan_with_root_cause_parses() -> None:
    plan = Plan.model_validate(make_plan_dict(bug=True))
    assert plan.root_cause is not None
    assert plan.root_cause.evidence


def _mutate(**changes: Any) -> dict[str, Any]:
    data: dict[str, Any] = make_plan_dict()
    data.update(changes)
    return data


@pytest.mark.parametrize(
    "data",
    [
        _mutate(acceptance_criteria=[]),
        _mutate(steps=[]),
        _mutate(summary=""),
        _mutate(summary="   "),
        _mutate(extra_field="x"),
        _mutate(acceptance_criteria=[{"id": "1", "description": "x"}]),
        _mutate(acceptance_criteria=[{"id": "AC1", "description": "a"}, {"id": "AC1", "description": "b"}]),
        _mutate(steps=[{"id": 1, "description": "a"}, {"id": 1, "description": "b"}]),
        _mutate(steps=[{"id": 0, "description": "a"}]),
        _mutate(files=[{"path": "a.cs", "change": "rename", "risk": "low"}]),
        _mutate(files=[{"path": "a.cs", "change": "modify", "risk": "extreme"}]),
        _mutate(root_cause={"statement": "x", "evidence": []}),
        _mutate(similar_patterns=[{"path": "a.cs", "action": "ignore", "reason": "x"}]),
    ],
)
def test_invalid_plans_are_rejected(data: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        Plan.model_validate(data)
