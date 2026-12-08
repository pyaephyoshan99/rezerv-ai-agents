"""Read models for runs as stored in the database (BUILD_SPEC.md sections 5 and 10)."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from rezerv_agents.domain.plan import Plan
from rezerv_agents.domain.task import Task
from rezerv_agents.runtime.base import Usage
from rezerv_agents.statemachine import RunState

StageName = Literal[
    "intake",
    "baseline",
    "index",  # symbol index built or reused (M9)
    "summaries",  # folder summaries written by the context model (M9)
    "context",  # the Context agent's package (M9)
    "planning",
    "testing",
    "fail_first",
    "coding",
    "checks",
    "reviewing",
    "publish",  # push + draft PR / PR update (M5)
    "fix_request",  # an `/agent fix` from the PR, with its instruction (M5)
]
JobKind = Literal["intake", "context", "plan", "test", "code", "review", "publish"]
StageStatus = Literal["ok", "failed"]
Decision = Literal["approve", "revise", "stop"]


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True)


class Run(_Frozen):
    id: str
    number: int
    repo: str
    task: Task
    state: RunState
    reason: str
    branch: str | None = None
    base_sha: str | None = None
    workspace: str | None = None
    pr_number: int | None = None
    risk: str | None = None
    asana_task_gid: str | None = None
    created_by: str
    created_at: datetime
    updated_at: datetime


class RunEvent(_Frozen):
    from_state: RunState | None
    to_state: RunState
    actor: str
    reason: str
    created_at: datetime


class StageResult(_Frozen):
    stage: StageName
    attempt: int
    status: StageStatus
    summary: str
    output: dict[str, Any] | None = None
    ground_truth: dict[str, Any] | None = None
    cost_usd: float = 0.0
    turns: int = 0
    usage: Usage = Field(default_factory=Usage)
    started_at: datetime
    finished_at: datetime | None = None

    @property
    def ok(self) -> bool:
        return self.status == "ok"


class PlanVersion(_Frozen):
    version: int
    plan: Plan
    feedback: str | None = None
    approved_by: str | None = None
    approved_at: datetime | None = None
    created_at: datetime


class Job(_Frozen):
    id: int
    run_id: str
    kind: JobKind
    payload: dict[str, Any]
    attempts: int


def cost_by_stage(results: list[StageResult]) -> dict[str, float]:
    costs: dict[str, float] = {}
    for result in results:
        if result.cost_usd:
            costs[result.stage] = round(costs.get(result.stage, 0.0) + result.cost_usd, 6)
    return costs


def total_usage(results: list[StageResult]) -> Usage:
    total = Usage()
    for result in results:
        total = total + result.usage
    return total
