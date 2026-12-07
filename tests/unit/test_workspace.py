from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from rezerv_agents.config import AgentRole, GitSettings
from rezerv_agents.workspace import (
    ChangedFile,
    GitError,
    InvalidRunIdError,
    Workspace,
    WorkspaceError,
    WorkspaceExistsError,
    branch_name,
    commit_message,
    slugify,
)

GIT = GitSettings(author_name="rezerv-agents", author_email="rezerv-agents@localhost")
SRC_FILE = "src/Rezerv.Sample/Reservations/ReservationWindow.cs"
TEST_FILE = "tests/Rezerv.Sample.Tests/Reservations/ReservationWindowTests.cs"


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


async def make_ws(
    source: Path, tmp_path: Path, run_id: str = "R-0001", title: str = "Fix midnight"
) -> Workspace:
    return await Workspace.create(
        source=str(source),
        run_id=run_id,
        title=title,
        base_branch="main",
        workspaces_dir=tmp_path / "workspaces",
        git=GIT,
    )


# ---------------------------------------------------------------- naming


@pytest.mark.parametrize(
    ("title", "slug"),
    [
        ("Fix booking crossing midnight", "fix-booking-crossing-midnight"),
        ("  Héllo,  WORLD!! ", "h-llo-world"),
        ("../../etc/passwd", "etc-passwd"),
        ("--force; rm -rf /", "force-rm-rf"),
        ("", "task"),
        ("!!!", "task"),
        ("a" * 100, "a" * 40),
    ],
)
def test_slugify(title: str, slug: str) -> None:
    assert slugify(title) == slug


def test_branch_name_format() -> None:
    assert branch_name("R-0142", "Fix midnight bug") == "agent/R-0142-fix-midnight-bug"


@pytest.mark.parametrize("run_id", ["R-1", "r-0001", "R-0001; rm", "0001", "R-00a1", "", "R-0001/../x"])
def test_invalid_run_ids_are_rejected(run_id: str) -> None:
    with pytest.raises(InvalidRunIdError):
        branch_name(run_id, "x")


def test_commit_message_format() -> None:
    assert commit_message(AgentRole.TESTER, "R-0142", "add midnight tests") == (
        "[agent:tester] R-0142: add midnight tests"
    )


def test_commit_message_is_single_line_and_bounded() -> None:
    msg = commit_message(AgentRole.CODER, "R-0142", "line one\nline two\n\n" + "x" * 500)
    assert "\n" not in msg
    assert msg.startswith("[agent:coder] R-0142: line one line two")
    assert len(msg) < 140


# ---------------------------------------------------------------- create


async def test_create_clones_and_branches(source_repo: Path, tmp_path: Path) -> None:
    ws = await make_ws(source_repo, tmp_path)
    assert ws.path == tmp_path / "workspaces" / "R-0001"
    assert ws.branch == "agent/R-0001-fix-midnight"
    assert await ws.current_branch() == "agent/R-0001-fix-midnight"
    assert ws.base_sha == git(source_repo, "rev-parse", "main").strip()
    assert await ws.head_sha() == ws.base_sha
    assert (ws.path / SRC_FILE).is_file()


async def test_create_with_relative_paths(
    source_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Regression: default settings use relative dirs (var/workspaces); the clone must not nest them.
    monkeypatch.chdir(tmp_path)
    (tmp_path / "src-copy").symlink_to(source_repo, target_is_directory=True)
    ws = await Workspace.create(
        source="src-copy", run_id="R-0004", title="x", base_branch="main",
        workspaces_dir=Path("var/workspaces"), git=GIT,
    )  # fmt: skip
    assert ws.path == tmp_path / "var" / "workspaces" / "R-0004"
    assert ws.path.is_absolute()
    assert (ws.path / SRC_FILE).is_file()
    assert not (tmp_path / "var" / "workspaces" / "var").exists()


async def test_create_from_non_default_base_branch(source_repo: Path, tmp_path: Path) -> None:
    git(source_repo, "checkout", "-q", "-b", "develop")
    (source_repo / "DEVELOP.md").write_text("develop only")
    git(source_repo, "add", "-A")
    git(source_repo, "-c", "user.name=T", "-c", "user.email=t@e.invalid", "commit", "-q", "-m", "dev")
    ws = await Workspace.create(
        source=str(source_repo), run_id="R-0002", title="x", base_branch="develop",
        workspaces_dir=tmp_path / "w", git=GIT,
    )  # fmt: skip
    assert (ws.path / "DEVELOP.md").exists()
    assert ws.base_sha == git(source_repo, "rev-parse", "develop").strip()


async def test_create_refuses_existing_workspace(source_repo: Path, tmp_path: Path) -> None:
    await make_ws(source_repo, tmp_path)
    with pytest.raises(WorkspaceExistsError):
        await make_ws(source_repo, tmp_path)


async def test_create_with_missing_base_branch_fails(source_repo: Path, tmp_path: Path) -> None:
    with pytest.raises(GitError):
        await Workspace.create(
            source=str(source_repo), run_id="R-0003", title="x", base_branch="nope",
            workspaces_dir=tmp_path / "w", git=GIT,
        )  # fmt: skip


@pytest.mark.parametrize(("source", "base"), [("--upload-pack=touch /tmp/x", "main"), ("repo", "--orphan")])
async def test_option_injection_is_refused(tmp_path: Path, source: str, base: str) -> None:
    with pytest.raises(WorkspaceError):
        await Workspace.create(
            source=source,
            run_id="R-0004",
            title="x",
            base_branch=base,
            workspaces_dir=tmp_path / "w",
            git=GIT,
        )


async def test_invalid_run_id_is_refused_before_cloning(source_repo: Path, tmp_path: Path) -> None:
    with pytest.raises(InvalidRunIdError):
        await make_ws(source_repo, tmp_path, run_id="../../etc")
    assert not (tmp_path / "workspaces").exists() or not any((tmp_path / "workspaces").iterdir())


# ---------------------------------------------------------------- diff and changed files


async def test_clean_workspace_has_no_changes(source_repo: Path, tmp_path: Path) -> None:
    ws = await make_ws(source_repo, tmp_path)
    assert await ws.changed_files() == []
    assert await ws.diff() == ""


async def test_changed_files_include_added_modified_deleted(source_repo: Path, tmp_path: Path) -> None:
    ws = await make_ws(source_repo, tmp_path)
    (ws.path / SRC_FILE).write_text((ws.path / SRC_FILE).read_text() + "\n// changed\n")
    (ws.path / "src/Rezerv.Sample/New.cs").write_text("class New {}\n")
    (ws.path / TEST_FILE).unlink()

    changes = await ws.changed_files()
    assert set(changes) == {
        ChangedFile(SRC_FILE, "modified"),
        ChangedFile("src/Rezerv.Sample/New.cs", "added"),
        ChangedFile(TEST_FILE, "deleted"),
    }


async def test_diff_is_against_base_sha_after_several_commits(source_repo: Path, tmp_path: Path) -> None:
    ws = await make_ws(source_repo, tmp_path)
    (ws.path / "tests/Rezerv.Sample.Tests/NewTests.cs").write_text("// tests\n")
    await ws.commit(AgentRole.TESTER, "add tests")
    (ws.path / SRC_FILE).write_text((ws.path / SRC_FILE).read_text() + "// fix\n")
    await ws.commit(AgentRole.CODER, "fix")
    (ws.path / "src/Rezerv.Sample/Uncommitted.cs").write_text("// wip\n")

    diff = await ws.diff()
    assert "+// tests" in diff  # from the first commit
    assert "+// fix" in diff  # from the second commit
    assert "+// wip" in diff  # uncommitted, untracked
    assert diff.count("diff --git") == 3
    # base_sha never moves
    assert ws.base_sha == git(source_repo, "rev-parse", "main").strip()
    assert {c.path for c in await ws.changed_files()} == {
        "tests/Rezerv.Sample.Tests/NewTests.cs",
        SRC_FILE,
        "src/Rezerv.Sample/Uncommitted.cs",
    }


async def test_diff_exactly_matches_git(source_repo: Path, tmp_path: Path) -> None:
    ws = await make_ws(source_repo, tmp_path)
    (ws.path / SRC_FILE).write_text("namespace X;\n")
    await ws.commit(AgentRole.CODER, "rewrite")
    expected = git(ws.path, "diff", "--no-color", "--no-ext-diff", ws.base_sha, "HEAD")
    assert await ws.diff() == expected


async def test_ignored_build_output_is_not_in_diff(source_repo: Path, tmp_path: Path) -> None:
    ws = await make_ws(source_repo, tmp_path)
    (ws.path / "src/Rezerv.Sample/bin").mkdir()
    (ws.path / "src/Rezerv.Sample/bin/Rezerv.Sample.dll").write_bytes(b"\x00binary")
    assert await ws.changed_files() == []


# ---------------------------------------------------------------- commits


async def test_commit_uses_message_format_and_author(source_repo: Path, tmp_path: Path) -> None:
    ws = await make_ws(source_repo, tmp_path)
    (ws.path / "tests/Rezerv.Sample.Tests/NewTests.cs").write_text("// t\n")
    sha = await ws.commit(AgentRole.TESTER, "add failing midnight test")
    assert sha == await ws.head_sha()
    log = git(ws.path, "log", "-1", "--format=%s|%an|%ae")
    assert (
        log.strip()
        == "[agent:tester] R-0001: add failing midnight test|rezerv-agents|rezerv-agents@localhost"
    )


async def test_commit_with_nothing_to_commit_returns_none(source_repo: Path, tmp_path: Path) -> None:
    ws = await make_ws(source_repo, tmp_path)
    assert await ws.commit(AgentRole.CODER, "nothing") is None
    assert await ws.head_sha() == ws.base_sha


async def test_repo_hooks_never_run(source_repo: Path, tmp_path: Path) -> None:
    ws = await make_ws(source_repo, tmp_path)
    marker = tmp_path / "hook-ran"
    hook = ws.path / ".git" / "hooks" / "pre-commit"
    hook.write_text(f"#!/bin/sh\ntouch {marker}\nexit 1\n")
    hook.chmod(0o755)
    # Even a repo-level hooksPath setting must be ignored.
    git(ws.path, "config", "core.hooksPath", ".git/hooks")
    (ws.path / "src/Rezerv.Sample/X.cs").write_text("// x\n")
    assert await ws.commit(AgentRole.CODER, "x") is not None
    assert not marker.exists()


async def test_commits_stay_on_agent_branch(source_repo: Path, tmp_path: Path) -> None:
    ws = await make_ws(source_repo, tmp_path)
    (ws.path / "src/Rezerv.Sample/X.cs").write_text("// x\n")
    await ws.commit(AgentRole.CODER, "x")
    assert await ws.current_branch() == ws.branch
    # the source repo is untouched
    assert git(source_repo, "rev-parse", "main").strip() == ws.base_sha
    assert "agent/" not in git(source_repo, "branch", "--list")


# ---------------------------------------------------------------- reopen / remove


async def test_open_reattaches(source_repo: Path, tmp_path: Path) -> None:
    ws = await make_ws(source_repo, tmp_path)
    again = Workspace.open(path=ws.path, run_id=ws.run_id, branch=ws.branch, base_sha=ws.base_sha, git=GIT)
    assert await again.head_sha() == ws.base_sha


def test_open_refuses_non_workspace(tmp_path: Path) -> None:
    with pytest.raises(WorkspaceError):
        Workspace.open(path=tmp_path, run_id="R-0001", branch="agent/R-0001-x", base_sha="0" * 40, git=GIT)


async def test_remove_deletes_workspace(source_repo: Path, tmp_path: Path) -> None:
    ws = await make_ws(source_repo, tmp_path)
    await ws.remove()
    assert not ws.path.exists()


async def test_changed_files_since_a_commit(source_repo: Path, tmp_path: Path) -> None:
    ws = await make_ws(source_repo, tmp_path)
    (ws.path / TEST_FILE).write_text("// tests")
    first = await ws.commit(AgentRole.TESTER, "tests")
    assert first is not None
    (ws.path / SRC_FILE).write_text("// code")
    assert [c.path for c in await ws.changed_files()] == [SRC_FILE, TEST_FILE]
    assert await ws.changed_files(since=first) == [ChangedFile(path=SRC_FILE, status="modified")]


async def test_build_output_is_never_committed(source_repo: Path, tmp_path: Path) -> None:
    # Even if the target repo's .gitignore forgot them, build output and check results stay out of commits.
    (source_repo / ".gitignore").unlink()
    git(source_repo, "add", "-A")
    git(source_repo, "-c", "user.name=T", "-c", "user.email=t@e.invalid", "commit", "-q", "-m", "no ignore")
    ws = await make_ws(source_repo, tmp_path)
    for rel in ("src/Rezerv.Sample/bin/x.dll", "src/Rezerv.Sample/obj/y.json", ".rezerv-results/a/r.trx",
                "tests/Rezerv.Sample.Tests/TestResults/z.trx"):  # fmt: skip
        (ws.path / rel).parent.mkdir(parents=True, exist_ok=True)
        (ws.path / rel).write_text("artifact")
    assert await ws.changed_files() == []
    assert await ws.commit(AgentRole.CODER, "nothing") is None
