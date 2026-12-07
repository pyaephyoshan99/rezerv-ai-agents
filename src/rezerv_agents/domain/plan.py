"""Planner output: the ``Plan`` schema from BUILD_SPEC.md section 6.3 (shapes are normative)."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

Text = Annotated[str, StringConstraints(min_length=1, strip_whitespace=True)]
Risk = Literal["low", "medium", "high"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class RootCause(_Strict):
    statement: Text
    evidence: list[Text] = Field(min_length=1)


class PlanStep(_Strict):
    id: int = Field(ge=1)
    description: Text
    files: list[Text] = Field(default_factory=list)


class AcceptanceCriterion(_Strict):
    id: Annotated[str, StringConstraints(pattern=r"^AC[0-9]+$")]
    description: Text


class PlannedFile(_Strict):
    path: Text
    change: Literal["modify", "create", "delete"]
    risk: Risk


class SimilarPattern(_Strict):
    path: Text
    action: Literal["fix", "dismiss"]
    reason: Text


class Plan(_Strict):
    summary: Text
    root_cause: RootCause | None = None
    steps: list[PlanStep] = Field(min_length=1)
    acceptance_criteria: list[AcceptanceCriterion] = Field(min_length=1)
    files: list[PlannedFile] = Field(default_factory=list)
    similar_patterns: list[SimilarPattern] = Field(default_factory=list)
    risks: list[Text] = Field(default_factory=list)
    out_of_scope: list[Text] = Field(default_factory=list)

    @model_validator(mode="after")
    def _ids_are_unique(self) -> Plan:
        step_ids = [s.id for s in self.steps]
        if len(step_ids) != len(set(step_ids)):
            raise ValueError("step ids must be unique")
        ac_ids = [ac.id for ac in self.acceptance_criteria]
        if len(ac_ids) != len(set(ac_ids)):
            raise ValueError("acceptance criterion ids must be unique")
        return self
