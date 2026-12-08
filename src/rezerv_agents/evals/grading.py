"""Grading one eval task (BUILD_SPEC.md M8).

A task passes when:
1. the run finished ``DONE``: the Reviewer's last verdict was ``approve`` and the service's checks passed;
2. on a separate copy of the agent's branch, with the fix commit's test files added (the "hidden tests"), the
   repo's build and tests pass.

Hidden tests are the files the fix commit changed that match ``paths.tester_can_write`` (the repo's test
paths), taken as they are in the fix commit. They replace any file of the same path the agents wrote.
Grading never touches the agent's own workspace.
"""

from __future__ import annotations

import shutil
from collections.abc import Callable, Mapping
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from rezerv_agents.checks import CheckRunner
from rezerv_agents.config import GitSettings, Settings
from rezerv_agents.domain.repo_config import RepoConfig
from rezerv_agents.evals.sandbox import SourceRepo
from rezerv_agents.evals.tasks import EvalTask
from rezerv_agents.policy import matches_any, resolve_in_workspace
from rezerv_agents.workspace import run_git

ChecksFactory = Callable[[Path, RepoConfig, Settings], CheckRunner]
MAX_FAILURES_SHOWN = 10


class Grade(BaseModel):
    model_config = ConfigDict(frozen=True)

    passed: bool
    reason: str
    hidden_tests: list[str] = Field(default_factory=list)
    build_ok: bool | None = None
    tests_ok: bool | None = None
    failed_tests: list[str] = Field(default_factory=list)


async def hidden_tests(source: SourceRepo, task: EvalTask, config: RepoConfig) -> dict[str, str]:
    """Test files changed by the fix commit (path -> content in the fix). Deleted files are skipped."""
    base, fix = await source.commit(task.base), await source.commit(task.fix)
    changed = await source.changed_files(base, fix)
    tests: dict[str, str] = {}
    for path in matches_any(changed, config.paths.tester_can_write):
        text = await source.show(fix, path)
        if text is not None:
            tests[path] = text
    return tests


async def grade(
    *,
    workspace: Path,
    hidden: Mapping[str, str],
    config: RepoConfig,
    settings: Settings,
    checks_factory: ChecksFactory,
    scratch: Path,
) -> Grade:
    """Build and test a copy of ``workspace``'s committed branch with ``hidden`` tests added."""
    copy = scratch / "grading"
    try:
        await _clone(workspace, copy, settings.git)
        for path, text in hidden.items():
            target = resolve_in_workspace(copy, path).absolute
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        checks = checks_factory(copy, config, settings)
        build = await checks.build()
        if not build.ok:
            return Grade(
                passed=False,
                reason="build failed with the hidden tests",
                hidden_tests=sorted(hidden),
                build_ok=False,
            )
        report = await checks.tests()
        failed = [r.name for r in report.results if r.outcome == "failed"][:MAX_FAILURES_SHOWN]
        if not report.ok:
            reason = "tests failed with the hidden tests" + (f": {', '.join(failed)}" if failed else "")
            return Grade(
                passed=False,
                reason=reason,
                hidden_tests=sorted(hidden),
                build_ok=True,
                tests_ok=False,
                failed_tests=failed,
            )
        note = "" if hidden else " (the fix commit changed no test files: no hidden tests)"
        return Grade(
            passed=True,
            reason="reviewer approved; build and tests pass" + note,
            hidden_tests=sorted(hidden),
            build_ok=True,
            tests_ok=True,
        )
    finally:
        shutil.rmtree(copy, ignore_errors=True)


async def _clone(workspace: Path, dest: Path, git: GitSettings) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    await run_git(
        ["clone", "--quiet", "--no-hardlinks", "--", str(workspace.resolve()), str(dest)],
        cwd=dest.parent,
        git=git,
    )
