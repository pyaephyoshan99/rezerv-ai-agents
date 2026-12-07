"""Section 6.3 output schemas: Intake, Tester, Coder, Reviewer."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from rezerv_agents.domain.results import CodeResult, IntakeResult, Review, TestResult


def issue(severity: str) -> dict[str, object]:
    return {"severity": severity, "path": "src/A.cs", "line": 3, "description": "d", "suggestion": "s"}


def review(verdict: str, *issues: dict[str, object]) -> dict[str, object]:
    return {"verdict": verdict, "issues": list(issues), "plan_conformance": "AC1 done", "summary": "ok"}


def test_review_approve_with_minor_issues() -> None:
    assert Review.model_validate(review("approve", issue("minor"))).verdict == "approve"


@pytest.mark.parametrize("severity", ["blocker", "major"])
def test_review_cannot_approve_with_serious_issues(severity: str) -> None:
    with pytest.raises(ValidationError, match="cannot include blocker or major"):
        Review.model_validate(review("approve", issue(severity)))


def test_request_changes_needs_an_issue() -> None:
    with pytest.raises(ValidationError, match="needs at least one issue"):
        Review.model_validate(review("request_changes"))


def test_review_rejects_unknown_keys_and_bad_values() -> None:
    with pytest.raises(ValidationError):
        Review.model_validate(review("approve") | {"auto_merge": True})
    with pytest.raises(ValidationError):
        Review.model_validate(review("lgtm"))
    with pytest.raises(ValidationError):
        Review.model_validate(review("request_changes", issue("critical")))


def test_test_result_shapes() -> None:
    ok = {"tests_added": [{"path": "tests/a.cs", "name": "T", "covers": ["AC1"]}], "notes": ""}
    assert TestResult.model_validate(ok).tests_added[0].covers == ["AC1"]
    with pytest.raises(ValidationError):
        TestResult.model_validate({"tests_added": []})
    with pytest.raises(ValidationError):
        TestResult.model_validate({"tests_added": [{"path": "a", "name": "T", "covers": []}]})
    with pytest.raises(ValidationError):
        TestResult.model_validate({"tests_added": [{"path": "a", "name": "T", "covers": ["acceptance 1"]}]})


def test_code_result_and_intake() -> None:
    assert CodeResult.model_validate({"summary": "fix", "files_changed": ["src/a.cs"]}).notes == ""
    with pytest.raises(ValidationError):
        CodeResult.model_validate({"summary": "  "})
    with pytest.raises(ValidationError):
        IntakeResult.model_validate(
            {"decision": "yolo", "risk": "low", "reasons": [], "estimated_files": 0, "task_type": "bug"}
        )
