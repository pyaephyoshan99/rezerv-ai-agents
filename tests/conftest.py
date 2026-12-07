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
