"""Scripted runtime for tests (BUILD_SPEC.md section 6.1). Never calls a model.

Each ``ScriptedAttempt`` is consumed by one model attempt (the validation retry consumes the next one). Its
``tool_calls`` run through the **same** ``execute_tool`` as the real runtime, so path policy, the command
allowlist and role tool lists are enforced exactly as in production; a refused write never touches disk.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from rezerv_agents.commands import CommandRunner
from rezerv_agents.config import AgentRole, CommandSettings
from rezerv_agents.policy import WritePolicy
from rezerv_agents.runtime.base import (
    AgentResult,
    AgentRuntimeError,
    BudgetExceededError,
    OutputValidator,
    RawAttempt,
    RunBudget,
    Usage,
    validated_run,
)
from rezerv_agents.runtime.tools import ToolContext, ToolOutput, execute_tool


class ScriptedToolCall(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tool: str
    args: dict[str, Any] = Field(default_factory=dict)


class ScriptedAttempt(BaseModel):
    """One model attempt: optional tool calls, then the raw final output."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    role: AgentRole | None = None  # if set, the attempt must be for this role
    tool_calls: list[ScriptedToolCall] = Field(default_factory=list)
    output: Any = None  # dict (structured output) or str (raw text, may be invalid JSON)
    cost_usd: float = 0.0
    usage: Usage = Field(default_factory=Usage)
    turns: int = 1


@dataclass
class FakeCall:
    """What the fake runtime saw for one attempt (for assertions)."""

    role: AgentRole
    model: str
    system_prompt: str
    task_input: str
    allowed_tools: list[str]
    tool_results: list[tuple[ScriptedToolCall, ToolOutput]] = field(default_factory=list)
    context: ToolContext | None = None


class ScriptExhaustedError(AgentRuntimeError):
    pass


class FakeRuntime:
    def __init__(
        self,
        script: Sequence[ScriptedAttempt],
        *,
        command_settings: CommandSettings | None = None,
        host_env: dict[str, str] | None = None,
    ) -> None:
        self._script = list(script)
        self._command_settings = command_settings or CommandSettings()
        self._host_env = host_env
        self.calls: list[FakeCall] = []

    @property
    def remaining(self) -> int:
        return len(self._script)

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
    ) -> AgentResult[T]:
        runner = (
            CommandRunner(
                workspace=workspace,
                allowed=command_allowlist,
                settings=self._command_settings,
                host_env=self._host_env,
            )
            if command_allowlist
            else None
        )

        spent = {"cost": 0.0, "turns": 0}

        async def attempt(prompt: str, number: int) -> RawAttempt:
            if not self._script:
                raise ScriptExhaustedError(f"no scripted attempt left for {role.value} (attempt {number})")
            step = self._script.pop(0)
            if step.role is not None and step.role != role:
                raise AgentRuntimeError(f"script expected role {step.role.value}, got {role.value}")
            ctx = ToolContext(policy=write_policy, runner=runner, allowed_tools=frozenset(allowed_tools))
            call = FakeCall(role, model, system_prompt, prompt, list(allowed_tools), context=ctx)
            self.calls.append(call)
            for tool_call in step.tool_calls:
                result = await execute_tool(ctx, tool_call.tool, tool_call.args)
                call.tool_results.append((tool_call, result))
            spent["cost"] += step.cost_usd
            spent["turns"] += step.turns
            if spent["cost"] > budget.max_cost_usd:
                raise BudgetExceededError(f"cost ${spent['cost']:.2f} exceeds ${budget.max_cost_usd:.2f}")
            if spent["turns"] > budget.max_turns:
                raise BudgetExceededError(f"{spent['turns']} turns exceeds {budget.max_turns}")
            return RawAttempt(output=step.output, usage=step.usage, cost_usd=step.cost_usd, turns=step.turns)

        return await validated_run(
            attempt, task_input=task_input, output_schema=output_schema, validator=validator
        )
