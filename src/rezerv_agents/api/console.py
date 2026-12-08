"""Agent Console API (BUILD_SPEC.md section 16, M7), served by ``rezerv-agents console``.

Endpoints (JSON, under ``/api/console``):
- ``GET /me``: who the Console acts as;
- ``GET /runs``: runs with state, owner and cost; ``GET /runs/{id}``: timeline, stage outputs, plans, cost
  per stage and model calls;
- ``GET /approvals``: runs waiting for plan approval, with the plan;
- ``POST /runs/{id}/approve | revise | stop``: the same ``RunStore.decide`` that Asana's comment commands
  use, so the effect and the audit trail (``run_events``, Asana outbox) are the same; only the actor differs.
  ``revise`` can also save the feedback as a rule proposal ("save as rule", section 9.4);
- ``GET /kill-switch``, ``POST /kill-switch``.

No login yet (company SSO is ``TODO(human)``), so the Console must only be reachable from this machine:
- the server binds to loopback only (``cli.console``);
- the ``Host`` header must be a loopback name, which blocks DNS rebinding;
- every POST needs ``Content-Type: application/json`` and the ``X-Rezerv-Console`` header. Browsers can't
  send either cross-site without a CORS preflight, and no CORS is allowed, which blocks cross-site requests;
- pages can't be framed (clickjacking) and only load scripts from the Console itself.

Task, plan and agent text is untrusted: the UI renders it as plain text only.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from rezerv_agents.config import Settings
from rezerv_agents.db.store import NoPlanError, NotAwaitingApprovalError, RunNotFoundError, RunStore
from rezerv_agents.domain.plan import Plan
from rezerv_agents.domain.run import Decision, Run, cost_by_stage
from rezerv_agents.gateway.store import GatewayStore
from rezerv_agents.logs import get_logger
from rezerv_agents.reporting import asana_task_url, pr_url
from rezerv_agents.statemachine import RunState, asana_status

API_PREFIX = "/api/console"
CONSOLE_HEADER = "X-Rezerv-Console"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "[::1]", "::1"})
MAX_TEXT_CHARS = 4_000
SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
    ),
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}

_log = get_logger(__name__)


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RunSummary(_Model):
    id: str
    title: str
    repo: str
    task_type: str
    state: RunState
    status: str  # the Asana-style label (section 5)
    reason: str
    owner: str
    risk: str | None
    cost_usd: float
    pr_number: int | None
    pr_url: str | None
    asana_url: str | None
    created_at: datetime
    updated_at: datetime


class EventOut(_Model):
    from_state: RunState | None
    to_state: RunState
    actor: str
    reason: str
    created_at: datetime


class StageOut(_Model):
    stage: str
    attempt: int
    status: str
    summary: str
    output: dict[str, Any] | None
    ground_truth: dict[str, Any] | None
    cost_usd: float
    turns: int
    input_tokens: int
    output_tokens: int
    started_at: datetime
    finished_at: datetime | None


class PlanOut(_Model):
    version: int
    plan: Plan
    feedback: str | None
    approved_by: str | None
    approved_at: datetime | None
    created_at: datetime


class CallOut(_Model):
    stage: str
    model: str
    status_code: int
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    cost_usd: float
    created_at: datetime


class TaskOut(_Model):
    title: str
    description: str
    task_type: str
    source: str


class RunDetail(_Model):
    run: RunSummary
    task: TaskOut
    branch: str | None
    events: list[EventOut]
    stages: list[StageOut]
    plans: list[PlanOut]
    cost_by_stage: dict[str, float]
    calls: list[CallOut]


class Approval(_Model):
    run: RunSummary
    plan: PlanOut | None


class ReviseIn(_Model):
    feedback: str = Field(min_length=1, max_length=MAX_TEXT_CHARS)
    rule: str | None = Field(default=None, max_length=MAX_TEXT_CHARS)  # "save as rule"


class EmptyIn(_Model):
    pass


class KillSwitchIn(_Model):
    on: bool


class KillSwitchOut(_Model):
    on: bool
    changed_by: str | None
    changed_at: datetime | None


class DecisionOut(_Model):
    run: RunSummary
    rule_proposal_id: int | None = None


def host_name(host_header: str) -> str:
    """``Host`` without its port (IPv6 literals keep their brackets)."""
    host = host_header.strip().lower()
    if host.startswith("["):
        return host[: host.find("]") + 1] if "]" in host else host
    return host.rsplit(":", 1)[0] if ":" in host else host


def create_console_app(
    *,
    store: RunStore,
    gateway: GatewayStore,
    settings: Settings,
    actor: str,
    static_dir: Path | None = None,
) -> FastAPI:
    app = FastAPI(title="rezerv-agents console", docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def guard(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        response = _refusal(request) or await call_next(request)
        response.headers.update(SECURITY_HEADERS)
        return response

    router = APIRouter(prefix=API_PREFIX)

    async def summary(run: Run, cost: float | None = None) -> RunSummary:
        spent = cost if cost is not None else await store.spent_usd(run.id)
        return RunSummary(
            id=run.id,
            title=run.task.title,
            repo=run.repo,
            task_type=run.task.task_type,
            state=run.state,
            status=asana_status(run.state),
            reason=run.reason,
            owner=run.created_by,
            risk=run.risk,
            cost_usd=round(spent, 6),
            pr_number=run.pr_number,
            pr_url=pr_url(settings.github, run),
            asana_url=asana_task_url(run.asana_task_gid),
            created_at=run.created_at,
            updated_at=run.updated_at,
        )

    async def get_run(run_id: str) -> Run:
        try:
            return await store.get_run(run_id)
        except RunNotFoundError:
            raise HTTPException(404, f"run not found: {run_id}") from None

    async def latest_plan(run_id: str) -> PlanOut | None:
        plans = await store.plans(run_id)
        return PlanOut.model_validate(plans[-1], from_attributes=True) if plans else None

    async def decide(run_id: str, decision: Decision, feedback: str = "") -> Run:
        try:
            run = await store.decide(run_id, decision, actor=actor, feedback=feedback)
        except RunNotFoundError:
            raise HTTPException(404, f"run not found: {run_id}") from None
        except NotAwaitingApprovalError as exc:
            raise HTTPException(409, str(exc)) from None
        except NoPlanError as exc:
            raise HTTPException(409, str(exc)) from None
        _log.info("console decision", extra={"run_id": run_id, "decision": decision, "actor": actor})
        return run

    @router.get("/me")
    async def me() -> dict[str, str]:
        return {"actor": actor, "auth": "localhost only (no SSO yet)"}

    @router.get("/runs")
    async def runs(limit: int = 50, state: RunState | None = None) -> dict[str, list[RunSummary]]:
        rows = await store.runs_with_cost(limit=min(max(limit, 1), 500), states=[state] if state else None)
        return {"runs": [await summary(run, cost) for run, cost in rows]}

    @router.get("/runs/{run_id}")
    async def run_detail(run_id: str) -> RunDetail:
        run = await get_run(run_id)
        results = await store.stage_results(run_id)
        return RunDetail(
            run=await summary(run),
            task=TaskOut.model_validate(run.task, from_attributes=True),
            branch=run.branch,
            events=[EventOut.model_validate(e, from_attributes=True) for e in await store.events(run_id)],
            stages=[
                StageOut(
                    stage=r.stage,
                    attempt=r.attempt,
                    status=r.status,
                    summary=r.summary,
                    output=r.output,
                    ground_truth=r.ground_truth,
                    cost_usd=r.cost_usd,
                    turns=r.turns,
                    input_tokens=r.usage.input_tokens,
                    output_tokens=r.usage.output_tokens,
                    started_at=r.started_at,
                    finished_at=r.finished_at,
                )
                for r in results
            ],
            plans=[PlanOut.model_validate(p, from_attributes=True) for p in await store.plans(run_id)],
            cost_by_stage=cost_by_stage(results),
            calls=[CallOut.model_validate(c, from_attributes=True) for c in await gateway.calls(run_id)],
        )

    @router.get("/approvals")
    async def approvals() -> dict[str, list[Approval]]:
        rows = await store.runs_with_cost(limit=500, states=[RunState.AWAITING_APPROVAL])
        return {
            "approvals": [
                Approval(run=await summary(run, cost), plan=await latest_plan(run.id)) for run, cost in rows
            ]
        }

    @router.post("/runs/{run_id}/approve")
    async def approve(run_id: str, body: EmptyIn) -> DecisionOut:
        return DecisionOut(run=await summary(await decide(run_id, "approve")))

    @router.post("/runs/{run_id}/revise")
    async def revise(run_id: str, body: ReviseIn) -> DecisionOut:
        run = await decide(run_id, "revise", body.feedback.strip())
        proposal = None
        if body.rule is not None and body.rule.strip():
            proposal = await store.add_rule_proposal(
                repo=run.repo, text=body.rule.strip(), proposed_by=actor, source_run_id=run.id
            )
        return DecisionOut(run=await summary(run), rule_proposal_id=proposal)

    @router.post("/runs/{run_id}/stop")
    async def stop(run_id: str, body: EmptyIn) -> DecisionOut:
        return DecisionOut(run=await summary(await decide(run_id, "stop")))

    @router.get("/kill-switch")
    async def kill_switch() -> KillSwitchOut:
        return KillSwitchOut.model_validate(await store.kill_switch(), from_attributes=True)

    @router.post("/kill-switch")
    async def set_kill_switch(body: KillSwitchIn) -> KillSwitchOut:
        state = await store.set_kill_switch(body.on, actor=actor)
        return KillSwitchOut.model_validate(state, from_attributes=True)

    app.include_router(router)

    @app.get(API_PREFIX + "/{rest:path}", include_in_schema=False)
    async def unknown(rest: str) -> JSONResponse:
        return JSONResponse({"detail": "not found"}, status_code=404)

    if static_dir is not None and (static_dir / "index.html").is_file():
        app.mount("/", StaticFiles(directory=static_dir, html=True), name="ui")
    else:

        @app.get("/", include_in_schema=False)
        async def no_ui() -> Response:
            return Response(
                "The Console UI is not built. Run: cd console && npm ci && npm run build\n",
                media_type="text/plain",
            )

    return app


def _refusal(request: Request) -> Response | None:
    host = host_name(request.headers.get("host", ""))
    if host not in LOOPBACK_HOSTS:
        _log.warning("console request refused: host", extra={"host": host[:100]})
        return JSONResponse({"detail": "the Console only answers on localhost"}, status_code=421)
    if request.method not in ("GET", "HEAD"):
        if request.headers.get(CONSOLE_HEADER) != "1":
            return JSONResponse({"detail": f"missing {CONSOLE_HEADER} header"}, status_code=403)
        content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
        if content_type != "application/json":
            return JSONResponse({"detail": "Content-Type must be application/json"}, status_code=415)
    return None
