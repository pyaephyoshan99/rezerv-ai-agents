"""Agent outputs from BUILD_SPEC.md section 6.3 (shapes are normative).

Intake, Context, Tester, Coder and Reviewer.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from rezerv_agents.domain.task import TaskType

Text = Annotated[str, StringConstraints(min_length=1, strip_whitespace=True)]
AcId = Annotated[str, StringConstraints(pattern=r"^AC[0-9]+$")]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class IntakeResult(_Strict):
    decision: Literal["proceed", "manual_only", "split"]
    risk: Literal["low", "medium", "high"]
    reasons: list[Text] = Field(default_factory=list)
    estimated_files: int = Field(ge=0)
    task_type: TaskType


class RelevantFile(_Strict):
    path: Text
    why: Text


class ContextSymbol(_Strict):
    name: Text
    path: Text
    line: int = Field(ge=1)


class ContextPackage(_Strict):
    """What the Context agent found for a task (M9). ``rules`` and ``similar_past_runs`` are filled by the
    service, never by the model."""

    relevant_files: list[RelevantFile] = Field(default_factory=list, max_length=40)
    symbols: list[ContextSymbol] = Field(default_factory=list, max_length=60)
    rules: list[str] = Field(default_factory=list)
    similar_past_runs: list[str] = Field(default_factory=list)
    notes: str = ""


class TestAdded(_Strict):
    __test__ = False  # not a pytest test class

    path: Text
    name: Text
    covers: list[AcId] = Field(min_length=1)


class TestResult(_Strict):
    __test__ = False

    tests_added: list[TestAdded] = Field(min_length=1)
    notes: str = ""


class CodeResult(_Strict):
    summary: Text
    files_changed: list[Text] = Field(default_factory=list)
    notes: str = ""


class ReviewIssue(_Strict):
    severity: Literal["blocker", "major", "minor"]
    path: Text
    line: int | None = Field(default=None, ge=1)
    description: Text
    suggestion: str = ""


class Review(_Strict):
    verdict: Literal["approve", "request_changes"]
    issues: list[ReviewIssue] = Field(default_factory=list)
    plan_conformance: Text
    summary: Text

    @model_validator(mode="after")
    def _verdict_matches_issues(self) -> Review:
        serious = [i for i in self.issues if i.severity in ("blocker", "major")]
        if self.verdict == "approve" and serious:
            raise ValueError("verdict 'approve' cannot include blocker or major issues")
        if self.verdict == "request_changes" and not self.issues:
            raise ValueError("verdict 'request_changes' needs at least one issue")
        return self
