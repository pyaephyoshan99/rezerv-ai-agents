"""Agent worker process: runs ONE model attempt and exits (BUILD_SPEC.md section 4, rules 1-2).

Started by ``SubprocessRuntime`` as ``python -I -m rezerv_agents.worker`` with a scrubbed environment: the LLM
gateway's address and a per-job token (``ANTHROPIC_BASE_URL`` / ``ANTHROPIC_API_KEY``), a throwaway ``HOME``,
and the few variables the build tools need. It has no Claude API key, no database URL and no other credential.

Protocol: an ``AttemptRequest`` as JSON on stdin; an ``AttemptReply`` as JSON on stdout. Logs go to stderr.
``--env-names`` prints the names (never the values) of the variables the worker received: an isolation check.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys

from rezerv_agents.logs import configure_logging, get_logger
from rezerv_agents.runtime.base import AgentRuntimeError, BudgetExceededError
from rezerv_agents.runtime.protocol import AttemptReply, AttemptRequest

_log = get_logger(__name__)


async def _attempt(request: AttemptRequest) -> AttemptReply:
    from rezerv_agents.runtime.claude_sdk import run_attempt  # the heavy SDK import, only when needed

    try:
        # The CLI inherits this process's (scrubbed) environment, which holds the gateway settings.
        raw = await run_attempt(request, env={}, host_env=dict(os.environ))
    except BudgetExceededError as exc:
        return AttemptReply(error_kind="budget", error=str(exc))
    except AgentRuntimeError as exc:
        return AttemptReply(error_kind="runtime", error=str(exc))
    return AttemptReply.of(raw)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args == ["--env-names"]:
        sys.stdout.write(json.dumps(sorted(os.environ)) + "\n")
        return 0
    configure_logging(os.environ.get("REZERV_WORKER_LOG_LEVEL", "INFO"))
    request = AttemptRequest.model_validate_json(sys.stdin.read())
    reply = asyncio.run(_attempt(request))
    sys.stdout.write(reply.model_dump_json() + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
