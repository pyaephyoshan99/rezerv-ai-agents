from __future__ import annotations

import pytest
from pydantic import BaseModel

from rezerv_agents.domain.plan import Plan
from rezerv_agents.runtime.base import (
    AgentOutputError,
    RawAttempt,
    Usage,
    inline_json_schema,
    validate_output,
    validated_run,
)
from tests.conftest import make_plan_dict


class Small(BaseModel):
    value: int


async def test_valid_first_attempt() -> None:
    calls: list[str] = []

    async def attempt(prompt: str, n: int) -> RawAttempt:
        calls.append(prompt)
        return RawAttempt(output={"value": 1}, usage=Usage(input_tokens=10), cost_usd=0.1, turns=2)

    result = await validated_run(attempt, task_input="do it", output_schema=Small, validator=None)
    assert result.output.value == 1
    assert result.attempts == 1
    assert result.turns == 2
    assert calls == ["do it"]


async def test_retry_once_with_validation_error_then_succeed() -> None:
    prompts: list[str] = []
    outputs = [{"value": "not-a-number"}, {"value": 2}]

    async def attempt(prompt: str, n: int) -> RawAttempt:
        prompts.append(prompt)
        return RawAttempt(output=outputs[n - 1], usage=Usage(input_tokens=10, output_tokens=5), cost_usd=0.25)

    result = await validated_run(attempt, task_input="task", output_schema=Small, validator=None)
    assert result.output.value == 2
    assert result.attempts == 2
    assert result.cost_usd == 0.5  # both attempts are paid for
    assert result.usage == Usage(input_tokens=20, output_tokens=10)
    assert prompts[0] == "task"
    assert prompts[1].startswith("task")
    assert "<validation_feedback>" in prompts[1]
    assert "value" in prompts[1]


async def test_fails_after_second_invalid_output() -> None:
    n_calls = 0

    async def attempt(prompt: str, n: int) -> RawAttempt:
        nonlocal n_calls
        n_calls += 1
        return RawAttempt(output="this is not json")

    with pytest.raises(AgentOutputError, match="after 2 attempts"):
        await validated_run(attempt, task_input="t", output_schema=Small, validator=None)
    assert n_calls == 2


async def test_validator_rejection_triggers_retry() -> None:
    def no_zero(out: BaseModel) -> None:
        if isinstance(out, Small) and out.value == 0:
            raise ValueError("value must not be zero")

    outputs = [{"value": 0}, {"value": 3}]

    async def attempt(prompt: str, n: int) -> RawAttempt:
        if n == 2:
            assert "value must not be zero" in prompt
        return RawAttempt(output=outputs[n - 1])

    result = await validated_run(attempt, task_input="t", output_schema=Small, validator=no_zero)
    assert result.output.value == 3


def test_validate_output_accepts_json_text_and_fenced_json() -> None:
    assert validate_output('{"value": 4}', Small).value == 4
    assert validate_output('```json\n{"value": 5}\n```', Small).value == 5


def test_validate_output_rejects_missing_output() -> None:
    with pytest.raises(ValueError, match="no structured output"):
        validate_output(None, Small)


def test_inline_json_schema_has_no_refs() -> None:
    schema = inline_json_schema(Plan)
    assert "$defs" not in schema
    assert "$ref" not in str(schema)
    assert schema["additionalProperties"] is False
    assert "acceptance_criteria" in schema["required"]
    Plan.model_validate(make_plan_dict())
