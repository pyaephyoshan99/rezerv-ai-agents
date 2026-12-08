"""The real bundled Claude CLI, in a real worker process, through the real gateway, to a FAKE Claude API.

No network and no cost. This proves the wiring the unit tests can't: the worker's environment points the CLI
at the gateway with a gateway token; the gateway swaps in the real key; streaming works; every call is
recorded; and a refusal reaches the pipeline as an error instead of being retried.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncEngine

from rezerv_agents.config import AgentRole, GatewaySettings, Settings
from rezerv_agents.db.store import RunStore
from rezerv_agents.gateway.app import create_gateway_app
from rezerv_agents.gateway.server import GatewayServer
from rezerv_agents.gateway.store import GatewayStore
from rezerv_agents.policy import WritePolicy
from rezerv_agents.runtime.base import AgentRuntimeError, RunBudget
from rezerv_agents.runtime.subprocess import GatewayCredentials, SubprocessRuntime
from tests.unit.test_pipeline import TASK

pytestmark = pytest.mark.integration

REAL_KEY = "sk-ant-test-upstream-key-not-real"


class Answer(BaseModel):
    answer: str


def _sse(events: list[dict[str, Any]]) -> bytes:
    return b"".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode() for e in events)


def _message(
    model: str, blocks: list[dict[str, Any]], stop: str, usage_in: int, usage_out: int
) -> dict[str, Any]:
    return {
        "id": "msg_fake",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": blocks,
        "stop_reason": stop,
        "stop_sequence": None,
        "usage": {
            "input_tokens": usage_in,
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 0,
            "output_tokens": usage_out,
        },
    }


def _stream(message: dict[str, Any]) -> bytes:
    start = dict(message, content=[], stop_reason=None, usage=dict(message["usage"], output_tokens=1))
    events: list[dict[str, Any]] = [{"type": "message_start", "message": start}]
    for i, block in enumerate(message["content"]):
        if block["type"] == "tool_use":
            events.append({"type": "content_block_start", "index": i, "content_block": dict(block, input={})})
            events.append(
                {
                    "type": "content_block_delta",
                    "index": i,
                    "delta": {"type": "input_json_delta", "partial_json": json.dumps(block["input"])},
                }
            )
        else:
            events.append(
                {"type": "content_block_start", "index": i, "content_block": {"type": "text", "text": ""}}
            )
            events.append(
                {
                    "type": "content_block_delta",
                    "index": i,
                    "delta": {"type": "text_delta", "text": block["text"]},
                }
            )
        events.append({"type": "content_block_stop", "index": i})
    events.append(
        {
            "type": "message_delta",
            "delta": {"stop_reason": message["stop_reason"], "stop_sequence": None},
            "usage": {"output_tokens": message["usage"]["output_tokens"]},
        }
    )
    events.append({"type": "message_stop"})
    return _sse(events)


@dataclass
class FakeClaude:
    """Answers like the Messages API: the agent model returns its structured output, then finishes."""

    seen: list[tuple[str, str, dict[str, str]]] = field(default_factory=list)
    max_tokens: list[int] = field(default_factory=list)  # of each Messages call

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        model = body.get("model", "")
        self.seen.append((request.url.path, model, dict(request.headers)))
        if "max_tokens" in body:
            self.max_tokens.append(int(body["max_tokens"]))
        if request.url.path.endswith("/count_tokens"):
            return httpx.Response(200, json={"input_tokens": 10})
        tools = [t.get("name") for t in body.get("tools", [])]
        messages = body.get("messages", [])
        answered = any(
            isinstance(m.get("content"), list) and any(b.get("type") == "tool_result" for b in m["content"])
            for m in messages
        )
        if "StructuredOutput" in tools and not answered:
            blocks = [
                {"type": "tool_use", "id": "toolu_1", "name": "StructuredOutput", "input": {"answer": "42"}}
            ]
            message = _message(model, blocks, "tool_use", 1000, 50)
        else:
            message = _message(model, [{"type": "text", "text": "Done."}], "end_turn", 500, 5)
        if body.get("stream"):
            return httpx.Response(
                200, content=_stream(message), headers={"content-type": "text/event-stream"}
            )
        return httpx.Response(200, json=message)


@dataclass
class Rig:
    runs: RunStore
    store: GatewayStore
    run_id: str
    token: str
    fake: FakeClaude
    app: Any
    runtime: SubprocessRuntime
    workspace: Path
    upstream: httpx.AsyncClient

    async def ask(self) -> Any:
        policy = WritePolicy(
            role=AgentRole.PLANNER,
            workspace=self.workspace,
            blocked=(),
            write_deny=(),
            write_allow=(),
            can_write=False,
        )
        async with GatewayServer(self.app, host="127.0.0.1", port=0) as base_url:
            token = self.token
            bound = self.runtime.bind(
                GatewayCredentials(base_url=base_url, token=token), lambda: self.store.totals(token)
            )
            return await bound.run(
                role=AgentRole.PLANNER,
                model="claude-sonnet-5-5",
                system_prompt="You answer questions.",
                task_input="What is six times seven?",
                workspace=self.workspace,
                allowed_tools=["read_file"],
                write_policy=policy,
                output_schema=Answer,
                budget=RunBudget(max_turns=5, max_cost_usd=1.0),
            )


@pytest.fixture
async def rig(db: AsyncEngine, tmp_path: Path) -> Any:
    import os

    runs = RunStore(db)
    store = GatewayStore(db)
    run = await runs.create_run(task=TASK, repo="/r", created_by="t")
    token = await store.issue(run_id=run.id, job_id=None, stage="planning", run_limit_usd=1.0)
    fake = FakeClaude()
    upstream = httpx.AsyncClient(transport=httpx.MockTransport(fake.handler))
    app = create_gateway_app(
        store=store,
        runs=runs,
        settings=GatewaySettings(upstream_url="https://api.example.invalid"),
        api_key=REAL_KEY,
        client=upstream,
    )
    workspace = tmp_path / run.id
    workspace.mkdir()
    runtime = SubprocessRuntime(
        settings=Settings(transcripts_dir=tmp_path / "t", log_level="WARNING"),
        host_env={**os.environ, "ANTHROPIC_API_KEY": "sk-ant-must-not-reach-worker"},
    )
    yield Rig(runs, store, run.id, token, fake, app, runtime, workspace, upstream)
    await upstream.aclose()


async def test_real_cli_goes_through_the_gateway(rig: Rig) -> None:
    result = await rig.ask()

    assert result.output == Answer(answer="42")
    paths = sorted({path for path, _, _ in rig.fake.seen})
    assert paths, "the CLI made no calls"
    assert all(p.startswith("/v1/messages") for p in paths), paths
    for _, model, headers in rig.fake.seen:
        assert headers["x-api-key"] == REAL_KEY  # the gateway put the real key in
        assert rig.token not in json.dumps(headers)
        assert model in ("claude-sonnet-5-5", "claude-haiku-5-5"), model
    # the worker caps the CLI's output tokens, so a call's worst case stays small enough to reserve
    assert rig.fake.max_tokens, "no Messages call had max_tokens"
    assert max(rig.fake.max_tokens) <= GatewaySettings().worker_max_output_tokens == 32_000
    calls = await rig.store.calls(rig.run_id)
    assert calls, "no llm_calls recorded"
    assert all(c.status_code == 200 for c in calls)
    assert result.cost_usd == pytest.approx(sum(c.cost_usd for c in calls))
    assert result.cost_usd > 0
    assert result.usage.input_tokens == sum(c.input_tokens for c in calls)


async def test_real_cli_stops_on_a_kill_switch_refusal(rig: Rig) -> None:
    await rig.runs.set_kill_switch(True, actor="ops")
    with pytest.raises(AgentRuntimeError):
        await rig.ask()
    assert rig.fake.seen == []  # nothing reached the Claude API
    assert await rig.store.refusal(rig.token) == "kill switch is on: all model calls are stopped"


async def test_real_cli_with_a_revoked_token_gets_nothing(rig: Rig) -> None:
    await rig.store.revoke(rig.token)
    with pytest.raises(AgentRuntimeError):
        await rig.ask()
    assert rig.fake.seen == []


async def test_worker_environment_holds_no_service_credentials(tmp_path: Path) -> None:
    import asyncio
    import sys

    from rezerv_agents.runtime.subprocess import worker_command, worker_env

    host = {
        "PATH": "/usr/bin:/bin",
        "HOME": "/Users/someone",
        "ANTHROPIC_API_KEY": "sk-ant-real-key",
        "REZERV_DATABASE_URL": "postgresql+asyncpg://user:pw@db/x",
        "GITHUB_TOKEN": "ghp_x",
        "AWS_SECRET_ACCESS_KEY": "x",
    }
    env = worker_env(
        GatewayCredentials(base_url="http://127.0.0.1:1", token="rzg_job-token"),  # noqa: S106 - fake
        Settings(),
        host,
        tmp_path,
    )
    process = await asyncio.create_subprocess_exec(
        *worker_command(sys.executable), "--env-names", env=env, stdout=asyncio.subprocess.PIPE
    )
    out, _ = await process.communicate()
    names = set(json.loads(out))
    assert "ANTHROPIC_API_KEY" in names
    assert env["ANTHROPIC_API_KEY"] == "rzg_job-token"
    assert env["HOME"] == str(tmp_path)
    assert env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:1"
    assert not names & {"REZERV_DATABASE_URL", "GITHUB_TOKEN", "AWS_SECRET_ACCESS_KEY"}
    assert "sk-ant-real-key" not in json.dumps(env)
    assert env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] == "32000"


def test_worker_output_cap_follows_the_setting(tmp_path: Path) -> None:
    from rezerv_agents.runtime.subprocess import worker_env

    settings = Settings(gateway=GatewaySettings(worker_max_output_tokens=16_000))
    env = worker_env(
        GatewayCredentials(base_url="http://127.0.0.1:1", token="rzg_job-token"),  # noqa: S106 - fake
        settings,
        {},
        tmp_path,
    )
    assert env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] == "16000"


@pytest.mark.parametrize("value", [0, 1023, 128_001])
def test_worker_output_cap_is_bounded(value: int) -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        GatewaySettings(worker_max_output_tokens=value)


async def test_unbound_runtime_refuses_to_run(tmp_path: Path) -> None:
    with pytest.raises(AgentRuntimeError, match="only through the LLM gateway"):
        await SubprocessRuntime(settings=Settings()).run()
