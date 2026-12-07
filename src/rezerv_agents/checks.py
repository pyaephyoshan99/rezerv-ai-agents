"""Ground-truth checks run by the service, not by agents (BUILD_SPEC.md section 7.4).

Two layers:
- ``RepoCheckRunner`` runs the target repo's configured ``build`` / ``test`` / ``static_checks`` commands
  through the safe ``CommandRunner``. Test runs add a TRX logger so every test case's outcome is known exactly
  (``dotnet test`` only; other ecosystems arrive with the frontend milestone).
- Pure verdict functions (``baseline_verdict``, ``fail_first_verdict``, ``pass_verdict``,
  ``guard_changed_paths``) decide what the results mean. They are synchronous and unit-tested on their own.

Fail-first rule for compile errors (approved for M3): for **bugs** the new tests must compile against the
existing code and fail at run time. For **features/chores** a build failure counts as "the new tests fail"
only if every compile error is in a file the Tester wrote.
"""

from __future__ import annotations

import re
import shutil
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from rezerv_agents.commands import CommandResult, CommandRunner, trim_output
from rezerv_agents.config import CommandSettings
from rezerv_agents.domain.repo_config import RepoConfig
from rezerv_agents.domain.results import TestAdded
from rezerv_agents.domain.task import TaskType
from rezerv_agents.policy import PolicyViolation, WritePolicy, matches_deny

RESULTS_DIR = ".rezerv-results"
FEEDBACK_CAP_BYTES = 12_000
_MAX_STACK_LINES = 4
_TRX_NS = {"t": "http://microsoft.com/schemas/VisualStudio/TeamTest/2010"}
_FAILED_OUTCOMES = frozenset({"Failed", "Error", "Timeout", "Aborted"})

# ./tests/X/Y.cs(16,59): error CS0117: 'ReservationWindow' does not contain ... [./tests/X/X.csproj]
_BUILD_ERROR = re.compile(
    r"^(?P<path>[^\s(][^(]*?)\((?P<line>\d+),(?P<col>\d+)\):\s+error\s+(?P<code>[A-Z]+\d+):\s+"
    r"(?P<message>.*?)(?:\s+\[[^\]]*\])?\s*$"
)


# --------------------------------------------------------------------------------------------------
# Result types
# --------------------------------------------------------------------------------------------------


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True)


class BuildError(_Frozen):
    path: str | None  # workspace-relative when the compiler reported a file
    line: int | None
    code: str
    message: str


class TestCaseResult(_Frozen):
    __test__ = False

    name: str  # fully qualified, e.g. Ns.Class.Method or Ns.Class.Method(x: 1) for theory cases
    outcome: Literal["passed", "failed", "skipped"]
    message: str = ""


class TestReport(_Frozen):
    __test__ = False

    ok: bool  # every test command exited 0
    timed_out: bool = False
    build_errors: list[BuildError] = Field(default_factory=list)
    results: list[TestCaseResult] = Field(default_factory=list)
    output: str = ""  # trimmed summary for agents and humans

    @property
    def failed(self) -> list[TestCaseResult]:
        return [r for r in self.results if r.outcome == "failed"]

    def counts(self) -> str:
        n = {o: sum(r.outcome == o for r in self.results) for o in ("passed", "failed", "skipped")}
        return (
            f"{len(self.results)} tests: {n['passed']} passed, {n['failed']} failed, {n['skipped']} skipped"
        )


class CommandCheck(_Frozen):
    """Outcome of build or static-check commands (stops at the first failing command)."""

    name: Literal["build", "static_checks"]
    ok: bool
    output: str = ""


class CheckRunner(Protocol):
    async def build(self) -> CommandCheck: ...
    async def tests(self) -> TestReport: ...
    async def static_checks(self) -> CommandCheck: ...


# --------------------------------------------------------------------------------------------------
# Parsing
# --------------------------------------------------------------------------------------------------


def parse_build_errors(lines: Iterable[str]) -> list[BuildError]:
    errors: dict[tuple[str | None, int | None, str, str], None] = {}
    for raw in lines:
        m = _BUILD_ERROR.match(raw.strip())
        if m is None:
            if " error " in raw:
                errors[(None, None, "", raw.strip())] = None
            continue
        path = m.group("path").strip().replace("\\", "/")
        path = path.removeprefix("./")
        errors[(path, int(m.group("line")), m.group("code"), m.group("message"))] = None
    return [BuildError(path=p, line=ln, code=c, message=msg) for (p, ln, c, msg) in errors]


def parse_trx(xml_text: str, *, workspace: Path | None = None) -> list[TestCaseResult]:
    """Per-case results from a TRX file. Absolute workspace paths in messages become ``.``."""
    root = ET.fromstring(xml_text)  # noqa: S314 - local, logger-generated file
    results: list[TestCaseResult] = []
    for node in root.iterfind(".//t:Results/t:UnitTestResult", _TRX_NS):
        name = node.get("testName", "")
        raw_outcome = node.get("outcome", "")
        if raw_outcome == "Passed":
            outcome: Literal["passed", "failed", "skipped"] = "passed"
        elif raw_outcome in _FAILED_OUTCOMES:
            outcome = "failed"
        else:
            outcome = "skipped"
        message = ""
        if outcome == "failed":
            msg = node.findtext("t:Output/t:ErrorInfo/t:Message", default="", namespaces=_TRX_NS)
            stack = node.findtext("t:Output/t:ErrorInfo/t:StackTrace", default="", namespaces=_TRX_NS)
            stack_lines = [s.strip() for s in stack.splitlines() if s.strip()][:_MAX_STACK_LINES]
            message = "\n".join([msg.strip(), *stack_lines]).strip()
            if workspace is not None:
                message = message.replace(str(workspace), ".")
        results.append(TestCaseResult(name=name, outcome=outcome, message=message))
    return results


def base_test_name(name: str) -> str:
    """``Ns.Class.Method(x: 1)`` -> ``Ns.Class.Method``."""
    return name.split("(", 1)[0].strip()


def name_matches(reported: str, result_name: str) -> bool:
    """A Tester-reported name (method or qualified name) matches a result's fully qualified name."""
    rep = base_test_name(reported)
    full = base_test_name(result_name)
    return bool(rep) and (full == rep or full.endswith("." + rep))


# --------------------------------------------------------------------------------------------------
# Runner
# --------------------------------------------------------------------------------------------------


class RepoCheckRunner:
    """Runs the repo's configured commands in a workspace (service-side, never exposed to agents)."""

    def __init__(
        self,
        *,
        workspace: Path,
        repo_config: RepoConfig,
        command_settings: CommandSettings,
        host_env: Mapping[str, str] | None = None,
    ) -> None:
        self._workspace = workspace.resolve()
        self._config = repo_config
        self._settings = command_settings
        self._host_env = host_env

    def _runner(self, allowed: Sequence[Sequence[str]]) -> CommandRunner:
        return CommandRunner(
            workspace=self._workspace, allowed=allowed, settings=self._settings, host_env=self._host_env
        )

    async def _run_all(self, name: Literal["build", "static_checks"], argvs: list[list[str]]) -> CommandCheck:
        runner = self._runner(argvs)
        outputs: list[str] = []
        for argv in argvs:
            result = await runner.run(argv)
            outputs.append(f"$ {' '.join(argv)}\n{_describe(result)}")
            if not result.ok:
                return CommandCheck(name=name, ok=False, output="\n\n".join(outputs))
        return CommandCheck(name=name, ok=True, output="\n\n".join(outputs))

    async def build(self) -> CommandCheck:
        return await self._run_all("build", self._config.build)

    async def static_checks(self) -> CommandCheck:
        return await self._run_all("static_checks", self._config.static_checks)

    async def tests(self) -> TestReport:
        token = uuid.uuid4().hex[:12]
        results_dir = self._workspace / RESULTS_DIR / token
        argvs = [
            [
                *argv,
                "--logger",
                f"trx;LogFileName=run{i}.trx",
                "--results-directory",
                f"{RESULTS_DIR}/{token}",
            ]
            for i, argv in enumerate(self._config.test)
        ]
        runner = self._runner(argvs)
        ok = True
        timed_out = False
        build_lines: list[str] = []
        results: list[TestCaseResult] = []
        outputs: list[str] = []
        try:
            for i, argv in enumerate(argvs):
                result = await runner.run(argv, kind="test")
                ok = ok and result.ok
                timed_out = timed_out or result.timed_out
                if result.test_summary is not None:
                    build_lines.extend(result.test_summary.build_errors)
                outputs.append(result.output)
                trx = results_dir / f"run{i}.trx"
                if trx.is_file():
                    results.extend(parse_trx(trx.read_text(encoding="utf-8-sig"), workspace=self._workspace))
        finally:
            shutil.rmtree(self._workspace / RESULTS_DIR, ignore_errors=True)
        output, _ = trim_output("\n\n".join(o for o in outputs if o), FEEDBACK_CAP_BYTES)
        return TestReport(
            ok=ok,
            timed_out=timed_out,
            build_errors=parse_build_errors(build_lines),
            results=results,
            output=output,
        )


def _describe(result: CommandResult) -> str:
    status = "timed out" if result.timed_out else f"exit code {result.exit_code}"
    return f"[{status}]\n{result.output}".rstrip()


# --------------------------------------------------------------------------------------------------
# Verdicts (pure)
# --------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Verdict:
    ok: bool
    reason: str = ""
    feedback: str = ""  # what the next agent is told (failure details only)
    signature: str | None = None  # for early stop: same failing tests + same first error line


def _clip(text: str) -> str:
    return trim_output(text, FEEDBACK_CAP_BYTES)[0]


def render_build_errors(errors: Sequence[BuildError]) -> str:
    return "\n".join(
        f"{e.path}({e.line}): error {e.code}: {e.message}" if e.path else e.message for e in errors
    )


def render_failures(results: Sequence[TestCaseResult]) -> str:
    blocks = []
    for r in results:
        body = "\n".join(f"    {line}" for line in r.message.splitlines())
        blocks.append(f"FAILED {r.name}\n{body}".rstrip())
    return "\n".join(blocks)


def _first_line(text: str) -> str:
    return next((ln.strip() for ln in text.splitlines() if ln.strip()), "")


def _test_signature(failed: Sequence[TestCaseResult]) -> str:
    names = ",".join(sorted(base_test_name(r.name) for r in failed))
    first = _first_line(failed[0].message) if failed else ""
    return f"tests:{names}|{first}"


def _build_signature(errors: Sequence[BuildError], output: str = "") -> str:
    if errors:
        e = errors[0]
        return f"build:{e.path}:{e.code}:{e.message}"
    return f"build:{_first_line(output)}"


def baseline_verdict(build: CommandCheck, report: TestReport) -> Verdict:
    """Before any agent works: the base branch must build and its tests must pass."""
    if not build.ok:
        return Verdict(False, "the base branch does not build", _clip(build.output))
    if report.timed_out:
        return Verdict(False, "the base branch test run timed out", report.output)
    if report.build_errors:
        return Verdict(
            False, "the base branch tests do not compile", render_build_errors(report.build_errors)
        )
    if report.failed:
        return Verdict(False, "tests already fail on the base branch", _clip(render_failures(report.failed)))
    if not report.ok:
        return Verdict(False, "the base branch test command failed", report.output)
    return Verdict(True)


def new_results(report: TestReport, baseline: TestReport) -> list[TestCaseResult]:
    known = {r.name for r in baseline.results}
    return [r for r in report.results if r.name not in known]


def fail_first_verdict(
    *,
    report: TestReport,
    baseline: TestReport,
    tests_added: Sequence[TestAdded],
    task_type: TaskType,
    tester_paths: Iterable[str],
) -> Verdict:
    """Check 2: run after the Tester and before any source change. Every new test must fail."""
    if report.timed_out:
        return Verdict(False, "the test run timed out", report.output)
    if report.build_errors:
        errors = render_build_errors(report.build_errors)
        if task_type == "bug":
            return Verdict(
                False,
                "the new tests do not compile against the existing code; a bug reproduction must compile "
                "and fail when it runs",
                errors,
            )
        written = set(tester_paths)
        outside = [e for e in report.build_errors if e.path is None or e.path not in written]
        if outside:
            return Verdict(
                False,
                "build errors outside the test files you wrote",
                render_build_errors(outside),
            )
        return Verdict(True, "the new tests fail to compile only in the Tester's files (feature: accepted)")
    if not report.results:
        return Verdict(False, "the test run produced no test results", report.output)

    new = new_results(report, baseline)
    if not new:
        return Verdict(False, "no new tests were found in the test run")
    problems: list[str] = []
    passing = [r.name for r in new if r.outcome == "passed"]
    if passing:
        problems.append(
            "test does not reproduce the requirement/bug: these new tests pass before any source change: "
            + ", ".join(passing)
        )
    skipped = [r.name for r in new if r.outcome == "skipped"]
    if skipped:
        problems.append("these new tests were skipped: " + ", ".join(skipped))
    missing = [t.name for t in tests_added if not any(name_matches(t.name, r.name) for r in new)]
    if missing:
        problems.append("reported tests not found among the new tests that ran: " + ", ".join(missing))
    if problems:
        return Verdict(False, "; ".join(problems), "\n".join(problems))
    return Verdict(True, f"{len(new)} new test case(s), all failing before the change")


def pass_verdict(
    *,
    build: CommandCheck,
    report: TestReport | None,
    tests_added: Sequence[TestAdded],
    static: CommandCheck | None,
) -> Verdict:
    """Checks 1, 3 and 4 after the Coder: build, the full test suite (new tests included), static checks."""
    if not build.ok:
        errors = parse_build_errors(build.output.splitlines())
        return Verdict(False, "the build failed", _clip(build.output), _build_signature(errors, build.output))
    if report is None:
        raise ValueError("a test report is required when the build passed")
    if report.timed_out:
        return Verdict(False, "the test run timed out", report.output, "timeout")
    if report.build_errors:
        return Verdict(
            False,
            "the tests do not compile",
            render_build_errors(report.build_errors),
            _build_signature(report.build_errors),
        )
    if report.failed:
        return Verdict(
            False,
            f"{len(report.failed)} test case(s) fail",
            _clip(render_failures(report.failed)),
            _test_signature(report.failed),
        )
    missing = [
        t.name
        for t in tests_added
        if not any(name_matches(t.name, r.name) and r.outcome == "passed" for r in report.results)
    ]
    if missing:
        text = "these new tests did not run and pass: " + ", ".join(missing)
        return Verdict(False, text, text, f"missing:{','.join(sorted(missing))}")
    if not report.ok:
        return Verdict(False, "the test command failed", report.output, f"tests:{_first_line(report.output)}")
    if static is not None and not static.ok:
        return Verdict(
            False, "static checks failed", _clip(static.output), f"static:{_first_line(static.output)}"
        )
    return Verdict(True, report.counts())


def guard_changed_paths(
    paths: Iterable[str], policy: WritePolicy, manual_only: Sequence[str] = ()
) -> list[str]:
    """Defence in depth after a writing stage: every changed path must be writable by that role."""
    problems: list[str] = []
    for path in paths:
        try:
            policy.check_write(path)
        except PolicyViolation as exc:
            problems.append(f"{path}: {exc}")
            continue
        pattern = matches_deny(path, manual_only)
        if pattern is not None:
            problems.append(f"{path}: touches a manual-only path ({pattern})")
    return problems
