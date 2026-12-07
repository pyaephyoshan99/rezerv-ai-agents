from __future__ import annotations

from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"
SAMPLE_REPO = FIXTURES / "sample-dotnet-repo"


@pytest.fixture
def sample_repo() -> Path:
    return SAMPLE_REPO


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the developer's REZERV_* variables out of tests."""
    import os

    for key in list(os.environ):
        if key.startswith("REZERV_"):
            monkeypatch.delenv(key)


def _git(cwd: Path, *args: str) -> str:
    import subprocess

    env = {
        "PATH": __import__("os").environ["PATH"],
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
    }
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def source_repo(tmp_path: Path) -> Path:
    """A git repo (branch main, one commit) made from a copy of the sample .NET fixture."""
    import shutil

    repo = tmp_path / "source"
    shutil.copytree(SAMPLE_REPO, repo, ignore=shutil.ignore_patterns("bin", "obj", "TestResults"))
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "initial")
    return repo


def make_plan_dict(*, bug: bool = False) -> dict[str, object]:
    """A valid Plan payload for the sample repo (as a model would return it)."""
    plan: dict[str, object] = {
        "summary": "Allow reservation windows that cross midnight by rolling the end time to the next day.",
        "root_cause": None,
        "steps": [
            {
                "id": 1,
                "description": "Add tests for windows crossing midnight",
                "files": ["tests/Rezerv.Sample.Tests/Reservations/ReservationWindowTests.cs"],
            },
            {
                "id": 2,
                "description": "In FromLocalTimes, add one day to the end when end <= start",
                "files": ["src/Rezerv.Sample/Reservations/ReservationWindow.cs"],
            },
        ],
        "acceptance_criteria": [
            {"id": "AC1", "description": "A booking from 23:00 to 01:00 is accepted and lasts 2 hours"},
            {"id": "AC2", "description": "Bookings within one day behave as before"},
        ],
        "files": [
            {
                "path": "src/Rezerv.Sample/Reservations/ReservationWindow.cs",
                "change": "modify",
                "risk": "low",
            },
            {
                "path": "tests/Rezerv.Sample.Tests/Reservations/ReservationWindowTests.cs",
                "change": "modify",
                "risk": "low",
            },
        ],
        "similar_patterns": [],
        "risks": ["Zero-length windows must still be rejected"],
        "out_of_scope": ["Time zone conversion"],
    }
    if bug:
        plan["root_cause"] = {
            "statement": "FromLocalTimes builds both ends on the same date, so end <= start throws",
            "evidence": ["src/Rezerv.Sample/Reservations/ReservationWindow.cs line 30"],
        }
    return plan


@pytest.fixture
def plan_dict() -> dict[str, object]:
    return make_plan_dict()
