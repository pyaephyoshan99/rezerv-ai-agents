"""Safe command runner (BUILD_SPEC.md section 7.3).

- Only argv lists that start with an allowlisted prefix run, compared token by token. There is no shell:
  processes start with ``create_subprocess_exec``, so ``;``, ``|``, ``$(...)`` and globs are plain text.
- Arguments that look like paths must resolve inside the workspace.
- Each command has a timeout. On timeout the whole process group is killed.
- The child gets a scrubbed environment: only allowlisted variables are inherited.
- Output is trimmed to a byte cap (head + tail, keeping error lines). Test runs are reduced to failing tests
  plus pass/fail counts.

The service uses the same runner for ground-truth checks (section 7.4) with its own allowlist built from the
repo's ``build``/``test``/``static_checks`` commands.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import signal
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from rezerv_agents.config import CommandSettings
from rezerv_agents.logs import ContextAdapter, get_logger
from rezerv_agents.policy import PolicyViolation, resolve_in_workspace

# Variables every child gets, whatever the host has.
FORCED_ENV: Mapping[str, str] = {
    "DOTNET_CLI_TELEMETRY_OPTOUT": "1",
    "DOTNET_NOLOGO": "1",
    "DOTNET_SKIP_FIRST_TIME_EXPERIENCE": "1",
    "NO_COLOR": "1",
    "GIT_TERMINAL_PROMPT": "0",
}

# Raw output kept in memory while a command runs, before trimming (head and tail each).
_CAPTURE_HALF_BYTES = 1_000_000
_READ_CHUNK = 65_536

_ERROR_LINE = re.compile(r"\b(error|errors|failed|failure|exception|fatal)\b", re.IGNORECASE)


class CommandNotAllowedError(Exception):
    """The argv does not match the allowlist, or an argument points outside the workspace."""


class TestFailure(BaseModel):
    model_config = ConfigDict(frozen=True)
    __test__ = False  # not a pytest test class

    name: str
    message: str
    stack: list[str] = Field(default_factory=list)


class TestRunSummary(BaseModel):
    """Counts and failures parsed from ``dotnet test`` output."""

    model_config = ConfigDict(frozen=True)
    __test__ = False

    passed: int = 0
    failed: int = 0
    skipped: int = 0
    total: int = 0
    failures: list[TestFailure] = Field(default_factory=list)
    build_errors: list[str] = Field(default_factory=list)

    @property
    def failing_test_names(self) -> list[str]:
        return [f.name for f in self.failures]

    def render(self) -> str:
        lines: list[str] = []
        if self.build_errors:
            lines.append(f"BUILD FAILED ({len(self.build_errors)} errors):")
            lines.extend(f"  {e}" for e in self.build_errors)
        if self.total or self.failures:
            lines.append(
                f"Tests: total {self.total}, passed {self.passed}, "
                f"failed {self.failed}, skipped {self.skipped}"
            )
        for failure in self.failures:
            lines.append(f"FAILED {failure.name}")
            lines.extend(f"  {m}" for m in failure.message.splitlines())
            lines.extend(f"    {s}" for s in failure.stack)
        return "\n".join(lines)


class CommandResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    argv: list[str]
    exit_code: int | None  # None when the command timed out
    timed_out: bool
    duration_s: float
    output: str  # trimmed / summarised combined stdout+stderr
    truncated: bool
    test_summary: TestRunSummary | None = None

    @property
    def ok(self) -> bool:
        return not self.timed_out and self.exit_code == 0


# --------------------------------------------------------------------------------------------------
# Allowlist
# --------------------------------------------------------------------------------------------------


def _looks_like_path(arg: str) -> bool:
    return arg.startswith(("/", ".", "~")) or "/" in arg or "\\" in arg


def check_allowed(argv: Sequence[str], allowed: Sequence[Sequence[str]], workspace: Path) -> None:
    """Raise ``CommandNotAllowedError`` unless ``argv`` may run in ``workspace``."""
    if not argv or not all(isinstance(a, str) for a in argv):
        raise CommandNotAllowedError("argv must be a non-empty list of strings")
    if any("\x00" in a for a in argv):
        raise CommandNotAllowedError("argv contains a NUL byte")
    prefix = next(
        (p for p in allowed if p and len(argv) >= len(p) and list(argv[: len(p)]) == list(p)),
        None,
    )
    if prefix is None:
        raise CommandNotAllowedError(f"command not in allowlist: {list(argv)}")
    for arg in argv[len(prefix) :]:
        values = [arg]
        if "=" in arg:  # --output=path, -p:Prop=value
            values.append(arg.split("=", 1)[1])
        if ":" in arg and arg.startswith(("-", "/")):  # -p:Path=... / /p:...
            values.append(arg.split(":", 1)[1])
        for value in values:
            if value and _looks_like_path(value):
                try:
                    resolve_in_workspace(workspace, value)
                except PolicyViolation as exc:
                    raise CommandNotAllowedError(f"argument points outside the workspace: {arg!r}") from exc


# --------------------------------------------------------------------------------------------------
# Output handling
# --------------------------------------------------------------------------------------------------


def _clip(text: str, max_bytes: int, *, from_end: bool = False) -> str:
    data = text.encode("utf-8")
    if len(data) <= max_bytes:
        return text
    piece = data[-max_bytes:] if from_end else data[:max_bytes]
    return piece.decode("utf-8", errors="ignore")


def trim_output(text: str, cap_bytes: int) -> tuple[str, bool]:
    """Keep output under ``cap_bytes``: head, error lines from the middle, and tail."""
    size = len(text.encode("utf-8"))
    if size <= cap_bytes:
        return text, False
    third = max(cap_bytes // 3, 1)
    head = _clip(text, third)
    tail = _clip(text, third, from_end=True)
    middle = text[len(head) : len(text) - len(tail)]
    error_lines = [ln.strip() for ln in middle.splitlines() if _ERROR_LINE.search(ln)]
    errors = _clip("\n".join(dict.fromkeys(error_lines)), third - 200)
    omitted = size - len(head.encode()) - len(tail.encode())
    parts = [head.rstrip("\n"), f"\n... [{omitted} bytes omitted] ...\n"]
    if errors:
        parts.append("[error lines from omitted output]\n" + errors + "\n...\n")
    parts.append(tail.lstrip("\n"))
    return "".join(parts), True


_FAILED_TEST = re.compile(r"^\s*Failed (?P<name>\S+) \[[^\]]*\]\s*$")
_SUMMARY = re.compile(
    r"(?:Passed|Failed)!\s+-\s+Failed:\s+(?P<failed>\d+),\s+Passed:\s+(?P<passed>\d+),\s+"
    r"Skipped:\s+(?P<skipped>\d+),\s+Total:\s+(?P<total>\d+)"
)
_BUILD_ERROR = re.compile(r":\s+error\s+[A-Z]+\d+:")
_MAX_STACK_LINES = 3


def summarize_dotnet_test(output: str) -> TestRunSummary | None:
    """Parse ``dotnet test`` output. Returns None if it contains no test results or build errors."""
    lines = output.splitlines()
    failures: list[TestFailure] = []
    counts = {"failed": 0, "passed": 0, "skipped": 0, "total": 0}
    found_summary = False
    build_errors: dict[str, None] = {}

    i = 0
    while i < len(lines):
        line = lines[i]
        if (m := _SUMMARY.search(line)) is not None:
            found_summary = True
            for key in counts:
                counts[key] += int(m.group(key))
        elif _BUILD_ERROR.search(line):
            build_errors[line.strip()] = None
        elif (m := _FAILED_TEST.match(line)) is not None:
            name = m.group("name")
            message: list[str] = []
            stack: list[str] = []
            section = ""
            i += 1
            while i < len(lines):
                cur = lines[i]
                stripped = cur.strip()
                if _FAILED_TEST.match(cur) or _SUMMARY.search(cur):
                    i -= 1
                    break
                if stripped == "Error Message:":
                    section = "message"
                elif stripped == "Stack Trace:":
                    section = "stack"
                elif not stripped:
                    if section == "stack":
                        break
                elif section == "message":
                    message.append(stripped)
                elif section == "stack" and len(stack) < _MAX_STACK_LINES:
                    stack.append(stripped)
                i += 1
            failures.append(TestFailure(name=name, message="\n".join(message), stack=stack))
        i += 1

    if not found_summary and not failures and not build_errors:
        return None
    return TestRunSummary(failures=failures, build_errors=list(build_errors), **counts)


# --------------------------------------------------------------------------------------------------
# Runner
# --------------------------------------------------------------------------------------------------


class _Capture:
    """Keeps the first and last ``half`` bytes of a stream."""

    def __init__(self, half: int) -> None:
        self.half = half
        self.head = bytearray()
        self.tail = bytearray()
        self.dropped = 0

    def feed(self, chunk: bytes) -> None:
        room = self.half - len(self.head)
        if room > 0:
            self.head += chunk[:room]
            chunk = chunk[room:]
        if chunk:
            self.tail += chunk
            excess = len(self.tail) - self.half
            if excess > 0:
                del self.tail[:excess]
                self.dropped += excess

    def text(self) -> str:
        gap = f"\n... [{self.dropped} bytes dropped while capturing] ...\n" if self.dropped else ""
        return self.head.decode("utf-8", "replace") + gap + self.tail.decode("utf-8", "replace")


class CommandRunner:
    """Runs allowlisted commands inside one workspace."""

    def __init__(
        self,
        *,
        workspace: Path,
        allowed: Sequence[Sequence[str]],
        settings: CommandSettings,
        host_env: Mapping[str, str] | None = None,
        logger: ContextAdapter | None = None,
    ) -> None:
        self.workspace = workspace.resolve(strict=True)
        self.allowed = [list(p) for p in allowed]
        self.settings = settings
        self._host_env = dict(os.environ if host_env is None else host_env)
        self._log = logger or get_logger(__name__)

    def child_env(self) -> dict[str, str]:
        env = {k: v for k, v in self._host_env.items() if k in self.settings.env_allowlist}
        env.update(FORCED_ENV)
        return env

    async def run(
        self,
        argv: Sequence[str],
        *,
        kind: Literal["generic", "test"] = "generic",
        timeout_s: float | None = None,
    ) -> CommandResult:
        """Run ``argv`` in the workspace. Raises ``CommandNotAllowedError`` before starting if refused."""
        check_allowed(argv, self.allowed, self.workspace)
        timeout = timeout_s if timeout_s is not None else float(self.settings.timeout_seconds)
        argv = list(argv)
        log = self._log.bind(command=argv)
        log.info("command started")
        started = time.monotonic()

        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=self.workspace,
            env=self.child_env(),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,  # own process group, so a timeout kills grandchildren too
        )
        capture = _Capture(_CAPTURE_HALF_BYTES)

        async def _pump() -> None:
            assert proc.stdout is not None  # noqa: S101 - set by PIPE above
            while chunk := await proc.stdout.read(_READ_CHUNK):
                capture.feed(chunk)

        pump = asyncio.ensure_future(_pump())
        timed_out = False
        try:
            await asyncio.wait_for(asyncio.shield(pump), timeout=timeout)
            await proc.wait()
        except TimeoutError:
            timed_out = True
            self._kill_group(proc.pid)
            await proc.wait()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(pump, timeout=5)
        finally:
            if not pump.done():
                pump.cancel()
            if proc.returncode is None:
                self._kill_group(proc.pid)
                await proc.wait()

        duration = time.monotonic() - started
        raw = capture.text().replace(str(self.workspace), ".")
        summary = summarize_dotnet_test(raw) if kind == "test" else None
        body = summary.render() if summary is not None else raw
        if timed_out:
            body = f"[timed out after {timeout:.0f}s; process killed]\n{body}"
        output, truncated = trim_output(body, self.settings.output_cap_bytes)
        result = CommandResult(
            argv=argv,
            exit_code=None if timed_out else proc.returncode,
            timed_out=timed_out,
            duration_s=round(duration, 3),
            output=output,
            truncated=truncated or capture.dropped > 0,
            test_summary=summary,
        )
        log.info(
            "command finished",
            extra={"exit_code": result.exit_code, "timed_out": timed_out, "duration_s": result.duration_s},
        )
        return result

    @staticmethod
    def _kill_group(pid: int) -> None:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pid, signal.SIGKILL)
