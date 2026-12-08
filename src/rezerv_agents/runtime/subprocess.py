"""``AgentRuntime`` that runs every model attempt in a separate worker process (``worker.py``).

The control service holds the Claude API key and the database; the worker gets neither. Its environment
is built from scratch by ``worker_env``: the gateway address and a per-job token, a throwaway ``HOME`` (so
the CLI cannot pick up anyone's personal login or settings), and the few variables build tools need.

The retry/validation loop and the output validators stay here in the service; the worker runs one attempt.
Cost and tokens are taken from the gateway's ``llm_calls`` (``Meter``), not from the worker's report, so they
include every call the CLI made.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
import tempfile
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, ValidationError

from rezerv_agents.config import AgentRole, Settings
from rezerv_agents.gateway.store import Totals
from rezerv_agents.logs import get_logger, redact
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
from rezerv_agents.runtime.protocol import AttemptReply

WORKER_MODULE = "rezerv_agents.worker"
# Passed through from the service's environment when set: what git, dotnet and the CLI need to run.
PASS_THROUGH = ("PATH", "LANG", "LC_ALL", "TMPDIR", "NUGET_PACKAGES")
STDERR_TAIL = 2_000

_log = get_logger(__name__)

Meter = Callable[[], Awaitable[Totals]]


@dataclass(frozen=True)
class GatewayCredentials:
    base_url: str
    token: str


def worker_env(
    credentials: GatewayCredentials, settings: Settings, host_env: Mapping[str, str], home: Path
) -> dict[str, str]:
    """The worker's whole environment. Nothing else from the service's environment is inherited."""
    env = {key: host_env[key] for key in PASS_THROUGH if key in host_env}
    if "NUGET_PACKAGES" not in env and "HOME" in host_env:
        # keep using the machine's NuGet package cache although HOME is a fresh directory
        env["NUGET_PACKAGES"] = str(Path(host_env["HOME"]) / ".nuget" / "packages")
    env.update(
        {
            "HOME": str(home),
            "ANTHROPIC_BASE_URL": credentials.base_url,
            "ANTHROPIC_API_KEY": credentials.token,  # a gateway token, not an API key
            # The CLI's own small-model calls must use a model the gateway has a price for.
            "ANTHROPIC_SMALL_FAST_MODEL": settings.models.intake,
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": settings.models.intake,
            # keeps each call's worst-case cost, which the gateway reserves before sending it, small
            "CLAUDE_CODE_MAX_OUTPUT_TOKENS": str(settings.gateway.worker_max_output_tokens),
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "DISABLE_AUTOUPDATER": "1",
            "DISABLE_TELEMETRY": "1",
            "DISABLE_ERROR_REPORTING": "1",
            "DOTNET_CLI_TELEMETRY_OPTOUT": "1",
            "DOTNET_NOLOGO": "1",
            "REZERV_WORKER_LOG_LEVEL": settings.log_level,
        }
    )
    return env


def worker_command(python: str) -> list[str]:
    # -I: ignore PYTHON* variables and the user site, and do not put the working directory on sys.path
    return [python, "-I", "-m", WORKER_MODULE]


class SubprocessRuntime:
    """Unbound: refuses to run. ``bind`` gives a runtime for one job, with its gateway token."""

    def __init__(
        self, *, settings: Settings, python: str = sys.executable, host_env: Mapping[str, str] | None = None
    ) -> None:
        self.settings = settings
        self.python = python
        self.host_env = dict(os.environ if host_env is None else host_env)

    def bind(self, credentials: GatewayCredentials, meter: Meter) -> BoundSubprocessRuntime:
        return BoundSubprocessRuntime(self, credentials, meter)

    async def run[T: BaseModel](self, **_: object) -> AgentResult[T]:
        raise AgentRuntimeError("agents run only through the LLM gateway: this runtime has no gateway token")


class BoundSubprocessRuntime:
    def __init__(self, parent: SubprocessRuntime, credentials: GatewayCredentials, meter: Meter) -> None:
        self._parent = parent
        self._credentials = credentials
        self._meter = meter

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
        from rezerv_agents.runtime.claude_sdk import attempt_request  # SDK types; imported when used

        settings = self._parent.settings

        async def attempt(prompt: str, number: int) -> RawAttempt:
            request = attempt_request(
                role=role,
                model=model,
                system_prompt=system_prompt,
                prompt=prompt,
                attempt=number,
                workspace=workspace,
                allowed_tools=allowed_tools,
                write_policy=write_policy,
                output_schema=output_schema,
                budget=budget,
                command_allowlist=command_allowlist,
                command_settings=settings.commands,
                transcripts_dir=settings.transcripts_dir,
            )
            before = await self._meter()
            reply = await self._spawn(request.model_dump_json(), workspace.name, role)
            after = await self._meter()
            if reply.error_kind == "budget":
                raise BudgetExceededError(reply.error or "agent budget exceeded")
            if reply.error_kind is not None:
                raise AgentRuntimeError(reply.error or "the agent failed")
            return RawAttempt(
                output=reply.output,
                usage=_minus(after.usage, before.usage),
                cost_usd=round(after.cost_usd - before.cost_usd, 6),
                turns=reply.turns,
                transcript_path=reply.transcript_path,
            )

        return await validated_run(
            attempt, task_input=task_input, output_schema=output_schema, validator=validator
        )

    async def _spawn(self, request_json: str, run_label: str, role: AgentRole) -> AttemptReply:
        home = Path(tempfile.mkdtemp(prefix="rezerv-worker-"))
        env = worker_env(self._credentials, self._parent.settings, self._parent.host_env, home)
        log = _log.bind(run_id=run_label, agent=role.value)
        try:
            process = await asyncio.create_subprocess_exec(
                *worker_command(self._parent.python),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                cwd=home,
            )
            try:
                stdout, stderr = await process.communicate(request_json.encode("utf-8"))
            except asyncio.CancelledError:
                if process.returncode is None:
                    process.kill()
                    await process.wait()
                raise
        finally:
            shutil.rmtree(home, ignore_errors=True)
        tail = redact(stderr.decode("utf-8", errors="replace")[-STDERR_TAIL:])
        if process.returncode != 0:
            log.error("agent worker crashed", extra={"exit_code": process.returncode, "stderr": tail})
            raise AgentRuntimeError(f"agent worker exited with code {process.returncode}: {tail[-500:]}")
        try:
            return AttemptReply.model_validate_json(stdout)
        except ValidationError as exc:
            raise AgentRuntimeError(f"agent worker sent an invalid reply: {exc}") from exc


def _minus(after: Usage, before: Usage) -> Usage:
    return Usage(
        input_tokens=after.input_tokens - before.input_tokens,
        output_tokens=after.output_tokens - before.output_tokens,
        cache_read_tokens=after.cache_read_tokens - before.cache_read_tokens,
        cache_write_tokens=after.cache_write_tokens - before.cache_write_tokens,
    )
