"""Human-readable views of a run, built from what the database holds (CLI output, PR bodies and comments)."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from rezerv_agents.config import GitHubSettings
from rezerv_agents.domain.plan import Plan
from rezerv_agents.domain.results import Review, TestResult
from rezerv_agents.domain.run import PlanVersion, Run, RunEvent, StageResult, cost_by_stage, total_usage
from rezerv_agents.gateway.store import LlmCall
from rezerv_agents.runtime.base import Usage
from rezerv_agents.statemachine import RunState

# Exit codes for commands that drive a run: 0 done, cancelled or PR open; 1 failed; 3 needs a human;
# 4 still open.
EXIT_CODES: dict[RunState, int] = {
    RunState.DONE: 0,
    RunState.PR_OPEN: 0,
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
        where = f"pushed; PR #{run.pr_number}" if run.pr_number else "local only, nothing pushed"
        lines.append(f"Branch: {run.branch} ({where})")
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
    """Every model call the gateway recorded, summed per stage (the authoritative cost).

    Input tokens count everything the model read: uncached, cache reads and cache writes (M9 compares them).
    """
    by_stage: dict[str, tuple[int, float, int]] = {}
    for call in calls:
        count, cost, read = by_stage.get(call.stage, (0, 0.0, 0))
        tokens = call.input_tokens + call.cache_read_tokens + call.cache_write_tokens
        by_stage[call.stage] = (count + 1, cost + call.cost_usd, read + tokens)
    total = sum(c.cost_usd for c in calls)
    lines = [f"Model calls (gateway): {len(calls)}, ${total:.4f}"]
    lines += [
        f"  {stage}: {count} call(s), ${cost:.4f}, {read:,} input tokens"
        for stage, (count, cost, read) in by_stage.items()
    ]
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


# ---------------------------------------------------------------------------------------------- GitHub (M5)

COMMANDS_HELP = (
    "Comment `/agent fix <what to change>` to ask the agents for a change on this branch, or "
    "`/remember <rule>` to propose a team rule. Only allowlisted users can use these commands."
)


def safe_md(text: str) -> str:
    """Agent and task text going into GitHub: no @-mentions (they would notify people), no HTML comments."""
    return text.replace("@", "@\u200b").replace("<!--", "&lt;!--")


def _cell(text: str) -> str:
    return safe_md(" ".join(text.split())).replace("|", "\\|")


def _fenced(text: str) -> str:
    return "~~~text\n" + text.replace("~~~", "~ ~ ~").strip() + "\n~~~"


def pr_title(run: Run) -> str:
    return f"[Agent] {' '.join(run.task.title.split())} ({run.id})"[:256]


def render_pr_body(run: Run, plan: Plan, approved_by: str | None, results: list[StageResult]) -> str:
    """The draft PR's body (section 8.2): plan, acceptance criteria -> tests, ground truth, review, cost."""
    lines = [
        f"> Opened by **rezerv-agents** for run **{run.id}**. "
        "A person reviews and merges it; the agents never merge.",
        "",
        f"**Task:** {safe_md(run.task.title)} · **Type:** {run.task.task_type} · "
        f"**Asana:** {_asana_link(run)}",
        "",
        "## Approved plan" + (f" (approved by {safe_md(approved_by)})" if approved_by else ""),
        "",
        safe_md(plan.summary),
        "",
    ]
    lines += [f"{step.id}. {safe_md(step.description)}" for step in plan.steps]

    tests_out = _latest_output(results, "testing")
    tests = TestResult.model_validate(tests_out).tests_added if tests_out else []
    lines += ["", "## Acceptance criteria → tests", "", "| AC | Criterion | Tests |", "|---|---|---|"]
    for ac in plan.acceptance_criteria:
        covering = [f"`{_cell(t.name)}`" for t in tests if ac.id in t.covers]
        lines.append(f"| {ac.id} | {_cell(ac.description)} | {', '.join(covering) or '_none_'} |")

    lines += ["", "## Ground truth (run by the service, not by an agent)", ""]
    baseline = next((r for r in results if r.stage == "baseline"), None)
    if baseline is not None:
        lines.append(f"- Base branch before the change: {safe_md(baseline.summary)}")
    fail_first = next((r for r in reversed(results) if r.stage == "fail_first" and r.ok), None)
    if fail_first is not None:
        lines.append(f"- New tests before the change: {safe_md(fail_first.summary)}")
    checks = next((r for r in reversed(results) if r.stage == "checks" and r.ok), None)
    if checks is not None and checks.ground_truth:
        lines += ["- After the change:", "", _fenced(str(checks.ground_truth.get("check_results", "")))]

    review_out = _latest_output(results, "reviewing")
    if review_out is not None:
        review = Review.model_validate(review_out)
        lines += ["", "## Reviewer (agent)", "", f"**{review.verdict}**: {safe_md(review.summary)}"]
        for issue in review.issues:
            where = f"{issue.path}:{issue.line}" if issue.line else issue.path
            lines.append(f"- [{issue.severity}] `{_cell(where)}`: {_cell(issue.description)}")

    fixes = [r for r in results if r.stage == "fix_request" and r.output]
    if fixes:
        lines += ["", "## Changes requested on this PR", ""]
        for fix in fixes:
            output = fix.output or {}
            who = str(output.get("requested_by", "")).removeprefix("github:")
            lines.append(f"{fix.attempt}. {_cell(str(output.get('instruction', '')))} (by {safe_md(who)})")

    by_stage = ", ".join(f"{stage} ${cost:.2f}" for stage, cost in cost_by_stage(results).items())
    lines += [
        "",
        "## Cost",
        "",
        f"${total_cost(results):.2f}" + (f" ({by_stage})" if by_stage else ""),
        "",
        "---",
        COMMANDS_HELP,
    ]
    return "\n".join(lines) + "\n"


def render_fix_comment(run: Run, results: list[StageResult], fix_number: int, sha: str) -> str:
    code = next((r for r in reversed(results) if r.stage == "coding" and r.ok), None)
    summary = safe_md(code.summary) if code is not None else "no summary"
    return (
        f"Pushed `{sha[:10]}` for `/agent fix` #{fix_number} ({run.id}): {summary}\n\n"
        "Build, tests and static checks pass, and the Reviewer agent approved. The PR description is updated."
    )


def _asana_link(run: Run) -> str:
    return asana_task_url(run.asana_task_gid) or "none (CLI run)"


def asana_task_url(task_gid: str | None) -> str | None:
    return f"https://app.asana.com/0/0/{task_gid}" if task_gid else None


def pr_url(github: GitHubSettings, run: Run) -> str | None:
    """The run's pull request on GitHub, if it has one."""
    if run.pr_number is None or not github.is_github_repo(run.repo):
        return None
    return f"{github.git_url.rstrip('/')}/{run.repo}/pull/{run.pr_number}"
