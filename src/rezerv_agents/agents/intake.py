"""Intake: deterministic risk and size rules (BUILD_SPEC.md section 7.5). No model call in M3.

- Any path that matches a ``risk.manual_only`` glob -> ``manual_only``.
- More files than ``risk.max_files_changed`` -> ``split``.
- Otherwise -> ``proceed``. (A model-based decision for tasks no rule covers comes in a later milestone.)

``assess_task`` runs before planning on paths mentioned in the task text. ``assess_context`` (M9) runs the
manual-only rule on the files the Context agent found. ``assess_plan`` runs the rules again on the plan's file
list.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from rezerv_agents.domain.plan import Plan
from rezerv_agents.domain.repo_config import RepoConfig
from rezerv_agents.domain.results import ContextPackage, IntakeResult
from rezerv_agents.domain.task import Task
from rezerv_agents.policy import matches_deny

_PATH_TOKEN = re.compile(r"[\w.\-]+(?:/[\w.\-*]+)+")


def paths_in_text(text: str) -> list[str]:
    """Path-like tokens (``a/b``, ``src/Payments/Refund.cs``) in task text, in order, de-duplicated."""
    return list(dict.fromkeys(m.strip(".") for m in _PATH_TOKEN.findall(text)))


def _assess(paths: Iterable[str], config: RepoConfig, task: Task, source: str) -> IntakeResult:
    paths = list(dict.fromkeys(paths))
    reasons: list[str] = []
    for path in paths:
        pattern = matches_deny(path, config.risk.manual_only)
        if pattern is not None:
            reasons.append(f"{source} touches {path} (manual_only: {pattern})")
    if reasons:
        return IntakeResult(
            decision="manual_only",
            risk="high",
            reasons=reasons,
            estimated_files=len(paths),
            task_type=task.task_type,
        )
    if len(paths) > config.risk.max_files_changed:
        return IntakeResult(
            decision="split",
            risk="medium",
            reasons=[
                f"{source} lists {len(paths)} files, more than max_files_changed "
                f"({config.risk.max_files_changed}); split the task"
            ],
            estimated_files=len(paths),
            task_type=task.task_type,
        )
    return IntakeResult(
        decision="proceed",
        risk="low",
        reasons=[f"no deterministic risk rule fired on {source}"],
        estimated_files=len(paths),
        task_type=task.task_type,
    )


def assess_task(task: Task, config: RepoConfig) -> IntakeResult:
    return _assess(paths_in_text(f"{task.title}\n{task.description}"), config, task, "the task text")


def assess_context(package: ContextPackage, task: Task, config: RepoConfig) -> IntakeResult:
    """M9: the manual-only rule on the files the Context agent found. Only ``manual_only`` stops a run here:
    relevant files are files to read, not a count of files to change, so the size rule waits for the plan."""
    result = _assess([f.path for f in package.relevant_files], config, task, "the context step")
    if result.decision == "split":
        return result.model_copy(update={"decision": "proceed", "risk": "low", "reasons": []})
    return result


def assess_plan(plan: Plan, task: Task, config: RepoConfig) -> IntakeResult:
    paths = [f.path for f in plan.files] + [p for step in plan.steps for p in step.files]
    return _assess(paths, config, task, "the plan")
