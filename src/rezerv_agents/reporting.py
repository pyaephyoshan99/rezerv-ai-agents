"""Human-readable views of a run, built from what the database holds (used by the CLI)."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from rezerv_agents.domain.results import Review, TestResult
from rezerv_agents.domain.run import PlanVersion, Run, RunEvent, StageResult, cost_by_stage, total_usage
from rezerv_agents.gateway.store import LlmCall
from rezerv_agents.runtime.base import Usage
from rezerv_agents.statemachine import RunState

# Exit codes for commands that drive a run: 0 done or cancelled, 1 failed, 3 needs a human, 4 still open.
EXIT_CODES: dict[RunState, int] = {
    RunState.DONE: 0,
    RunState.CANCELLED: 0,
    RunState.FAILED: 1,
    RunState.NEEDS_HUMAN: 3,
    RunState.MANUAL_ONLY: 3,
}
EXIT_STILL_OPEN = 4


def exit_code(state: RunState) -> int:
    return EXIT_CODES.get(state, EXIT_STILL_OPEN)


def usage_line(usage: Usage) -> str:
    return (
        f"input {usage.input_tokens} (cache write {usage.cache_write_tokens}, "
        f"cache read {usage.cache_read_tokens}) / output {usage.output_tokens} tokens"
    )


def commits(results: list[StageResult]) -> list[str]:
    """Commits made by the Tester and the Coder, oldest first."""
    found: list[str] = []
    for result in results:
        if result.stage in ("fail_first", "coding") and result.ok and result.ground_truth:
            sha = result.ground_truth.get("commit")
            if sha:
                found.append(str(sha))
    return found


def total_cost(results: list[StageResult]) -> float:
    return round(sum(r.cost_usd for r in results), 6)


def _latest_output(results: list[StageResult], stage: str) -> dict[str, Any] | None:
    for result in reversed(results):
        if result.stage == stage and result.output is not None:
            return result.output
    return None


def render_summary(run: Run, results: list[StageResult], saved: Path | None = None) -> str:
    by_stage = ", ".join(f"{stage} ${cost:.4f}" for stage, cost in cost_by_stage(results).items())
    lines = ["", f"Run {run.id}: {run.state.value.upper()}: {run.reason}"]
    if run.branch:
        lines.append(f"Branch: {run.branch} (local only, nothing pushed)")
    if run.workspace:
        lines.append(f"Workspace: {run.workspace}")
    made = commits(results)
    if made and run.base_sha:
        lines.append("Commits: " + ", ".join(sha[:10] for sha in made))
        lines.append(f"See the change: git -C {run.workspace} diff {run.base_sha[:10]}")
    tests = _latest_output(results, "testing")
    if tests is not None:
        lines.append(
            "Tests added: " + ", ".join(t.name for t in TestResult.model_validate(tests).tests_added)
        )
    review_out = _latest_output(results, "reviewing")
    if review_out is not None:
        review = Review.model_validate(review_out)
        lines.append(f"Review: {review.verdict}: {review.summary}")
        for issue in review.issues:
            lines.append(f"  - [{issue.severity}] {issue.path}: {issue.description}")
    lines.append(f"Cost: ${total_cost(results):.4f}" + (f" ({by_stage})" if by_stage else ""))
    lines.append(f"Tokens: {usage_line(total_usage(results))}")
    if saved is not None:
        lines.append(f"Saved: {saved}")
    return "\n".join(lines)


def render_history(events: list[RunEvent], results: list[StageResult]) -> str:
    lines = ["State changes:"]
    for event in events:
        start = event.from_state.value if event.from_state else "-"
        lines.append(
            f"  {event.created_at:%Y-%m-%d %H:%M:%S}  {start} -> {event.to_state.value}"
            f"  ({event.actor}) {event.reason}"
        )
    if results:
        lines.append("Stages:")
    for result in results:
        label = f"{result.stage} {result.attempt}" if result.attempt else result.stage
        cost = f" ${result.cost_usd:.4f}" if result.cost_usd else ""
        first_line = result.summary.splitlines()[0] if result.summary else ""
        lines.append(f"  {label}: {result.status}{cost} - {first_line}")
    return "\n".join(lines)


def render_llm_calls(calls: Sequence[LlmCall]) -> str:
    """Every model call the gateway recorded, summed per stage (the authoritative cost)."""
    by_stage: dict[str, tuple[int, float]] = {}
    for call in calls:
        count, cost = by_stage.get(call.stage, (0, 0.0))
        by_stage[call.stage] = (count + 1, cost + call.cost_usd)
    total = sum(c.cost_usd for c in calls)
    lines = [f"Model calls (gateway): {len(calls)}, ${total:.4f}"]
    lines += [f"  {stage}: {count} call(s), ${cost:.4f}" for stage, (count, cost) in by_stage.items()]
    failed = [c for c in calls if c.status_code >= 400]
    if failed:
        lines.append(f"  {len(failed)} call(s) failed upstream (status {failed[-1].status_code})")
    return "\n".join(lines)


def run_record(
    run: Run,
    results: list[StageResult],
    plans: list[PlanVersion],
    events: list[RunEvent],
    models: dict[str, str],
) -> dict[str, Any]:
    """The JSON written to ``runs_dir/<run>/run.json`` when a run stops (a convenience copy of the DB)."""
    return {
        "run": run.model_dump(mode="json"),
        "outcome": run.state.value,
        "reason": run.reason,
        "commits": commits(results),
        "cost_usd": total_cost(results),
        "cost_by_stage": cost_by_stage(results),
        "usage": total_usage(results).model_dump(),
        "models": models,
        "stages": [r.model_dump(mode="json") for r in results],
        "plans": [p.model_dump(mode="json") for p in plans],
        "events": [e.model_dump(mode="json") for e in events],
    }
