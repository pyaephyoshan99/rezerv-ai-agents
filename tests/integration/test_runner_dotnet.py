"""Real ``dotnet test`` through the safe runner on a real run workspace (skipped without the .NET SDK)."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from rezerv_agents.commands import CommandNotAllowedError, CommandRunner
from rezerv_agents.config import AgentRole, CommandSettings, GitSettings
from rezerv_agents.domain.repo_config import load_repo_config
from rezerv_agents.policy import build_write_policy
from rezerv_agents.workspace import Workspace

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(shutil.which("dotnet") is None, reason=".NET SDK not installed"),
]

NEW_TEST = """using Rezerv.Sample.Reservations;

namespace Rezerv.Sample.Tests.Reservations;

public class MidnightTests
{
    [Fact]
    public void Booking_crossing_midnight_is_accepted()
    {
        var day = new DateOnly(2026, 12, 4);
        var w = ReservationWindow.FromLocalTimes(day, new TimeOnly(23, 0), new TimeOnly(1, 0));
        Assert.Equal(TimeSpan.FromHours(2), w.Duration);
    }
}
"""


async def test_tester_writes_test_runner_reports_failure(source_repo: Path, tmp_path: Path) -> None:
    ws = await Workspace.create(
        source=str(source_repo),
        run_id="R-0100",
        title="midnight",
        base_branch="main",
        workspaces_dir=tmp_path / "w",
        git=GitSettings(),
    )
    cfg = load_repo_config(ws.path)
    tester = build_write_policy(AgentRole.TESTER, ws.path, cfg)
    target = tester.check_write("tests/Rezerv.Sample.Tests/Reservations/MidnightTests.cs")
    target.write_text(NEW_TEST)

    runner = CommandRunner(
        workspace=ws.path,
        allowed=cfg.commands.allowed,
        settings=CommandSettings(),
        host_env=dict(os.environ),
    )
    with pytest.raises(CommandNotAllowedError):
        await runner.run(["dotnet", "run"])

    result = await runner.run(["dotnet", "test", "--nologo"], kind="test")
    assert not result.ok
    assert result.test_summary is not None
    assert result.test_summary.failing_test_names == [
        "Rezerv.Sample.Tests.Reservations.MidnightTests.Booking_crossing_midnight_is_accepted"
    ]
    assert result.test_summary.passed == 14  # the sample repo's own tests
    assert "End must be after start" in result.output
    assert str(ws.path) not in result.output

    sha = await ws.commit(AgentRole.TESTER, "add failing midnight test")
    assert sha is not None
    assert [c.path for c in await ws.changed_files()] == [
        "tests/Rezerv.Sample.Tests/Reservations/MidnightTests.cs"
    ]
