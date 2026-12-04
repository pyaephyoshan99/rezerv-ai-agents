"""The fixture repo must build and its tests must pass (BUILD_SPEC.md M0)."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(shutil.which("dotnet") is None, reason=".NET SDK not installed"),
]


def test_fixture_dotnet_test_passes(sample_repo: Path, tmp_path: Path) -> None:
    # Build out of a copy so the fixture directory stays free of bin/obj.
    repo = tmp_path / "repo"
    shutil.copytree(sample_repo, repo, ignore=shutil.ignore_patterns("bin", "obj", "TestResults"))
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", str(tmp_path)),
        "DOTNET_CLI_TELEMETRY_OPTOUT": "1",
        "DOTNET_NOLOGO": "1",
    }
    result = subprocess.run(
        ["dotnet", "test", "--nologo"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    assert result.returncode == 0, result.stdout[-4000:] + result.stderr[-4000:]
    assert "Passed!" in result.stdout
