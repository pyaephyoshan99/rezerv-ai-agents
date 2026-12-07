"""Workspace against a remote (M5): clone, push, sync. A local bare repo stands in for GitHub.

Security-relevant refusals (section 14.7): only the run's own ``agent/<run-id>-…`` branch is pushed, to the
same name, never forced; a remote that moved is rejected, not overwritten. Credentials reach git only as
environment variables for that one command (never argv, remote URLs or ``.git/config``).
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from rezerv_agents.config import AgentRole, GitSettings
from rezerv_agents.integrations.github import git_auth_env
from rezerv_agents.workspace import (
    BranchDivergedError,
    GitError,
    PushRefusedError,
    PushRejectedError,
    Workspace,
    WorkspaceError,
)
from tests.conftest import _git

GIT = GitSettings()
SRC = "src/Rezerv.Sample/Reservations/ReservationWindow.cs"
TOKEN = "ghs_fake_token_for_tests_0000000000000"  # noqa: S105 - fake


@pytest.fixture
def remote(source_repo: Path, tmp_path: Path) -> Path:
    """A bare repo (like GitHub's copy) with main from ``source_repo``."""
    bare = tmp_path / "remote" / "acme" / "sandbox.git"
    bare.parent.mkdir(parents=True)
    _git(tmp_path, "clone", "-q", "--bare", str(source_repo), str(bare))
    return bare


async def _workspace(remote: Path, tmp_path: Path, run_id: str = "R-0001") -> Workspace:
    return await Workspace.create(
        source=str(remote),
        run_id=run_id,
        title="Fix midnight",
        base_branch=None,  # the remote's default branch
        workspaces_dir=tmp_path / "w",
        git=GIT,
        auth_env=git_auth_env(TOKEN, "https://github.com"),
    )


async def _commit(ws: Workspace, text: str) -> str:
    target = ws.path / SRC
    target.write_text(target.read_text() + f"\n// {text}\n")
    sha = await ws.commit(AgentRole.CODER, text)
    assert sha is not None
    return sha


def _person_clone(remote: Path, tmp_path: Path, branch: str, name: str = "person") -> Path:
    clone = tmp_path / name
    _git(tmp_path, "clone", "-q", "--branch", branch, str(remote), str(clone))
    return clone


async def test_default_branch_clone_and_push(remote: Path, tmp_path: Path) -> None:
    ws = await _workspace(remote, tmp_path)
    assert await ws.cloned_branch() == "main"
    assert ws.branch == "agent/R-0001-fix-midnight"
    sha = await _commit(ws, "one")
    assert await ws.push() == sha
    assert _git(remote, "rev-parse", f"refs/heads/{ws.branch}").strip() == sha
    assert _git(remote, "rev-parse", "refs/heads/main").strip() == ws.base_sha  # main untouched


async def test_credentials_never_land_in_git_config(remote: Path, tmp_path: Path) -> None:
    ws = await _workspace(remote, tmp_path)
    await _commit(ws, "one")
    await ws.push(auth_env=git_auth_env(TOKEN, "https://github.com"))
    config = (ws.path / ".git" / "config").read_text()
    assert TOKEN not in config
    assert "extraHeader" not in config
    assert "Basic" not in config


async def test_push_is_a_fast_forward_after_more_commits(remote: Path, tmp_path: Path) -> None:
    ws = await _workspace(remote, tmp_path)
    await _commit(ws, "one")
    await ws.push()
    second = await _commit(ws, "two")
    await ws.push()
    assert _git(remote, "rev-parse", f"refs/heads/{ws.branch}").strip() == second


async def test_push_is_never_forced_when_the_remote_moved(remote: Path, tmp_path: Path) -> None:
    ws = await _workspace(remote, tmp_path)
    await _commit(ws, "one")
    await ws.push()
    person = _person_clone(remote, tmp_path, ws.branch)
    (person / "NOTES.md").write_text("a person's commit\n")
    _git(person, "add", "-A")
    _git(person, "commit", "-q", "-m", "person")
    _git(person, "push", "-q", "origin", ws.branch)
    theirs = _git(remote, "rev-parse", f"refs/heads/{ws.branch}").strip()

    await _commit(ws, "two")
    with pytest.raises(PushRejectedError, match="refused the push"):
        await ws.push()
    assert _git(remote, "rev-parse", f"refs/heads/{ws.branch}").strip() == theirs  # not overwritten


@pytest.mark.parametrize(
    "branch",
    [
        "main",
        "agent/R-0002-other-run",
        "feature/x",
        "agent/R-0001-",
        "agent/R-0001-UPPER",
        "agent/R-0001-a..b",
    ],
)
async def test_only_the_runs_own_agent_branch_is_pushed(remote: Path, tmp_path: Path, branch: str) -> None:
    ws = await _workspace(remote, tmp_path)
    forged = Workspace.open(path=ws.path, run_id="R-0001", branch=branch, base_sha=ws.base_sha, git=GIT)
    with pytest.raises(PushRefusedError):
        await forged.push()
    heads = _git(remote, "for-each-ref", "--format=%(refname)", "refs/heads/").split()
    assert heads == ["refs/heads/main"]


async def test_push_refused_when_another_branch_is_checked_out(remote: Path, tmp_path: Path) -> None:
    ws = await _workspace(remote, tmp_path)
    _git(ws.path, "checkout", "-q", "-b", "agent/R-0001-elsewhere")
    with pytest.raises(PushRefusedError, match="not checked out"):
        await ws.push()


async def test_sync_takes_in_a_persons_commits(remote: Path, tmp_path: Path) -> None:
    ws = await _workspace(remote, tmp_path)
    await _commit(ws, "one")
    await ws.push()
    person = _person_clone(remote, tmp_path, ws.branch)
    (person / "NOTES.md").write_text("a person's commit\n")
    _git(person, "add", "-A")
    _git(person, "commit", "-q", "-m", "person")
    _git(person, "push", "-q", "origin", ws.branch)

    head = await ws.sync_with_remote()
    assert head == _git(remote, "rev-parse", f"refs/heads/{ws.branch}").strip()
    assert (ws.path / "NOTES.md").is_file()


async def test_sync_refuses_a_diverged_branch(remote: Path, tmp_path: Path) -> None:
    ws = await _workspace(remote, tmp_path)
    await _commit(ws, "one")
    await ws.push()
    person = _person_clone(remote, tmp_path, ws.branch)
    _git(person, "reset", "-q", "--hard", "HEAD~1")
    (person / "NOTES.md").write_text("rewritten\n")
    _git(person, "add", "-A")
    _git(person, "commit", "-q", "-m", "rewrite")
    _git(person, "push", "-q", "--force", "origin", ws.branch)  # a person rewrote the branch
    mine = await ws.head_sha()
    with pytest.raises(BranchDivergedError):
        await ws.sync_with_remote()
    assert await ws.head_sha() == mine


async def test_sync_refuses_a_dirty_workspace(remote: Path, tmp_path: Path) -> None:
    ws = await _workspace(remote, tmp_path)
    await _commit(ws, "one")
    await ws.push()
    (ws.path / "stray.txt").write_text("x")
    with pytest.raises(WorkspaceError, match="uncommitted"):
        await ws.sync_with_remote()


async def test_clone_branch_recreates_a_lost_workspace(remote: Path, tmp_path: Path) -> None:
    ws = await _workspace(remote, tmp_path)
    sha = await _commit(ws, "one")
    await ws.push()
    shutil.rmtree(ws.path)
    again = await Workspace.clone_branch(
        source=str(remote), path=ws.path, run_id="R-0001", branch=ws.branch, base_sha=ws.base_sha, git=GIT
    )
    assert await again.head_sha() == sha
    assert await again.current_branch() == ws.branch
    assert [c.path for c in await again.changed_files()] == [SRC]  # against base_sha, as before


async def test_clone_branch_refuses_other_branches(remote: Path, tmp_path: Path) -> None:
    with pytest.raises(PushRefusedError):
        await Workspace.clone_branch(
            source=str(remote),
            path=tmp_path / "x",
            run_id="R-0001",
            branch="main",
            base_sha="0" * 40,
            git=GIT,
        )


async def test_named_base_branch_clone(remote: Path, tmp_path: Path, source_repo: Path) -> None:
    _git(source_repo, "branch", "develop")
    _git(source_repo, "push", "-q", str(remote), "develop")
    ws = await Workspace.create(
        source=str(remote),
        run_id="R-0003",
        title="x",
        base_branch="develop",
        workspaces_dir=tmp_path / "w",
        git=GIT,
    )
    assert await ws.cloned_branch() == "develop"


async def test_clone_failure_is_a_git_error(tmp_path: Path) -> None:
    with pytest.raises(GitError):
        await Workspace.create(
            source=str(tmp_path / "missing.git"),
            run_id="R-0004",
            title="x",
            base_branch=None,
            workspaces_dir=tmp_path / "w",
            git=GIT,
        )
