"""Ground-truth check parsing and verdicts (BUILD_SPEC.md section 7.4). No dotnet needed."""

from __future__ import annotations

from pathlib import Path

import pytest

from rezerv_agents.checks import (
    BuildError,
    CommandCheck,
    TestCaseResult,
    TestReport,
    baseline_verdict,
    fail_first_verdict,
    guard_changed_paths,
    name_matches,
    new_results,
    parse_build_errors,
    parse_trx,
    pass_verdict,
)
from rezerv_agents.config import AgentRole
from rezerv_agents.domain.repo_config import RepoConfig
from rezerv_agents.domain.results import TestAdded
from rezerv_agents.policy import build_write_policy

TRX = Path(__file__).parents[1] / "fixtures" / "trx" / "failing.trx"
NS = "Rezerv.Sample.Tests.Reservations"
OK_BUILD = CommandCheck(name="build", ok=True)
OK_STATIC = CommandCheck(name="static_checks", ok=True)


def case(name: str, outcome: str = "passed", message: str = "") -> TestCaseResult:
    return TestCaseResult(name=f"{NS}.{name}", outcome=outcome, message=message)  # type: ignore[arg-type]


BASELINE = TestReport(
    ok=True,
    results=[case("ReservationWindowTests.Overlapping_windows_overlap"), case("ReservationWindowTests.Dur")],
)
ADDED = [TestAdded(path="tests/T/MidnightTests.cs", name="Crossing_midnight_is_accepted", covers=["AC1"])]


# ---------------------------------------------------------------- parsing


def test_parse_real_trx() -> None:
    results = parse_trx(TRX.read_text(encoding="utf-8-sig"), workspace=Path("/work/R-0001"))
    assert len(results) == 7
    failed = [r for r in results if r.outcome == "failed"]
    assert [r.name for r in failed] == [f"{NS}.MidnightTests.Crossing_midnight_is_accepted"]
    assert failed[0].message.startswith("System.ArgumentException : End must be after start.")
    assert "/work/R-0001" not in failed[0].message  # workspace path replaced with "."
    assert "./src/Rezerv.Sample/Reservations/ReservationWindow.cs:line 12" in failed[0].message
    theory = [r.name for r in results if "Theory_case" in r.name]
    assert sorted(theory) == [
        f"{NS}.MidnightTests.Theory_case(x: 1)",
        f"{NS}.MidnightTests.Theory_case(x: 2)",
    ]


def test_parse_trx_maps_outcomes() -> None:
    xml = (
        '<TestRun xmlns="http://microsoft.com/schemas/VisualStudio/TeamTest/2010"><Results>'
        '<UnitTestResult testName="A" outcome="Passed"/>'
        '<UnitTestResult testName="B" outcome="Timeout"/>'
        '<UnitTestResult testName="C" outcome="NotExecuted"/>'
        "</Results></TestRun>"
    )
    assert [(r.name, r.outcome) for r in parse_trx(xml)] == [
        ("A", "passed"),
        ("B", "failed"),
        ("C", "skipped"),
    ]


def test_parse_build_errors() -> None:
    lines = [
        "./tests/Rezerv.Sample.Tests/Reservations/MidnightTests.cs(16,59): error CS0117: 'ReservationWindow' "
        "does not contain a definition for 'DoesNotExist' "
        "[./tests/Rezerv.Sample.Tests/Rezerv.Sample.Tests.csproj]",
        "./tests/Rezerv.Sample.Tests/Reservations/MidnightTests.cs(16,59): error CS0117: 'ReservationWindow' "
        "does not contain a definition for 'DoesNotExist' "
        "[./tests/Rezerv.Sample.Tests/Rezerv.Sample.Tests.csproj]",
        "CSC : error CS2001: Source file could not be found",
        "Build succeeded.",
    ]
    errors = parse_build_errors(lines)
    assert errors[0] == BuildError(
        path="tests/Rezerv.Sample.Tests/Reservations/MidnightTests.cs",
        line=16,
        code="CS0117",
        message="'ReservationWindow' does not contain a definition for 'DoesNotExist'",
    )
    assert len(errors) == 2  # duplicate collapsed
    assert errors[1].path is None


@pytest.mark.parametrize(
    ("reported", "full", "expected"),
    [
        ("Crossing_midnight", f"{NS}.MidnightTests.Crossing_midnight", True),
        ("MidnightTests.Crossing_midnight", f"{NS}.MidnightTests.Crossing_midnight", True),
        (f"{NS}.MidnightTests.Crossing_midnight", f"{NS}.MidnightTests.Crossing_midnight", True),
        ("Theory_case", f"{NS}.MidnightTests.Theory_case(x: 1)", True),
        ("midnight", f"{NS}.MidnightTests.Crossing_midnight", False),
        ("Crossing", f"{NS}.MidnightTests.Crossing_midnight", False),
        ("", f"{NS}.X", False),
    ],
)
def test_name_matches(reported: str, full: str, expected: bool) -> None:
    assert name_matches(reported, full) is expected


# ---------------------------------------------------------------- baseline


def test_baseline_green() -> None:
    assert baseline_verdict(OK_BUILD, BASELINE).ok


@pytest.mark.parametrize(
    ("build", "report", "reason"),
    [
        (CommandCheck(name="build", ok=False, output="boom"), TestReport(ok=False), "does not build"),
        (OK_BUILD, TestReport(ok=False, results=[case("X.Y", "failed", "nope")]), "already fail"),
        (OK_BUILD, TestReport(ok=False, timed_out=True), "timed out"),
    ],
)
def test_baseline_not_green(build: CommandCheck, report: TestReport, reason: str) -> None:
    verdict = baseline_verdict(build, report)
    assert not verdict.ok
    assert reason in verdict.reason


# ---------------------------------------------------------------- fail-first


def after_tester(*new: TestCaseResult, build_errors: list[BuildError] | None = None) -> TestReport:
    return TestReport(ok=False, results=[*BASELINE.results, *new], build_errors=build_errors or [])


def test_fail_first_accepts_failing_new_tests() -> None:
    report = after_tester(case("MidnightTests.Crossing_midnight_is_accepted", "failed", "ArgumentException"))
    verdict = fail_first_verdict(
        report=report, baseline=BASELINE, tests_added=ADDED, task_type="bug", tester_paths=[]
    )
    assert verdict.ok, verdict.reason


def test_fail_first_rejects_a_passing_new_test() -> None:
    """Spec M3 done-when: the fail-first check rejects a passing test."""
    report = after_tester(
        case("MidnightTests.Crossing_midnight_is_accepted", "failed"),
        case("MidnightTests.Same_day_still_works", "passed"),
    )
    verdict = fail_first_verdict(
        report=report, baseline=BASELINE, tests_added=ADDED, task_type="bug", tester_paths=[]
    )
    assert not verdict.ok
    assert "does not reproduce the requirement/bug" in verdict.reason
    assert "Same_day_still_works" in verdict.feedback


def test_fail_first_rejects_a_passing_theory_case() -> None:
    report = after_tester(
        case("MidnightTests.Crossing_midnight_is_accepted(h: 23)", "failed"),
        case("MidnightTests.Crossing_midnight_is_accepted(h: 12)", "passed"),
    )
    verdict = fail_first_verdict(
        report=report, baseline=BASELINE, tests_added=ADDED, task_type="feature", tester_paths=[]
    )
    assert not verdict.ok


def test_fail_first_rejects_unreported_and_missing_tests() -> None:
    verdict = fail_first_verdict(
        report=after_tester(case("MidnightTests.Something_else", "failed")),
        baseline=BASELINE,
        tests_added=ADDED,
        task_type="bug",
        tester_paths=[],
    )
    assert not verdict.ok
    assert "Crossing_midnight_is_accepted" in verdict.reason


def test_fail_first_rejects_no_new_tests() -> None:
    verdict = fail_first_verdict(
        report=after_tester(), baseline=BASELINE, tests_added=ADDED, task_type="bug", tester_paths=[]
    )
    assert not verdict.ok
    assert "no new tests" in verdict.reason


def test_fail_first_ignores_existing_tests_outcomes() -> None:
    report = after_tester(case("MidnightTests.Crossing_midnight_is_accepted", "failed"))
    assert [r.name for r in new_results(report, BASELINE)] == [
        f"{NS}.MidnightTests.Crossing_midnight_is_accepted"
    ]


ERR_IN_TEST = BuildError(path="tests/T/MidnightTests.cs", line=3, code="CS0117", message="no Foo")
ERR_IN_SRC = BuildError(path="src/App/Booking.cs", line=9, code="CS1002", message="; expected")


def test_compile_error_is_rejected_for_bugs() -> None:
    verdict = fail_first_verdict(
        report=after_tester(build_errors=[ERR_IN_TEST]),
        baseline=BASELINE,
        tests_added=ADDED,
        task_type="bug",
        tester_paths=["tests/T/MidnightTests.cs"],
    )
    assert not verdict.ok
    assert "must compile" in verdict.reason


def test_compile_error_in_tester_files_is_accepted_for_features() -> None:
    verdict = fail_first_verdict(
        report=after_tester(build_errors=[ERR_IN_TEST]),
        baseline=BASELINE,
        tests_added=ADDED,
        task_type="feature",
        tester_paths=["tests/T/MidnightTests.cs"],
    )
    assert verdict.ok


@pytest.mark.parametrize(
    "errors",
    [
        [ERR_IN_TEST, ERR_IN_SRC],
        [BuildError(path=None, line=None, code="", message="error MSB1009: Project file does not exist")],
    ],
)
def test_compile_error_outside_tester_files_is_rejected_for_features(errors: list[BuildError]) -> None:
    verdict = fail_first_verdict(
        report=after_tester(build_errors=errors),
        baseline=BASELINE,
        tests_added=ADDED,
        task_type="feature",
        tester_paths=["tests/T/MidnightTests.cs"],
    )
    assert not verdict.ok
    assert "outside the test files" in verdict.reason


# ---------------------------------------------------------------- pass check


def green_report() -> TestReport:
    return TestReport(
        ok=True, results=[*BASELINE.results, case("MidnightTests.Crossing_midnight_is_accepted")]
    )


def test_pass_check_green() -> None:
    verdict = pass_verdict(build=OK_BUILD, report=green_report(), tests_added=ADDED, static=OK_STATIC)
    assert verdict.ok
    assert verdict.reason == "3 tests: 3 passed, 0 failed, 0 skipped"


def test_pass_check_failing_test_has_signature() -> None:
    report = TestReport(ok=False, results=[case("A.B", "failed", "Expected 2\nActual 1"), case("A.C")])
    verdict = pass_verdict(build=OK_BUILD, report=report, tests_added=[], static=None)
    assert not verdict.ok
    assert verdict.signature == f"tests:{NS}.A.B|Expected 2"
    assert "FAILED" in verdict.feedback


def test_pass_check_same_failure_same_signature_different_message_differs() -> None:
    def sig(message: str) -> str | None:
        report = TestReport(ok=False, results=[case("A.B", "failed", message)])
        return pass_verdict(build=OK_BUILD, report=report, tests_added=[], static=None).signature

    assert sig("Expected 2\nat line 1") == sig("Expected 2\nat line 99")
    assert sig("Expected 2") != sig("Expected 3")


def test_pass_check_build_failure() -> None:
    build = CommandCheck(
        name="build", ok=False, output="./src/A.cs(1,2): error CS1002: ; expected [./A.csproj]"
    )
    verdict = pass_verdict(build=build, report=None, tests_added=ADDED, static=None)
    assert not verdict.ok
    assert verdict.signature == "build:src/A.cs:CS1002:; expected"


def test_pass_check_requires_new_tests_to_have_run() -> None:
    verdict = pass_verdict(build=OK_BUILD, report=BASELINE, tests_added=ADDED, static=OK_STATIC)
    assert not verdict.ok
    assert "did not run" in verdict.reason


def test_pass_check_static_failure() -> None:
    static = CommandCheck(name="static_checks", ok=False, output="error WHITESPACE: Fix whitespace")
    verdict = pass_verdict(build=OK_BUILD, report=green_report(), tests_added=ADDED, static=static)
    assert not verdict.ok
    assert verdict.reason == "static checks failed"


# ---------------------------------------------------------------- changed-path guard


def test_guard_tester_paths(tmp_path: Path) -> None:
    policy = build_write_policy(AgentRole.TESTER, tmp_path, RepoConfig())
    assert guard_changed_paths(["tests/A.Tests/X.cs"], policy) == []
    problems = guard_changed_paths(["src/App/X.cs", ".github/workflows/ci.yml", ".env"], policy)
    assert len(problems) == 3


def test_guard_coder_paths_and_manual_only(tmp_path: Path) -> None:
    cfg = RepoConfig()
    policy = build_write_policy(AgentRole.CODER, tmp_path, cfg)
    assert guard_changed_paths(["src/App/X.cs"], policy, cfg.risk.manual_only) == []
    problems = guard_changed_paths(
        ["tests/A/X.cs", "global.json", "src/Payments/Refund.cs"], policy, cfg.risk.manual_only
    )
    assert len(problems) == 3
    assert "manual-only" in problems[2]
