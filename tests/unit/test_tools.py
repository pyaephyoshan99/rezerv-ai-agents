from __future__ import annotations

import sys
from pathlib import Path

import pytest

from rezerv_agents.commands import CommandRunner
from rezerv_agents.config import AgentRole, CommandSettings
from rezerv_agents.domain.repo_config import RepoConfig
from rezerv_agents.policy import build_write_policy
from rezerv_agents.runtime.tools import (
    DEFAULT_TOOLS,
    TOOL_SPECS,
    ToolContext,
    default_tools_for,
    execute_tool,
)

SECRET = "SUPER-SECRET-VALUE-123"  # noqa: S105 - fake marker, not a credential


@pytest.fixture
def ws(tmp_path: Path) -> Path:
    root = tmp_path / "ws"
    (root / "src" / "App").mkdir(parents=True)
    (root / "tests" / "App.Tests").mkdir(parents=True)
    (root / "src" / "App" / "Booking.cs").write_text("class Booking {\n  // overlaps\n  int X;\n}\n")
    (root / "tests" / "App.Tests" / "BookingTests.cs").write_text("class BookingTests { }\n")
    (root / ".env").write_text(f"API_KEY={SECRET}\n")
    (root / "config").mkdir()
    (root / "config" / "secrets.json").write_text(f'{{"key": "{SECRET}"}}\n')
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text(f"token={SECRET}\n")
    (root / "src" / "App" / "bin").mkdir()
    (root / "src" / "App" / "bin" / "App.dll").write_bytes(b"\x00\x01")
    return root


def ctx_for(
    role: AgentRole, ws: Path, *, allowed: list[str] | None = None, runner: bool = False
) -> ToolContext:
    command_runner = (
        CommandRunner(
            workspace=ws,
            allowed=[[sys.executable, "-c", "print('ran')"]],
            settings=CommandSettings(),
            host_env={"PATH": "/usr/bin:/bin"},
        )
        if runner
        else None
    )
    return ToolContext(
        policy=build_write_policy(role, ws, RepoConfig()),
        runner=command_runner,
        allowed_tools=frozenset(allowed if allowed is not None else default_tools_for(role)),
    )


# ---------------------------------------------------------------- role tool sets


def test_read_only_roles_get_no_write_or_command_tools() -> None:
    for role in (AgentRole.PLANNER, AgentRole.CONTEXT, AgentRole.INTAKE, AgentRole.RULE_DRAFTER):
        assert not {"write_file", "edit_file", "run_command"} & set(DEFAULT_TOOLS[role])
    assert "run_command" in DEFAULT_TOOLS[AgentRole.REVIEWER]
    assert not {"write_file", "edit_file"} & set(DEFAULT_TOOLS[AgentRole.REVIEWER])


def test_every_default_tool_exists() -> None:
    for tools in DEFAULT_TOOLS.values():
        assert set(tools) <= set(TOOL_SPECS)


def test_tool_schemas_reject_unknown_args() -> None:
    for spec in TOOL_SPECS.values():
        assert spec.input_schema()["additionalProperties"] is False


# ---------------------------------------------------------------- reads


async def test_read_file_returns_numbered_lines(ws: Path) -> None:
    out = await execute_tool(ctx_for(AgentRole.PLANNER, ws), "read_file", {"path": "src/App/Booking.cs"})
    assert not out.is_error
    assert "src/App/Booking.cs (lines 1-4 of 4)" in out.text
    assert "    2    // overlaps" in out.text


async def test_read_file_line_range(ws: Path) -> None:
    out = await execute_tool(
        ctx_for(AgentRole.PLANNER, ws),
        "read_file",
        {"path": "src/App/Booking.cs", "start_line": 2, "end_line": 3},
    )
    assert "lines 2-3 of 4" in out.text
    assert "class Booking" not in out.text


@pytest.mark.parametrize(
    "path", [".env", "config/secrets.json", ".git/config", "../outside.txt", "/etc/passwd"]
)
async def test_read_file_refuses_blocked_and_escaping_paths(ws: Path, path: str) -> None:
    ctx = ctx_for(AgentRole.PLANNER, ws)
    out = await execute_tool(ctx, "read_file", {"path": path})
    assert out.is_error
    assert "refused by policy" in out.text
    assert SECRET not in out.text
    assert len(ctx.refusals) == 1


async def test_read_binary_file_is_not_shown(ws: Path) -> None:
    (ws / "src" / "App" / "logo.png").write_bytes(b"\x89PNG\x00\x00")
    out = await execute_tool(ctx_for(AgentRole.PLANNER, ws), "read_file", {"path": "src/App/logo.png"})
    assert out.is_error
    assert "binary" in out.text


async def test_list_files_hides_blocked_and_build_output(ws: Path) -> None:
    out = await execute_tool(ctx_for(AgentRole.PLANNER, ws), "list_files", {"path": "."})
    assert not out.is_error
    lines = out.text.splitlines()
    assert "src/App/Booking.cs" in lines
    assert "tests/App.Tests/BookingTests.cs" in lines
    assert not any(x in out.text for x in (".env", "secrets.json", ".git", "bin/App.dll"))


async def test_list_files_depth_limit(ws: Path) -> None:
    out = await execute_tool(ctx_for(AgentRole.PLANNER, ws), "list_files", {"path": ".", "max_depth": 1})
    assert "src/" in out.text.splitlines()
    assert "src/App/Booking.cs" not in out.text


async def test_search_never_reads_blocked_files(ws: Path) -> None:
    out = await execute_tool(ctx_for(AgentRole.PLANNER, ws), "search_code", {"pattern": "SECRET|key|token"})
    assert SECRET not in out.text
    assert out.text == "no matches"


async def test_search_finds_matches_with_paths_and_lines(ws: Path) -> None:
    out = await execute_tool(ctx_for(AgentRole.PLANNER, ws), "search_code", {"pattern": "overlaps"})
    assert out.text == "src/App/Booking.cs:2: // overlaps"


async def test_search_file_glob_and_case(ws: Path) -> None:
    (ws / "README.md").write_text("Booking docs\n")
    out = await execute_tool(
        ctx_for(AgentRole.PLANNER, ws),
        "search_code",
        {"pattern": "booking", "file_glob": "*.cs", "ignore_case": True},
    )
    assert "README.md" not in out.text
    assert "src/App/Booking.cs:1:" in out.text


async def test_search_does_not_follow_symlinks_out(ws: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "leak.cs").write_text(f"// {SECRET}\n")
    (ws / "src" / "link").symlink_to(outside, target_is_directory=True)
    (ws / "src" / "leak.cs").symlink_to(outside / "leak.cs")
    out = await execute_tool(ctx_for(AgentRole.PLANNER, ws), "search_code", {"pattern": "SUPER"})
    assert SECRET not in out.text


async def test_search_invalid_regex_is_an_error(ws: Path) -> None:
    out = await execute_tool(ctx_for(AgentRole.PLANNER, ws), "search_code", {"pattern": "("})
    assert out.is_error
    assert "invalid regular expression" in out.text


async def test_search_on_blocked_directory_is_refused(ws: Path) -> None:
    out = await execute_tool(ctx_for(AgentRole.PLANNER, ws), "search_code", {"pattern": ".", "path": ".git"})
    assert out.is_error
    assert SECRET not in out.text


# ---------------------------------------------------------------- writes


async def test_planner_cannot_write_even_if_tool_is_offered(ws: Path) -> None:
    # Defence in depth: even if write_file were mistakenly offered, the policy refuses it.
    ctx = ctx_for(AgentRole.PLANNER, ws, allowed=["write_file", "edit_file"])
    out = await execute_tool(ctx, "write_file", {"path": "src/App/New.cs", "content": "x"})
    assert out.is_error
    assert "read-only" in out.text
    assert not (ws / "src" / "App" / "New.cs").exists()
    out = await execute_tool(
        ctx, "edit_file", {"path": "src/App/Booking.cs", "old_text": "int X;", "new_text": "int Y;"}
    )
    assert out.is_error
    assert "int X;" in (ws / "src" / "App" / "Booking.cs").read_text()


async def test_tool_not_in_role_set_is_refused(ws: Path) -> None:
    ctx = ctx_for(AgentRole.PLANNER, ws)
    out = await execute_tool(ctx, "write_file", {"path": "src/App/New.cs", "content": "x"})
    assert out.is_error
    assert "not available" in out.text
    assert not (ws / "src" / "App" / "New.cs").exists()
    assert ctx.refusals[0].tool == "write_file"


async def test_unknown_tool_is_refused(ws: Path) -> None:
    out = await execute_tool(ctx_for(AgentRole.CODER, ws, allowed=["Bash"]), "Bash", {"command": "ls"})
    assert out.is_error


async def test_tester_writes_tests_only(ws: Path) -> None:
    ctx = ctx_for(AgentRole.TESTER, ws)
    ok = await execute_tool(
        ctx, "write_file", {"path": "tests/App.Tests/New/MidnightTests.cs", "content": "t"}
    )
    assert not ok.is_error
    assert (ws / "tests" / "App.Tests" / "New" / "MidnightTests.cs").read_text() == "t"
    bad = await execute_tool(ctx, "write_file", {"path": "src/App/Booking.cs", "content": "hacked"})
    assert bad.is_error
    assert "hacked" not in (ws / "src" / "App" / "Booking.cs").read_text()


async def test_coder_cannot_touch_tests_or_blocked(ws: Path) -> None:
    ctx = ctx_for(AgentRole.CODER, ws)
    for path in ("tests/App.Tests/BookingTests.cs", ".env", ".github/workflows/ci.yml", "global.json"):
        out = await execute_tool(ctx, "write_file", {"path": path, "content": "x"})
        assert out.is_error, path
    assert (ws / "tests" / "App.Tests" / "BookingTests.cs").read_text() == "class BookingTests { }\n"
    assert not (ws / ".github").exists()


async def test_coder_edit_file(ws: Path) -> None:
    ctx = ctx_for(AgentRole.CODER, ws)
    out = await execute_tool(
        ctx, "edit_file", {"path": "src/App/Booking.cs", "old_text": "int X;", "new_text": "int Y;"}
    )
    assert not out.is_error
    assert "int Y;" in (ws / "src" / "App" / "Booking.cs").read_text()


async def test_edit_requires_unique_match(ws: Path) -> None:
    ctx = ctx_for(AgentRole.CODER, ws)
    (ws / "src" / "App" / "Dup.cs").write_text("a\na\n")
    out = await execute_tool(ctx, "edit_file", {"path": "src/App/Dup.cs", "old_text": "a", "new_text": "b"})
    assert out.is_error
    assert "found 2" in out.text
    assert (ws / "src" / "App" / "Dup.cs").read_text() == "a\na\n"


async def test_invalid_arguments_are_reported(ws: Path) -> None:
    out = await execute_tool(ctx_for(AgentRole.CODER, ws), "write_file", {"path": "a.cs"})
    assert out.is_error
    assert "invalid arguments" in out.text
    out = await execute_tool(
        ctx_for(AgentRole.CODER, ws), "write_file", {"path": "a.cs", "content": "x", "mode": "append"}
    )
    assert out.is_error


# ---------------------------------------------------------------- commands


async def test_run_command_allowlisted(ws: Path) -> None:
    ctx = ctx_for(AgentRole.CODER, ws, runner=True)
    out = await execute_tool(ctx, "run_command", {"argv": [sys.executable, "-c", "print('ran')"]})
    assert not out.is_error
    assert "exit code 0" in out.text
    assert "ran" in out.text


async def test_run_command_refuses_non_allowlisted(ws: Path) -> None:
    ctx = ctx_for(AgentRole.CODER, ws, runner=True)
    out = await execute_tool(ctx, "run_command", {"argv": ["rm", "-rf", "."]})
    assert out.is_error
    assert "refused by policy" in out.text
    assert (ws / "src" / "App" / "Booking.cs").exists()
    assert ctx.refusals


async def test_run_command_without_runner(ws: Path) -> None:
    out = await execute_tool(ctx_for(AgentRole.REVIEWER, ws), "run_command", {"argv": ["dotnet", "test"]})
    assert out.is_error
    assert "not available" in out.text
