"""Test helpers for evals (M8b): a target repo with a generated history of past solved tasks.

``history_repo`` turns the sample repo into: ``base`` (the sample as it is) -> ``fix`` (the midnight fix plus
its test, like a merged PR) -> a commit adding ``.agents/evals/tasks.yaml`` on ``main``.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from rezerv_agents.checks import CheckRunner, CommandCheck, TestReport
from rezerv_agents.config import Settings
from rezerv_agents.domain.repo_config import RepoConfig
from tests.conftest import _git
from tests.unit.test_pipeline import (
    NEW_LINE,
    OLD_LINE,
    SRC,
    TEST_CODE,
    TEST_FILE,
    ScriptedChecks,
    step_coder,
    step_planner,
    step_reviewer,
    step_tester,
)

TASKS = ".agents/evals/tasks.yaml"


def make_history(
    repo: Path, *, tasks_yaml: Callable[[str, str], str] | None = None, fix_test: str | None = None
) -> tuple[str, str]:
    """Add a fix commit and a tasks.yaml to ``repo`` (the ``source_repo`` fixture). Returns (base, fix).

    ``fix_test`` replaces the fix commit's own test file (the hidden test grading runs).
    """
    base = _git(repo, "rev-parse", "HEAD").strip()
    src = repo / SRC
    src.write_text(src.read_text().replace(OLD_LINE, NEW_LINE))
    test = repo / TEST_FILE
    test.write_text(fix_test if fix_test is not None else TEST_CODE + "// the fix's own version\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "Fix bookings crossing midnight (#42)")
    fix = _git(repo, "rev-parse", "HEAD").strip()
    render = tasks_yaml or default_tasks
    (repo / TASKS).write_text(render(base, fix))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "eval tasks")
    return base, fix


def default_tasks(base: str, fix: str) -> str:
    return f"""tasks:
  - id: midnight
    title: Bookings crossing midnight fail
    type: bug
    description: |
      Editing a reservation from 23:00 to 01:00 throws 'End must be after start'.
    base: {base}
    fix: {fix}
"""


def happy_script() -> list[Any]:
    """One full pipeline pass: plan, test, code, review (approve)."""
    return [step_planner(), step_tester(), step_coder(), step_reviewer()]


class EvalChecks:
    """A checks factory: the pipeline's checks and the grading checks are scripted separately.

    Grading checks run in a folder named ``grading``; they record the hidden test file they saw.
    """

    def __init__(
        self, pipeline: list[TestReport], grading: list[TestReport], grading_build_ok: bool = True
    ) -> None:
        self.pipeline = pipeline
        self.grading = grading
        self.grading_build_ok = grading_build_ok
        self.seen_hidden: list[str] = []
        self.grading_paths: list[Path] = []

    def __call__(self, workspace: Path, config: RepoConfig, settings: Settings) -> CheckRunner:
        if workspace.name == "grading":
            self.grading_paths.append(workspace)
            hidden = workspace / TEST_FILE
            self.seen_hidden.append(hidden.read_text() if hidden.exists() else "")
            builds = [] if self.grading_build_ok else [CommandCheck(name="build", ok=False, output="CS1002")]
            return ScriptedChecks(tests=[self.grading.pop(0)] if self.grading else [], builds=builds)
        return _Shared(self.pipeline)


class _Shared(ScriptedChecks):
    """Pipeline checks drawing from one shared list, across the several runners one run creates."""

    def __init__(self, reports: list[TestReport]) -> None:
        super().__init__(tests=[])
        self._shared = reports

    async def tests(self) -> TestReport:
        self.calls.append("tests")
        if not self._shared:
            raise AssertionError("no scripted pipeline test report left")
        return self._shared.pop(0)
