"""What crosses the boundary between the control service and an agent worker process (one model attempt).

The service keeps the retry/validation loop (``validated_run``) and the output validators; the worker runs one
attempt with the Claude Agent SDK and returns the raw output. Everything here is plain data, sent as JSON on
the worker's stdin/stdout.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from rezerv_agents.config import AgentRole, CommandSettings
from rezerv_agents.policy import WritePolicy
from rezerv_agents.runtime.base import RawAttempt, Usage


class PolicySpec(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    role: AgentRole
    workspace: Path
    blocked: tuple[str, ...]
    write_deny: tuple[str, ...]
    write_allow: tuple[str, ...] | None
    can_write: bool

    @classmethod
    def of(cls, policy: WritePolicy) -> PolicySpec:
        return cls(
            role=policy.role,
            workspace=policy.workspace,
            blocked=policy.blocked,
            write_deny=policy.write_deny,
            write_allow=policy.write_allow,
            can_write=policy.can_write,
        )

    def policy(self) -> WritePolicy:
        return WritePolicy(
            role=self.role,
            workspace=self.workspace,
            blocked=self.blocked,
            write_deny=self.write_deny,
            write_allow=self.write_allow,
            can_write=self.can_write,
        )


class AttemptRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    role: AgentRole
    model: str
    system_prompt: str
    prompt: str
    attempt: int
    workspace: Path
    allowed_tools: list[str]
    policy: PolicySpec
    output_schema: dict[str, Any]  # JSON schema with $refs inlined
    max_turns: int
    max_cost_usd: float
    command_allowlist: list[list[str]]
    command_settings: CommandSettings
    transcripts_dir: Path


class AttemptReply(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    error_kind: Literal["budget", "runtime"] | None = None
    error: str | None = None
    output: Any = None
    usage: Usage = Usage()
    cost_usd: float = 0.0
    turns: int = 0
    transcript_path: Path | None = None

    @classmethod
    def of(cls, raw: RawAttempt) -> AttemptReply:
        return cls(
            output=raw.output,
            usage=raw.usage,
            cost_usd=raw.cost_usd,
            turns=raw.turns,
            transcript_path=raw.transcript_path,
        )
