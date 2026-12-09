"""Agent Console API (BUILD_SPEC.md section 16, M7), served by ``rezerv-agents console``.

Endpoints (JSON, under ``/api/console``):
- ``GET /me``: who the Console acts as;
- ``GET /runs``: runs with state, owner and cost; ``GET /runs/{id}``: timeline, stage outputs, plans, cost
  per stage and model calls;
- ``GET /approvals``: runs waiting for plan approval, with the plan;
- ``POST /runs/{id}/approve | revise | stop``: the same ``RunStore.decide`` that Asana's comment commands
  use, so the effect and the audit trail (``run_events``, Asana outbox) are the same; only the actor differs.
  ``approve`` and ``revise`` carry the ``plan_version`` on screen and get 409 if a newer plan exists, so a
  decision never applies to a plan the person did not see. ``revise`` can also save the feedback as a rule
  proposal ("save as rule", section 9.4), in the same transaction as the revision;
- ``GET /kill-switch``, ``POST /kill-switch``;
- ``GET /rules``, ``GET /rules/{id}``: rule proposals with their draft, status and rules PR (M8, 9.4);
  ``POST /rules/{id}/approve | reject``. Approval only marks the proposal ``approved``: ``serve`` opens the
  PR, so the Console still needs no GitHub credentials. The proposer cannot approve their own rule unless
  ``rules.single_member_pilot`` is set (section 9.4).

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
from rezerv_agents.db.rule_store import (
    ProposalNotFoundError,
    RuleStore,
    SelfApprovalError,
    WrongStatusError,
)
from rezerv_agents.db.store import (
    NoPlanError,
    NotAwaitingApprovalError,
    RunNotFoundError,
    RunStore,
    StalePlanError,
)
from rezerv_agents.domain.plan import Plan
from rezerv_agents.domain.rule_proposal import (
    APPROVABLE,
    RULE_STATUSES,
    RuleDraft,
    RuleProposal,
    RuleSource,
    RuleStatus,
)
from rezerv_agents.domain.run import Decision, Run, cost_by_stage
from rezerv_agents.gateway.store import GatewayStore
from rezerv_agents.hosts import is_loopback_host
from rezerv_agents.logs import get_logger
from rezerv_agents.reporting import asana_task_url, pr_url
from rezerv_agents.statemachine import RunState, asana_status

API_PREFIX = "/api/console"
CONSOLE_HEADER = "X-Rezerv-Console"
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
    plan: PlanOut | None  # the latest version, the one to decide on
    # The feedback that produced it: saved on the previous version when someone asked for a revision.
    requested_changes: str | None


class ApproveIn(_Model):
    plan_version: int = Field(ge=1)  # the version on screen; refused if a newer plan exists


class ReviseIn(_Model):
    plan_version: int = Field(ge=1)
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


class RuleOut(_Model):
    id: int
    repo: str
    area: str | None
    text: str
    source: RuleSource
    source_run_id: str | None
    proposed_by: str
    status: RuleStatus
    draft: RuleDraft | None
    rule_markdown: str | None
    draft_attempts: int
    last_error: str | None
    decided_by: str | None
    decided_at: datetime | None
    decision_note: str | None
    eval_result: dict[str, Any] | None
    pr_number: int | None
    pr_url: str | None
    pr_branch: str | None
    created_at: datetime
    updated_at: datetime
    can_approve: bool  # for the Console's acting user
    approve_blocked: str | None  # why not, when the status would allow it


class RejectIn(_Model):
    note: str = Field(default="", max_length=MAX_TEXT_CHARS)


def create_console_app(
    *,
    store: RunStore,
    gateway: GatewayStore,
    settings: Settings,
    actor: str,
    static_dir: Path | None = None,
    rules: RuleStore | None = None,
) -> FastAPI:
    rule_store = rules if rules is not None else RuleStore(store.engine)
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

    async def approval(run: Run, cost: float) -> Approval:
        plans = await store.plans(run.id)
        return Approval(
            run=await summary(run, cost),
            plan=PlanOut.model_validate(plans[-1], from_attributes=True) if plans else None,
            requested_changes=plans[-2].feedback if len(plans) > 1 else None,
        )

    async def decide(
        run_id: str, decision: Decision, *, plan_version: int | None, feedback: str = "", rule: str = ""
    ) -> tuple[Run, int | None]:
        proposal = None
        try:
            if rule and plan_version is not None:  # revise with "save as rule": one transaction
                run, proposal = await store.revise_with_rule(
                    run_id, actor=actor, plan_version=plan_version, feedback=feedback, rule=rule
                )
            else:
                run = await store.decide(
                    run_id, decision, actor=actor, plan_version=plan_version, feedback=feedback
                )
        except RunNotFoundError:
            raise HTTPException(404, f"run not found: {run_id}") from None
        except (NotAwaitingApprovalError, NoPlanError, StalePlanError) as exc:
            raise HTTPException(409, str(exc)) from None
        _log.info(
            "console decision",
            extra={"run_id": run_id, "decision": decision, "actor": actor, "plan_version": plan_version},
        )
        return run, proposal

    def rule_out(proposal: RuleProposal) -> RuleOut:
        blocked = None
        if proposal.proposed_by == actor and not settings.rules.single_member_pilot:
            blocked = "you proposed this rule: another pilot member must approve it"
        return RuleOut(
            **proposal.model_dump(exclude={"pr_attempts"}),
            can_approve=proposal.status in APPROVABLE and blocked is None,
            approve_blocked=blocked if proposal.status in APPROVABLE else None,
        )

    async def rule_action(action: Callable[[], Awaitable[RuleProposal]]) -> RuleOut:
        try:
            proposal = await action()
        except ProposalNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except SelfApprovalError as exc:
            raise HTTPException(403, str(exc)) from None
        except WrongStatusError as exc:
            raise HTTPException(409, str(exc)) from None
        _log.info(
            "console rule decision",
            extra={"proposal": proposal.id, "status": proposal.status, "actor": actor},
        )
        return rule_out(proposal)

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
        return {"approvals": [await approval(run, cost) for run, cost in rows]}

    @router.post("/runs/{run_id}/approve")
    async def approve(run_id: str, body: ApproveIn) -> DecisionOut:
        run, _ = await decide(run_id, "approve", plan_version=body.plan_version)
        return DecisionOut(run=await summary(run))

    @router.post("/runs/{run_id}/revise")
    async def revise(run_id: str, body: ReviseIn) -> DecisionOut:
        rule = (body.rule or "").strip()
        run, proposal = await decide(
            run_id, "revise", plan_version=body.plan_version, feedback=body.feedback.strip(), rule=rule
        )
        return DecisionOut(run=await summary(run), rule_proposal_id=proposal)

    @router.post("/runs/{run_id}/stop")
    async def stop(run_id: str, body: EmptyIn) -> DecisionOut:
        run, _ = await decide(run_id, "stop", plan_version=None)
        return DecisionOut(run=await summary(run))

    @router.get("/kill-switch")
    async def kill_switch() -> KillSwitchOut:
        return KillSwitchOut.model_validate(await store.kill_switch(), from_attributes=True)

    @router.post("/kill-switch")
    async def set_kill_switch(body: KillSwitchIn) -> KillSwitchOut:
        state = await store.set_kill_switch(body.on, actor=actor)
        return KillSwitchOut.model_validate(state, from_attributes=True)

    @router.get("/rules")
    async def rule_list(limit: int = 200, status: str | None = None) -> dict[str, list[RuleOut]]:
        if status is not None and status not in RULE_STATUSES:
            raise HTTPException(422, f"unknown status: {status}")
        statuses: list[RuleStatus] | None = [status] if status is not None else None
        found = await rule_store.list_proposals(statuses=statuses, limit=min(max(limit, 1), 500))
        return {"rules": [rule_out(p) for p in found]}

    @router.get("/rules/{proposal_id}")
    async def rule_detail(proposal_id: int) -> RuleOut:
        return await rule_action(lambda: rule_store.get(proposal_id))

    @router.post("/rules/{proposal_id}/approve")
    async def approve_rule(proposal_id: int, body: EmptyIn) -> RuleOut:
        allow_self = settings.rules.single_member_pilot
        return await rule_action(lambda: rule_store.approve(proposal_id, actor=actor, allow_self=allow_self))

    @router.post("/rules/{proposal_id}/reject")
    async def reject_rule(proposal_id: int, body: RejectIn) -> RuleOut:
        return await rule_action(lambda: rule_store.reject(proposal_id, actor=actor, note=body.note.strip()))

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
    host = request.headers.get("host", "")
    if not is_loopback_host(host):
        _log.warning("console request refused: host", extra={"host": host[:100]})
        return JSONResponse({"detail": "the Console only answers on localhost"}, status_code=421)
    if request.method not in ("GET", "HEAD"):
        if request.headers.get(CONSOLE_HEADER) != "1":
            return JSONResponse({"detail": f"missing {CONSOLE_HEADER} header"}, status_code=403)
        content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
        if content_type != "application/json":
            return JSONResponse({"detail": "Content-Type must be application/json"}, status_code=415)
    return None
