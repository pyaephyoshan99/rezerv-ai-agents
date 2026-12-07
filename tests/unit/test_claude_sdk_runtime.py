"""The SDK attempt code without calling the API: options, hook, result mapping, transcripts."""

from __future__ import annotations

import gzip
import json
from pathlib import Path
from typing import Any

import pytest
from claude_agent_sdk import ResultMessage

from rezerv_agents.config import AgentRole
from rezerv_agents.domain.plan import Plan
from rezerv_agents.domain.repo_config import RepoConfig
from rezerv_agents.policy import build_write_policy
from rezerv_agents.runtime.base import AgentRuntimeError, BudgetExceededError, RunBudget, inline_json_schema
from rezerv_agents.runtime.claude_sdk import (
    STRUCTURED_OUTPUT_TOOL,
    attempt_from_result,
    build_options,
    make_tool_gate,
    mcp_tool_name,
    write_transcript,
)
from rezerv_agents.runtime.tools import ToolContext, default_tools_for


@pytest.fixture
def ws(tmp_path: Path) -> Path:
    (tmp_path / "ws").mkdir()
    return tmp_path / "ws"


def planner_options(ws: Path) -> Any:
    tools = default_tools_for(AgentRole.PLANNER)
    ctx = ToolContext(
        policy=build_write_policy(AgentRole.PLANNER, ws, RepoConfig()),
        runner=None,
        allowed_tools=frozenset(tools),
    )
    return build_options(
        ctx=ctx,
        allowed_tools=tools,
        model="claude-opus-5-5",
        system_prompt="SYSTEM",
        workspace=ws,
        output_schema=inline_json_schema(Plan),
        budget=RunBudget(max_turns=40, max_cost_usd=8),
        env={"ANTHROPIC_API_KEY": "test-key"},
    )


def test_options_disable_builtin_tools_and_settings(ws: Path) -> None:
    opts = planner_options(ws)
    assert opts.tools == []
    assert opts.setting_sources == []
    assert opts.permission_mode == "dontAsk"
    assert opts.strict_mcp_config is True


def test_options_offer_only_role_tools(ws: Path) -> None:
    opts = planner_options(ws)
    assert sorted(opts.allowed_tools) == sorted(
        [
            mcp_tool_name("read_file"),
            mcp_tool_name("list_files"),
            mcp_tool_name("search_code"),
            STRUCTURED_OUTPUT_TOOL,
        ]
    )
    assert not any("write" in t or "edit" in t or "run_command" in t for t in opts.allowed_tools)
    assert list(opts.mcp_servers) == ["rezerv"]


def test_options_carry_model_budget_cwd_and_schema(ws: Path) -> None:
    opts = planner_options(ws)
    assert opts.model == "claude-opus-5-5"
    assert opts.system_prompt == "SYSTEM"
    assert opts.cwd == str(ws)
    assert opts.max_turns == 40
    assert opts.max_budget_usd == 8
    assert opts.output_format["type"] == "json_schema"
    assert "acceptance_criteria" in opts.output_format["schema"]["properties"]
    assert opts.env == {"ANTHROPIC_API_KEY": "test-key"}


def test_options_register_blocking_pretooluse_gate(ws: Path) -> None:
    opts = planner_options(ws)
    matchers = opts.hooks["PreToolUse"]
    assert len(matchers) == 1
    assert matchers[0].matcher is None  # every tool
    assert matchers[0].on_failure == "block"


@pytest.mark.parametrize(
    "tool", ["Bash", "Read", "Write", "Edit", "Grep", "WebFetch", "mcp__rezerv__write_file", "mcp__other__x"]
)
async def test_gate_denies_tools_outside_role(tool: str) -> None:
    gate = make_tool_gate(default_tools_for(AgentRole.PLANNER))
    out = await gate({"tool_name": tool, "tool_input": {}}, "t1", {"signal": None})  # type: ignore[arg-type]
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"  # type: ignore[typeddict-item]


@pytest.mark.parametrize("tool", ["mcp__rezerv__read_file", "mcp__rezerv__search_code", "StructuredOutput"])
async def test_gate_allows_role_tools(tool: str) -> None:
    gate = make_tool_gate(default_tools_for(AgentRole.PLANNER))
    assert await gate({"tool_name": tool, "tool_input": {}}, "t1", {"signal": None}) == {}  # type: ignore[arg-type]


def _result(**kw: Any) -> ResultMessage:
    base: dict[str, Any] = {
        "subtype": "success",
        "duration_ms": 1000,
        "duration_api_ms": 900,
        "is_error": False,
        "num_turns": 5,
        "session_id": "s",
        "total_cost_usd": 0.42,
        "usage": {
            "input_tokens": 1200,
            "output_tokens": 300,
            "cache_read_input_tokens": 9000,
            "cache_creation_input_tokens": 500,
        },
        "structured_output": {"value": 1},
    }
    base.update(kw)
    return ResultMessage(**base)


def test_result_maps_to_attempt(tmp_path: Path) -> None:
    raw = attempt_from_result(_result(), tmp_path / "t.jsonl.gz")
    assert raw.output == {"value": 1}
    assert raw.cost_usd == 0.42
    assert raw.turns == 5
    assert raw.usage.input_tokens == 1200
    assert raw.usage.cache_read_tokens == 9000
    assert raw.usage.cache_write_tokens == 500


def test_result_falls_back_to_text_result() -> None:
    raw = attempt_from_result(_result(structured_output=None, result='{"value": 2}'), None)
    assert raw.output == '{"value": 2}'


@pytest.mark.parametrize("subtype", ["error_max_turns", "error_max_budget_usd"])
def test_budget_results_raise_budget_exceeded(subtype: str) -> None:
    with pytest.raises(BudgetExceededError):
        attempt_from_result(_result(subtype=subtype, is_error=True), None)


def test_error_result_raises() -> None:
    with pytest.raises(AgentRuntimeError, match="HTTP 529"):
        attempt_from_result(_result(subtype="success", is_error=True, api_error_status=529), None)
    with pytest.raises(AgentRuntimeError):
        attempt_from_result(None, None)


def test_transcript_is_gzipped_jsonl_and_redacted(tmp_path: Path) -> None:
    key = "sk-ant-api03-" + "x" * 40
    path = write_transcript(
        tmp_path / "t" / "R-0001-planner-1.jsonl.gz", [_result(result=f"key {key}"), {"a": 1}]
    )
    with gzip.open(path, "rt") as fh:
        lines = [json.loads(line) for line in fh]
    assert lines[0]["type"] == "ResultMessage"
    assert key not in json.dumps(lines)
    assert lines[1] == {"a": 1}
