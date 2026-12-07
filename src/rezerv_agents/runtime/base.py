"""The ``AgentRuntime`` interface (BUILD_SPEC.md section 6.1) and shared output validation.

Every agent call goes through ``AgentRuntime.run``. Implementations: ``BoundSubprocessRuntime`` (real model,
in a worker process through the LLM gateway) and ``FakeRuntime`` (scripted, for tests). Both use
``validated_run`` so the retry rule is identical: output must validate against ``output_schema`` (and the
optional ``validator``); on invalid output the agent is asked once more with the validation error; a second
failure fails the stage.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from rezerv_agents.config import AgentRole
from rezerv_agents.domain.repo_config import RepoConfig
from rezerv_agents.policy import WritePolicy

MAX_OUTPUT_ATTEMPTS = 2  # first try + one retry with the validation error


class RunBudget(BaseModel):
    """Limits for one agent call."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    max_turns: int = Field(gt=0)
    max_cost_usd: float = Field(gt=0)


def agent_budget(repo_config: RepoConfig, remaining_usd: float | None = None) -> RunBudget:
    """Budget for one agent call: the repo's turn limit and whatever is left of the run's cost budget."""
    cap = repo_config.budget.max_cost_usd_per_run
    return RunBudget(
        max_turns=repo_config.budget.max_turns_per_agent,
        max_cost_usd=cap if remaining_usd is None else min(cap, remaining_usd),
    )


class Usage(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0

    def __add__(self, other: Usage) -> Usage:
        return Usage(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            cache_read_tokens=self.cache_read_tokens + other.cache_read_tokens,
            cache_write_tokens=self.cache_write_tokens + other.cache_write_tokens,
        )


class AgentResult[T: BaseModel](BaseModel):
    """Validated output plus accounting for one agent call (all attempts summed)."""

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    output: T
    usage: Usage
    cost_usd: float
    turns: int
    attempts: int
    transcript_paths: list[Path] = Field(default_factory=list)


class AgentRuntimeError(Exception):
    """The runtime could not complete the agent call."""


class AgentOutputError(AgentRuntimeError):
    """The agent's output failed validation on every attempt."""


class BudgetExceededError(AgentRuntimeError):
    """The call hit its turn or cost limit."""


OutputValidator = Callable[[BaseModel], None]
"""Extra semantic checks on a schema-valid output. Raise ``ValueError`` to reject it."""


class AgentRuntime(Protocol):
    async def run[T: BaseModel](
        self,
        *,
        role: AgentRole,
        model: str,
        system_prompt: str,
        task_input: str,
        workspace: Path,
        allowed_tools: list[str],
        write_policy: WritePolicy,
        output_schema: type[T],
        budget: RunBudget,
        command_allowlist: Sequence[Sequence[str]] = (),
        validator: OutputValidator | None = None,
    ) -> AgentResult[T]: ...


# --------------------------------------------------------------------------------------------------
# Shared retry/validation logic
# --------------------------------------------------------------------------------------------------


@dataclass
class RawAttempt:
    """What one model attempt produced, before validation."""

    output: Any  # dict from structured output, or a string we try to parse as JSON
    usage: Usage = field(default_factory=Usage)
    cost_usd: float = 0.0
    turns: int = 0
    transcript_path: Path | None = None


AttemptFn = Callable[[str, int], Awaitable[RawAttempt]]
"""(task_input, attempt_number starting at 1) -> RawAttempt"""


def _coerce(raw: Any) -> Any:
    if isinstance(raw, str):
        text = raw.strip()
        if text.startswith("```"):
            text = text.strip("`")
            text = text.split("\n", 1)[1] if "\n" in text else text
        return json.loads(text)
    return raw


def validate_output[T: BaseModel](raw: Any, schema: type[T], validator: OutputValidator | None = None) -> T:
    """Parse and validate. Raises ``ValueError`` (including ``ValidationError``) with a readable message."""
    if raw is None:
        raise ValueError("no structured output was returned")
    try:
        data = _coerce(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"output is not valid JSON: {exc}") from exc
    output = schema.model_validate(data)
    if validator is not None:
        validator(output)
    return output


def retry_feedback(error: Exception) -> str:
    return (
        "\n\n<validation_feedback>\n"
        "Your previous output was rejected. Fix these problems and return the complete corrected output:\n"
        f"{error}\n"
        "</validation_feedback>"
    )


async def validated_run[T: BaseModel](
    attempt: AttemptFn,
    *,
    task_input: str,
    output_schema: type[T],
    validator: OutputValidator | None,
) -> AgentResult[T]:
    usage = Usage()
    cost = 0.0
    turns = 0
    transcripts: list[Path] = []
    prompt = task_input
    last_error: Exception | None = None
    for number in range(1, MAX_OUTPUT_ATTEMPTS + 1):
        raw = await attempt(prompt, number)
        usage = usage + raw.usage
        cost += raw.cost_usd
        turns += raw.turns
        if raw.transcript_path is not None:
            transcripts.append(raw.transcript_path)
        try:
            output = validate_output(raw.output, output_schema, validator)
        except (ValueError, ValidationError) as exc:
            last_error = exc
            prompt = task_input + retry_feedback(exc)
            continue
        return AgentResult(
            output=output,
            usage=usage,
            cost_usd=round(cost, 6),
            turns=turns,
            attempts=number,
            transcript_paths=transcripts,
        )
    raise AgentOutputError(f"output invalid after {MAX_OUTPUT_ATTEMPTS} attempts: {last_error}")


def inline_json_schema(model: type[BaseModel]) -> dict[str, Any]:
    """JSON schema with ``$defs`` references inlined, for consumers that don't resolve ``$ref``."""
    schema = model.model_json_schema()
    defs: dict[str, Any] = schema.pop("$defs", {})

    def resolve(node: Any) -> Any:
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/$defs/"):
                return resolve(defs[ref.removeprefix("#/$defs/")])
            return {k: resolve(v) for k, v in node.items()}
        if isinstance(node, list):
            return [resolve(v) for v in node]
        return node

    resolved: dict[str, Any] = resolve(schema)
    return resolved
