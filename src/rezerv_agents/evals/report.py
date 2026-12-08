"""Eval results: per task, per rule set, and the comparison between rule sets (BUILD_SPEC.md M8)."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class TaskResult(BaseModel):
    """One task, run once with one rule set."""

    model_config = ConfigDict(frozen=True)

    task_id: str
    rule_set: str
    attempt: int
    run_id: str | None
    state: str
    passed: bool
    reason: str
    reviewer_verdict: str | None = None
    review_rounds: int = 0
    cost_usd: float = 0.0
    turns: int = 0
    duration_seconds: float = 0.0
    hidden_tests: list[str] = Field(default_factory=list)


class RuleSetSummary(BaseModel):
    model_config = ConfigDict(frozen=True)

    rule_set: str
    runs: int
    passed: int
    pass_rate: float
    avg_review_rounds: float
    total_cost_usd: float
    avg_cost_usd: float
    avg_turns: float


class EvalReport(BaseModel):
    model_config = ConfigDict(frozen=True)

    eval_id: str
    repo: str
    setup_commit: str
    started_at: datetime
    finished_at: datetime
    rule_sets: list[str]
    tasks: list[str]
    repeat: int
    max_cost_usd: float
    stopped: str | None = None  # why the eval stopped early (cost cap, kill switch)
    results: list[TaskResult]
    summaries: list[RuleSetSummary]

    @property
    def total_cost_usd(self) -> float:
        return round(sum(r.cost_usd for r in self.results), 6)


def summarize(rule_set: str, results: list[TaskResult]) -> RuleSetSummary:
    mine = [r for r in results if r.rule_set == rule_set]
    runs = len(mine)
    passed = sum(r.passed for r in mine)
    cost = round(sum(r.cost_usd for r in mine), 6)

    def avg(total: float) -> float:
        return round(total / runs, 4) if runs else 0.0

    return RuleSetSummary(
        rule_set=rule_set,
        runs=runs,
        passed=passed,
        pass_rate=avg(passed),
        avg_review_rounds=avg(sum(r.review_rounds for r in mine)),
        total_cost_usd=cost,
        avg_cost_usd=avg(cost),
        avg_turns=avg(sum(r.turns for r in mine)),
    )


def render_report(report: EvalReport) -> str:
    lines = [
        f"Eval {report.eval_id} on {report.repo} (.agents from {report.setup_commit[:12]}): "
        f"{len(report.tasks)} task(s) x {len(report.rule_sets)} rule set(s) x {report.repeat}, "
        f"${report.total_cost_usd:.4f} spent",
    ]
    if report.stopped:
        lines.append(f"STOPPED EARLY: {report.stopped}")
    lines += ["", "Per task:"]
    header = (
        f"  {'task':<28} {'rule set':<16} {'#':>2}  {'result':<6} {'rounds':>6} {'cost':>9}  run / reason"
    )
    lines.append(header)
    for r in report.results:
        result, cost = ("PASS" if r.passed else "fail"), f"${r.cost_usd:.4f}"
        lines.append(
            f"  {r.task_id[:28]:<28} {r.rule_set[:16]:<16} {r.attempt:>2}  {result:<6} "
            f"{r.review_rounds:>6} {cost:>9}  {r.run_id or '-'}: {r.reason}"
        )
    lines += ["", "Per rule set:"]
    lines.append(
        f"  {'rule set':<16} {'passed':>9} {'rate':>6} {'avg rounds':>10} {'avg cost':>10} {'total':>10}"
    )
    for s in report.summaries:
        passed, avg_cost, total = f"{s.passed}/{s.runs}", f"${s.avg_cost_usd:.4f}", f"${s.total_cost_usd:.4f}"
        lines.append(
            f"  {s.rule_set[:16]:<16} {passed:>9} {s.pass_rate:>6.0%} {s.avg_review_rounds:>10.2f} "
            f"{avg_cost:>10} {total:>10}"
        )
    if len(report.summaries) == 2:
        a, b = report.summaries
        lines += [
            "",
            f"Comparison ({b.rule_set} vs {a.rule_set}): pass rate {b.pass_rate - a.pass_rate:+.0%}, "
            f"avg review rounds {b.avg_review_rounds - a.avg_review_rounds:+.2f}, "
            f"avg cost ${b.avg_cost_usd - a.avg_cost_usd:+.4f}",
        ]
        changed = _changed_tasks(report)
        if changed:
            lines.append("  Tasks whose result changed: " + "; ".join(changed))
    return "\n".join(lines)


def _changed_tasks(report: EvalReport) -> list[str]:
    a, b = report.rule_sets
    out = []
    for task in report.tasks:
        pa = [r.passed for r in report.results if r.task_id == task and r.rule_set == a]
        pb = [r.passed for r in report.results if r.task_id == task and r.rule_set == b]
        if pa and pb and sum(pa) / len(pa) != sum(pb) / len(pb):
            out.append(f"{task} {sum(pa)}/{len(pa)} -> {sum(pb)}/{len(pb)}")
    return out


def proposal_result(report: EvalReport, report_path: str) -> dict[str, object]:
    """What is stored on a rule proposal (``eval_result_json``) and shown in the Console."""
    return {
        "eval_id": report.eval_id,
        "finished_at": report.finished_at.isoformat(),
        "tasks": len(report.tasks),
        "repeat": report.repeat,
        "stopped": report.stopped,
        "summaries": [s.model_dump() for s in report.summaries],
        "report": report_path,
    }
