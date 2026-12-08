from __future__ import annotations

from datetime import UTC, datetime

from rezerv_agents.domain.run import Run, RunEvent, StageResult
from rezerv_agents.reporting import EXIT_STILL_OPEN, commits, exit_code, render_history, render_summary
from rezerv_agents.runtime.base import Usage
from rezerv_agents.statemachine import RunState
from tests.unit.test_pipeline import TASK

NOW = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)


def _run(state: RunState = RunState.DONE) -> Run:
    return Run(
        id="R-0004",
        number=4,
        repo="/r",
        task=TASK,
        state=state,
        reason="local run: branch ready",
        branch="agent/R-0004-x",
        base_sha="abcdef0123456789",
        workspace="/w/R-0004",
        created_by="t",
        created_at=NOW,
        updated_at=NOW,
    )


def _stage(stage: str, *, ok: bool = True, cost: float = 0.0, **extra: object) -> StageResult:
    return StageResult.model_validate(
        {
            "stage": stage,
            "attempt": 1,
            "status": "ok" if ok else "failed",
            "summary": f"{stage} summary\nsecond line",
            "cost_usd": cost,
            "usage": Usage(input_tokens=10, output_tokens=2),
            "started_at": NOW,
            **extra,
        }
    )


def test_commits_only_from_accepted_writing_stages() -> None:
    results = [
        _stage("fail_first", ok=False, ground_truth={"feedback": "x"}),
        _stage("fail_first", ground_truth={"commit": "t1"}),
        _stage("coding", ground_truth={"commit": "c1"}),
        _stage("coding", ground_truth={"commit": None}),
        _stage("checks", ground_truth={"commit": "not-a-commit"}),
    ]
    assert commits(results) == ["t1", "c1"]


def test_summary() -> None:
    review = {"verdict": "approve", "issues": [], "plan_conformance": "ok", "summary": "looks right"}
    results = [
        _stage("planning", cost=0.1),
        _stage("fail_first", ground_truth={"commit": "1111111111aa"}),
        _stage("reviewing", cost=0.2, output=review),
    ]
    text = render_summary(_run(), results)
    assert "Run R-0004: DONE: local run: branch ready" in text
    assert "Commits: 1111111111" in text
    assert "See the change: git -C /w/R-0004 diff abcdef0123" in text
    assert "Review: approve: looks right" in text
    assert "Cost: $0.3000 (planning $0.1000, reviewing $0.2000)" in text
    assert "input 30 " in text


def test_history_uses_first_summary_line() -> None:
    events = [
        RunEvent(from_state=None, to_state=RunState.RECEIVED, actor="t", reason="submitted", created_at=NOW)
    ]
    text = render_history(events, [_stage("planning", cost=0.1)])
    assert "- -> RECEIVED  (t) submitted" in text
    assert "planning 1: ok $0.1000 - planning summary" in text
    assert "second line" not in text


def test_exit_codes() -> None:
    assert exit_code(RunState.DONE) == 0
    assert exit_code(RunState.CANCELLED) == 0
    assert exit_code(RunState.FAILED) == 1
    assert exit_code(RunState.NEEDS_HUMAN) == 3
    assert exit_code(RunState.MANUAL_ONLY) == 3
    assert exit_code(RunState.AWAITING_APPROVAL) == EXIT_STILL_OPEN


def test_llm_calls_summary_per_stage() -> None:
    from rezerv_agents.gateway.store import LlmCall
    from rezerv_agents.reporting import render_llm_calls

    def call(stage: str, cost: float, status: int = 200) -> LlmCall:
        return LlmCall(stage, "claude-sonnet-5-5", status, 1000, 1, 200, 30, cost, NOW)

    text = render_llm_calls([call("planning", 0.05), call("planning", 0.02), call("coding", 0.03, 529)])
    assert text.splitlines() == [
        "Model calls (gateway): 3, $0.1000",
        "  planning: 2 call(s), $0.0700, 2,460 input tokens",
        "  coding: 1 call(s), $0.0300, 1,230 input tokens",
        "  1 call(s) failed upstream (status 529)",
    ]
