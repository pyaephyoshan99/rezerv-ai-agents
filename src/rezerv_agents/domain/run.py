"""The record of one pipeline run (CLI milestones; persisted to the database from M4)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from rezerv_agents.domain.plan import Plan
from rezerv_agents.domain.results import IntakeResult, Review, TestResult
from rezerv_agents.domain.task import Task
from rezerv_agents.runtime.base import Usage

RunOutcome = Literal["running", "done", "needs_human", "manual_only", "cancelled", "failed"]
StageName = Literal[
    "intake", "baseline", "planning", "testing", "fail_first", "coding", "checks", "reviewing"
]


class StageRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    stage: StageName
    round: int = 0  # coding/review round, or planning/testing attempt
    ok: bool
    summary: str
    cost_usd: float = 0.0
    turns: int = 0
    usage: Usage = Field(default_factory=Usage)
    duration_s: float = 0.0


class RunReport(BaseModel):
    """Everything a human needs after a run: outcome, branch, commits, outputs, cost per stage."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    task: Task
    workspace: str
    branch: str
    base_sha: str
    outcome: RunOutcome = "running"
    reason: str = ""
    intake: IntakeResult | None = None
    plan: Plan | None = None
    tests: TestResult | None = None
    review: Review | None = None
    commits: list[str] = Field(default_factory=list)
    stages: list[StageRecord] = Field(default_factory=list)

    @property
    def cost_usd(self) -> float:
        return round(sum(s.cost_usd for s in self.stages), 6)

    @property
    def usage(self) -> Usage:
        total = Usage()
        for stage in self.stages:
            total = total + stage.usage
        return total

    def cost_by_stage(self) -> dict[str, float]:
        costs: dict[str, float] = {}
        for stage in self.stages:
            if stage.cost_usd:
                costs[stage.stage] = round(costs.get(stage.stage, 0.0) + stage.cost_usd, 6)
        return costs
