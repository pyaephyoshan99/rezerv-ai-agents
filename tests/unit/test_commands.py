from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

from rezerv_agents.commands import (
    CommandNotAllowedError,
    CommandRunner,
    check_allowed,
    summarize_dotnet_test,
    trim_output,
)
from rezerv_agents.config import CommandSettings

FIXTURES = Path(__file__).parent.parent / "fixtures" / "command-output"
PY = sys.executable

DOTNET_ALLOWED = [["dotnet", "build"], ["dotnet", "test"], ["dotnet", "format", "--verify-no-changes"]]


@pytest.fixture
def ws(tmp_path: Path) -> Path:
    root = tmp_path / "ws"
    (root / "src").mkdir(parents=True)
    return root


def runner(ws: Path, allowed: list[list[str]], **kwargs: object) -> CommandRunner:
    settings = CommandSettings(**kwargs)  # type: ignore[arg-type]
    return CommandRunner(workspace=ws, allowed=allowed, settings=settings, host_env={"PATH": "/usr/bin:/bin"})


# ---------------------------------------------------------------- allowlist refusals


@pytest.mark.parametrize(
    "argv",
    [
        ["rm", "-rf", "/"],
        ["bash", "-c", "dotnet test"],
        ["sh", "-c", "echo hi"],
        ["dotnet"],  # shorter than every prefix
        ["dotnet", "testx"],  # lookalike token
        ["dotnet", "Test"],  # case matters
        ["dotnet", "format"],  # prefix requires --verify-no-changes
        ["dotnet", "nuget", "push", "x.nupkg"],
        ["/usr/bin/dotnet", "test"],  # different argv[0]
        ["curl", "https://example.com"],
        ["git", "push"],
    ],
)
def test_non_allowlisted_commands_are_refused(ws: Path, argv: list[str]) -> None:
    with pytest.raises(CommandNotAllowedError):
        check_allowed(argv, DOTNET_ALLOWED, ws)


@pytest.mark.parametrize("argv", [[], [""], ["dotnet", "test\x00"]])
def test_malformed_argv_is_refused(ws: Path, argv: list[str]) -> None:
    with pytest.raises(CommandNotAllowedError):
        check_allowed(argv, DOTNET_ALLOWED, ws)


def test_empty_allowlist_prefix_allows_nothing(ws: Path) -> None:
    with pytest.raises(CommandNotAllowedError):
        check_allowed(["anything"], [[]], ws)


@pytest.mark.parametrize(
    "argv",
    [
        ["dotnet", "test", "/etc/passwd"],
        ["dotnet", "test", "../other-repo/Other.sln"],
        ["dotnet", "build", "--output=/tmp/out"],
        ["dotnet", "build", "-o", "../../out"],
        ["dotnet", "build", "-p:OutDir=/tmp/x/"],
    ],
)
def test_path_arguments_outside_workspace_are_refused(ws: Path, argv: list[str]) -> None:
    (ws.parent / "other-repo").mkdir(exist_ok=True)
    with pytest.raises(CommandNotAllowedError, match="outside the workspace"):
        check_allowed(argv, DOTNET_ALLOWED, ws)


@pytest.mark.parametrize(
    "argv",
    [
        ["dotnet", "test"],
        ["dotnet", "test", "--nologo", "--filter", "FullyQualifiedName~MidnightTests"],
        ["dotnet", "test", "tests/Rezerv.Sample.Tests/Rezerv.Sample.Tests.csproj"],
        ["dotnet", "build", "-c", "Release", "-p:TreatWarningsAsErrors=true"],
        ["dotnet", "format", "--verify-no-changes", "./Rezerv.Sample.sln"],
    ],
)
def test_allowed_commands_pass(ws: Path, argv: list[str]) -> None:
    check_allowed(argv, DOTNET_ALLOWED, ws)


async def test_refused_command_never_starts(ws: Path, tmp_path: Path) -> None:
    marker = tmp_path / "ran"
    r = runner(ws, [[PY, "-c", "print('ok')"]])
    with pytest.raises(CommandNotAllowedError):
        await r.run([PY, "-c", f"open({str(marker)!r}, 'w')"])
    assert not marker.exists()


# ---------------------------------------------------------------- execution


async def test_runs_in_workspace_and_captures_output(ws: Path) -> None:
    r = runner(ws, [[PY, "-c"]])
    result = await r.run([PY, "-c", "import os, sys; print(os.getcwd()); print('err', file=sys.stderr)"])
    assert result.ok
    assert result.exit_code == 0
    assert "err" in result.output
    # the absolute workspace path is shortened to "." to save tokens
    assert "." in result.output.splitlines()


async def test_shell_metacharacters_are_not_interpreted(ws: Path) -> None:
    r = runner(ws, [[PY, "-c", "import sys; print(sys.argv[1:])"]])
    payload = "; touch pwned && echo $(id) | cat > pwned2 `whoami` *"
    result = await r.run([PY, "-c", "import sys; print(sys.argv[1:])", payload])
    assert result.ok
    assert not (ws / "pwned").exists()
    assert not (ws / "pwned2").exists()
    assert "$(id)" in result.output
    assert "`whoami` *" in result.output


async def test_nonzero_exit_code_is_reported(ws: Path) -> None:
    r = runner(ws, [[PY, "-c"]])
    result = await r.run([PY, "-c", "import sys; print('boom'); sys.exit(3)"])
    assert not result.ok
    assert result.exit_code == 3
    assert "boom" in result.output


async def test_timeout_kills_process_group(ws: Path, tmp_path: Path) -> None:
    marker = tmp_path / "grandchild-survived"
    # The child spawns a grandchild that would write a marker after 2 s; both must be killed.
    grandchild = f"import time; time.sleep(2); open({str(marker)!r}, 'w')"
    script = (
        "import subprocess, sys, time;"
        f"subprocess.Popen([sys.executable, '-c', {grandchild!r}]);"
        "print('started', flush=True); time.sleep(60)"
    )
    r = runner(ws, [[PY, "-c", script]])
    started = time.monotonic()
    result = await r.run([PY, "-c", script], timeout_s=0.5)
    assert time.monotonic() - started < 10
    assert result.timed_out
    assert result.exit_code is None
    assert not result.ok
    assert "timed out" in result.output
    assert "started" in result.output
    time.sleep(2.5)
    assert not marker.exists()


async def test_default_timeout_comes_from_settings(ws: Path) -> None:
    r = runner(ws, [[PY, "-c"]], timeout_seconds=1)
    result = await r.run([PY, "-c", "import time; time.sleep(30)"])
    assert result.timed_out


async def test_secrets_in_host_env_are_not_passed_to_child(ws: Path) -> None:
    host_env = {
        "PATH": "/usr/bin:/bin",
        "HOME": "/home/agent",
        "ANTHROPIC_API_KEY": "sk-ant-should-not-leak",
        "GITHUB_TOKEN": "ghp_should_not_leak",
        "AWS_SECRET_ACCESS_KEY": "nope",
    }
    r = CommandRunner(workspace=ws, allowed=[[PY, "-c"]], settings=CommandSettings(), host_env=host_env)
    result = await r.run([PY, "-c", "import os; print(sorted(os.environ))"])
    assert "ANTHROPIC_API_KEY" not in result.output
    assert "GITHUB_TOKEN" not in result.output
    assert "AWS_SECRET_ACCESS_KEY" not in result.output
    assert "HOME" in result.output
    assert "DOTNET_CLI_TELEMETRY_OPTOUT" in result.output


def test_tilde_is_not_expanded(ws: Path) -> None:
    # No shell, so "~" is a literal (relative) name inside the workspace, not the home directory.
    check_allowed(["dotnet", "test", "~/x"], DOTNET_ALLOWED, ws)


def test_child_env_only_contains_allowlisted_and_forced_vars(ws: Path) -> None:
    r = CommandRunner(
        workspace=ws,
        allowed=[],
        settings=CommandSettings(env_allowlist=("PATH",)),
        host_env={"PATH": "/bin", "HOME": "/h", "SECRET": "x"},
    )
    env = r.child_env()
    assert env["PATH"] == "/bin"
    assert "HOME" not in env
    assert "SECRET" not in env
    assert env["DOTNET_NOLOGO"] == "1"


async def test_stdin_is_closed(ws: Path) -> None:
    r = runner(ws, [[PY, "-c"]])
    result = await r.run([PY, "-c", "import sys; print(repr(sys.stdin.read()))"], timeout_s=10)
    assert result.ok
    assert "''" in result.output


async def test_huge_output_is_trimmed_to_cap(ws: Path) -> None:
    r = runner(ws, [[PY, "-c"]], output_cap_bytes=4_000)
    script = (
        "print('HEAD-MARKER');"
        "[print(f'line {i} ' + 'x' * 80) for i in range(50000)];"
        "print('error CS1234: the important one');"
        "[print(f'more {i}') for i in range(2000)];"
        "print('TAIL-MARKER')"
    )
    result = await r.run([PY, "-c", script])
    assert result.truncated
    assert len(result.output.encode()) <= 4_500
    assert "HEAD-MARKER" in result.output
    assert "TAIL-MARKER" in result.output
    assert "error CS1234: the important one" in result.output


# ---------------------------------------------------------------- trimming


def test_short_output_is_untouched() -> None:
    assert trim_output("hello\nworld", 1000) == ("hello\nworld", False)


def test_trim_keeps_head_tail_and_middle_errors() -> None:
    lines = ["start"] + [f"noise {i}" for i in range(5000)] + ["Unhandled exception: boom"]
    lines += [f"noise2 {i}" for i in range(5000)] + ["end"]
    text, truncated = trim_output("\n".join(lines), 2_000)
    assert truncated
    assert text.startswith("start")
    assert text.endswith("end")
    assert "Unhandled exception: boom" in text
    assert "bytes omitted" in text
    assert len(text.encode()) <= 2_300


def test_trim_handles_multibyte_characters() -> None:
    text, truncated = trim_output("é" * 10_000, 1_000)
    assert truncated
    text.encode("utf-8")  # still valid text


# ---------------------------------------------------------------- dotnet test summaries (recorded output)


def test_summarize_recorded_failures() -> None:
    raw = (FIXTURES / "dotnet-test-failures.txt").read_text()
    summary = summarize_dotnet_test(raw)
    assert summary is not None
    assert (summary.total, summary.passed, summary.failed, summary.skipped) == (6, 4, 2, 0)
    assert summary.failing_test_names == [
        "Rezerv.Sample.Tests.Reservations.MidnightTests.Booking_crossing_midnight_is_accepted",
        "Rezerv.Sample.Tests.Reservations.MidnightTests.Duration_of_two_hour_booking_is_two_hours",
    ]
    first, second = summary.failures
    assert first.message == "System.ArgumentException : End must be after start. (Parameter 'end')"
    assert len(first.stack) == 3
    assert "ReservationWindow..ctor" in first.stack[0]
    assert "Expected: 02:00:00" in second.message
    assert "Actual:   01:00:00" in second.message
    assert summary.build_errors == []

    rendered = summary.render()
    assert "Restored" not in rendered  # build noise removed
    assert "failed 2" in rendered
    assert len(rendered) < len(raw)


def test_summarize_recorded_build_error() -> None:
    raw = (FIXTURES / "dotnet-test-build-error.txt").read_text()
    summary = summarize_dotnet_test(raw)
    assert summary is not None
    assert summary.total == 0
    assert len(summary.build_errors) == 1
    assert "error CS0029" in summary.build_errors[0]
    assert summary.render().startswith("BUILD FAILED (1 errors):")


def test_summarize_sums_multiple_test_projects() -> None:
    tail = "Duration: 1 ms - X.Tests.dll (net8.0)"
    raw = (
        f"Passed!  - Failed:     0, Passed:     4, Skipped:     1, Total:     5, {tail}\n"
        f"Passed!  - Failed:     0, Passed:     3, Skipped:     0, Total:     3, {tail}\n"
    )
    summary = summarize_dotnet_test(raw)
    assert summary is not None
    assert (summary.total, summary.passed, summary.skipped, summary.failed) == (8, 7, 1, 0)


def test_summarize_returns_none_for_unrelated_output() -> None:
    assert summarize_dotnet_test("Build succeeded.\n    0 Warning(s)\n") is None


async def test_test_kind_returns_summary_instead_of_raw_output(ws: Path) -> None:
    raw_file = FIXTURES / "dotnet-test-failures.txt"
    script = f"import sys; print(open({str(raw_file)!r}).read()); sys.exit(1)"
    r = runner(ws, [[PY, "-c", script]])
    result = await r.run([PY, "-c", script], kind="test")
    assert result.test_summary is not None
    assert result.test_summary.failed == 2
    assert result.output.startswith("Tests: total 6")
    assert "Determining projects to restore" not in result.output
