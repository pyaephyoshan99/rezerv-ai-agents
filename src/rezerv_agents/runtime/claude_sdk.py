"""One agent attempt with the Claude Agent SDK (``claude-agent-sdk``). All SDK-specific code lives here.

Verified against claude-agent-sdk 0.2.190 (bundled Claude Code CLI 2.1.337). Enforcement, in layers:

1. ``tools=[]``: every built-in tool (Read, Grep, Bash, Write, …) is disabled.
2. The agent gets only our tools (``runtime/tools.py``) through an in-process MCP server, limited to the
   role's ``allowed_tools``. Each tool enforces ``WritePolicy`` / the command allowlist itself.
3. ``allowed_tools`` + ``permission_mode="dontAsk"``: anything not pre-approved is denied, never prompted.
4. A ``PreToolUse`` hook denies any tool outside the role's set (``on_failure="block"``).
5. ``setting_sources=[]``: no user/project/local settings are loaded, so a target repo's
   ``.claude/settings.json`` cannot add hooks, permissions or instructions.

Structured output uses the SDK's ``output_format`` (JSON schema); the CLI returns it through its built-in
``StructuredOutput`` tool, which is the only non-MCP tool the hook lets through.

From M4 this runs only inside an agent worker process (``worker.py``), whose environment holds the LLM
gateway's address (``ANTHROPIC_BASE_URL``) and a per-job gateway token in place of an API key. The SDK starts
the CLI with the whole parent environment plus ``env``, which is why the worker, not the control service,
must be the parent. There is deliberately no in-process ``AgentRuntime`` here: the retry loop runs in the
service (``runtime/subprocess.py``) and each attempt runs in a worker.
"""

from __future__ import annotations

import dataclasses
import gzip
import json
import time
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from claude_agent_sdk import (
    ClaudeAgentOptions,
    ClaudeSDKError,
    HookMatcher,
    ResultMessage,
    SdkMcpTool,
    create_sdk_mcp_server,
    query,
)
from claude_agent_sdk.types import HookContext, HookInput, HookJSONOutput
from pydantic import BaseModel

from rezerv_agents.commands import CommandRunner
from rezerv_agents.config import AgentRole, CommandSettings
from rezerv_agents.logs import get_logger, redact
from rezerv_agents.policy import WritePolicy
from rezerv_agents.runtime.base import (
    AgentRuntimeError,
    BudgetExceededError,
    RawAttempt,
    RunBudget,
    Usage,
    inline_json_schema,
)
from rezerv_agents.runtime.protocol import AttemptRequest, PolicySpec
from rezerv_agents.runtime.tools import TOOL_SPECS, ToolContext, execute_tool

MCP_SERVER_NAME = "rezerv"
STRUCTURED_OUTPUT_TOOL = "StructuredOutput"
_BUDGET_SUBTYPES = frozenset({"error_max_turns", "error_max_budget_usd"})

_log = get_logger(__name__)


def mcp_tool_name(name: str) -> str:
    return f"mcp__{MCP_SERVER_NAME}__{name}"


def _sdk_tool(ctx: ToolContext, name: str) -> SdkMcpTool[Any]:
    spec = TOOL_SPECS[name]

    async def handler(args: dict[str, Any]) -> dict[str, Any]:
        out = await execute_tool(ctx, name, args)
        result: dict[str, Any] = {"content": [{"type": "text", "text": out.text}]}
        if out.is_error:
            result["is_error"] = True
        return result

    return SdkMcpTool(
        name=name, description=spec.description, input_schema=spec.input_schema(), handler=handler
    )


def make_tool_gate(allowed_tools: Sequence[str]) -> Any:
    """PreToolUse hook: deny any tool that is not one of the role's MCP tools or StructuredOutput."""
    permitted = frozenset([mcp_tool_name(t) for t in allowed_tools] + [STRUCTURED_OUTPUT_TOOL])

    async def gate(hook_input: HookInput, tool_use_id: str | None, context: HookContext) -> HookJSONOutput:
        tool_name = str(hook_input.get("tool_name", ""))
        if tool_name in permitted:
            return {}
        _log.warning("tool call denied by gate", extra={"tool": tool_name})
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": f"{tool_name} is not available to this agent",
            }
        }

    return gate


def build_options(
    *,
    ctx: ToolContext,
    allowed_tools: Sequence[str],
    model: str,
    system_prompt: str,
    workspace: Path,
    output_schema: dict[str, Any],
    budget: RunBudget,
    env: Mapping[str, str],
) -> ClaudeAgentOptions:
    """``output_schema`` is a JSON schema with references inlined (``inline_json_schema``)."""
    tools = [_sdk_tool(ctx, name) for name in allowed_tools if name in TOOL_SPECS]
    server = create_sdk_mcp_server(name=MCP_SERVER_NAME, tools=tools)
    return ClaudeAgentOptions(
        tools=[],
        allowed_tools=[mcp_tool_name(t.name) for t in tools] + [STRUCTURED_OUTPUT_TOOL],
        mcp_servers={MCP_SERVER_NAME: server},
        strict_mcp_config=True,
        permission_mode="dontAsk",
        setting_sources=[],
        system_prompt=system_prompt,
        model=model,
        cwd=str(workspace),
        max_turns=budget.max_turns,
        max_budget_usd=budget.max_cost_usd,
        output_format={"type": "json_schema", "schema": output_schema},
        hooks={
            "PreToolUse": [
                HookMatcher(matcher=None, hooks=[make_tool_gate(allowed_tools)], on_failure="block")
            ]
        },
        env=dict(env),
    )


def usage_from_sdk(usage: Mapping[str, Any] | None) -> Usage:
    usage = usage or {}
    return Usage(
        input_tokens=int(usage.get("input_tokens") or 0),
        output_tokens=int(usage.get("output_tokens") or 0),
        cache_read_tokens=int(usage.get("cache_read_input_tokens") or 0),
        cache_write_tokens=int(usage.get("cache_creation_input_tokens") or 0),
    )


def attempt_from_result(result: ResultMessage | None, transcript: Path | None) -> RawAttempt:
    if result is None:
        raise AgentRuntimeError("the agent finished without a result message")
    if result.subtype in _BUDGET_SUBTYPES:
        raise BudgetExceededError(f"agent stopped: {result.subtype} after {result.num_turns} turns")
    if result.is_error or result.subtype != "success":
        detail = "; ".join(result.errors or []) or (result.result or "")
        status = f" (HTTP {result.api_error_status})" if result.api_error_status else ""
        raise AgentRuntimeError(f"agent failed: {result.subtype}{status} {detail[:500]}".strip())
    output = result.structured_output if result.structured_output is not None else result.result
    return RawAttempt(
        output=output,
        usage=usage_from_sdk(result.usage),
        cost_usd=float(result.total_cost_usd or 0.0),
        turns=result.num_turns,
        transcript_path=transcript,
    )


def _jsonable(message: Any) -> Any:
    if dataclasses.is_dataclass(message) and not isinstance(message, type):
        data = {f.name: getattr(message, f.name) for f in dataclasses.fields(message)}
        return {"type": type(message).__name__, **{k: _jsonable(v) for k, v in data.items()}}
    if isinstance(message, dict):
        return {str(k): _jsonable(v) for k, v in message.items()}
    if isinstance(message, list | tuple):
        return [_jsonable(v) for v in message]
    if message is None or isinstance(message, str | int | float | bool):
        return message
    return repr(message)


def write_transcript(path: Path, messages: Sequence[Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as fh:
        for message in messages:
            fh.write(redact(json.dumps(_jsonable(message), ensure_ascii=False)) + "\n")
    return path


async def run_attempt(
    request: AttemptRequest, *, env: Mapping[str, str], host_env: Mapping[str, str] | None = None
) -> RawAttempt:
    """One model attempt: run the agent with the SDK and return its raw (unvalidated) output."""
    allowlist = [list(prefix) for prefix in request.command_allowlist]
    runner = (
        CommandRunner(
            workspace=request.workspace,
            allowed=allowlist,
            settings=request.command_settings,
            host_env=host_env,
        )
        if allowlist
        else None
    )
    log = _log.bind(run_id=request.workspace.name, agent=request.role.value)
    ctx = ToolContext(
        policy=request.policy.policy(), runner=runner, allowed_tools=frozenset(request.allowed_tools)
    )
    options = build_options(
        ctx=ctx,
        allowed_tools=request.allowed_tools,
        model=request.model,
        system_prompt=request.system_prompt,
        workspace=request.workspace,
        output_schema=request.output_schema,
        budget=RunBudget(max_turns=request.max_turns, max_cost_usd=request.max_cost_usd),
        env=env,
    )
    started = time.monotonic()
    messages: list[Any] = []
    result: ResultMessage | None = None
    log.info("agent attempt started", extra={"attempt": request.attempt, "model": request.model})
    try:
        async for message in query(prompt=request.prompt, options=options):
            messages.append(message)
            if isinstance(message, ResultMessage):
                result = message
    except ClaudeSDKError as exc:
        raise AgentRuntimeError(f"Claude Agent SDK error: {exc}") from exc
    finally:
        name = f"{request.workspace.name}-{request.role.value}-{request.attempt}-{uuid.uuid4().hex[:8]}"
        transcript = write_transcript(request.transcripts_dir / f"{name}.jsonl.gz", messages)
    raw = attempt_from_result(result, transcript)
    log.info(
        "agent attempt finished",
        extra={
            "attempt": request.attempt,
            "turns": raw.turns,
            "cost_usd": raw.cost_usd,
            "duration_s": round(time.monotonic() - started, 1),
            "tool_calls": len(ctx.calls),
            "refusals": len(ctx.refusals),
        },
    )
    return raw


def attempt_request(
    *,
    role: AgentRole,
    model: str,
    system_prompt: str,
    prompt: str,
    attempt: int,
    workspace: Path,
    allowed_tools: list[str],
    write_policy: WritePolicy,
    output_schema: type[BaseModel],
    budget: RunBudget,
    command_allowlist: Sequence[Sequence[str]],
    command_settings: CommandSettings,
    transcripts_dir: Path,
) -> AttemptRequest:
    return AttemptRequest(
        role=role,
        model=model,
        system_prompt=system_prompt,
        prompt=prompt,
        attempt=attempt,
        workspace=workspace,
        allowed_tools=list(allowed_tools),
        policy=PolicySpec.of(write_policy),
        output_schema=inline_json_schema(output_schema),
        max_turns=budget.max_turns,
        max_cost_usd=budget.max_cost_usd,
        command_allowlist=[list(prefix) for prefix in command_allowlist],
        command_settings=command_settings,
        transcripts_dir=transcripts_dir.resolve(),
    )
