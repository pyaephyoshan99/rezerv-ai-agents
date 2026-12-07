"""Per-run workspace: an isolated checkout of the target repo (BUILD_SPEC.md section 7.1).

- Clones the target repo into ``<workspaces_dir>/<run-id>`` and creates ``agent/<run-id>-<slug>``
  from the base branch.
- Records ``base_sha`` at creation. Every diff and changed-file list is against ``base_sha``.
- Commits use ``[agent:<role>] <run-id>: <summary>``.
- The target repo's git hooks never run (``core.hooksPath`` points at an empty location and commits use
  ``--no-verify``), and user/system git config is ignored, so the host's settings can't leak in.
- Pushing is not implemented here; it arrives in M5 and is restricted to the run's own ``agent/*`` branch.

Git is invoked with a fixed argv through ``create_subprocess_exec`` (no shell). This is separate from the
agent command allowlist: agents can never run git.
"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from rezerv_agents.config import AgentRole, GitSettings

RUN_ID_PATTERN = re.compile(r"^R-\d{4,}$")
BRANCH_PREFIX = "agent/"
_SLUG_MAX = 40
_SUMMARY_MAX = 100

ChangeStatus = Literal["added", "modified", "deleted", "renamed", "other"]
_STATUS: Mapping[str, ChangeStatus] = {"A": "added", "M": "modified", "D": "deleted", "R": "renamed"}


class WorkspaceError(Exception):
    """Base class for workspace failures."""


class GitError(WorkspaceError):
    def __init__(self, args: list[str], returncode: int, output: str) -> None:
        super().__init__(f"git {' '.join(args)} failed ({returncode}): {output.strip()[:2000]}")
        self.returncode = returncode
        self.output = output


class InvalidRunIdError(WorkspaceError):
    pass


class WorkspaceExistsError(WorkspaceError):
    pass


@dataclass(frozen=True)
class ChangedFile:
    path: str
    status: ChangeStatus


def validate_run_id(run_id: str) -> str:
    if not RUN_ID_PATTERN.fullmatch(run_id):
        raise InvalidRunIdError(f"invalid run id {run_id!r}; expected e.g. R-0142")
    return run_id


def slugify(text: str) -> str:
    """Lowercase ASCII slug, safe in a git branch name. Never empty."""
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    slug = slug[:_SLUG_MAX].rstrip("-")
    return slug or "task"


def branch_name(run_id: str, title: str) -> str:
    return f"{BRANCH_PREFIX}{validate_run_id(run_id)}-{slugify(title)}"


def commit_message(role: AgentRole, run_id: str, summary: str) -> str:
    one_line = " ".join(summary.split())[:_SUMMARY_MAX] or "no summary"
    return f"[agent:{role.value}] {validate_run_id(run_id)}: {one_line}"


def _git_env(git: GitSettings) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_NAME": git.author_name,
        "GIT_AUTHOR_EMAIL": git.author_email,
        "GIT_COMMITTER_NAME": git.author_name,
        "GIT_COMMITTER_EMAIL": git.author_email,
        "LC_ALL": "C",
    }
    if "HOME" in os.environ:
        env["HOME"] = os.environ["HOME"]
    return env


# Applied to every git invocation.
_GIT_SAFETY = [
    "-c", f"core.hooksPath={os.devnull}",
    "-c", "core.fsmonitor=false",
    "-c", "commit.gpgsign=false",
    "-c", "protocol.ext.allow=never",
]  # fmt: skip


async def _git(args: list[str], *, cwd: Path, git: GitSettings) -> str:
    proc = await asyncio.create_subprocess_exec(
        "git",
        *_GIT_SAFETY,
        *args,
        cwd=cwd,
        env=_git_env(git),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate()
    if proc.returncode != 0:
        raise GitError(args, proc.returncode or -1, err.decode("utf-8", "replace"))
    return out.decode("utf-8", "replace")


# Never committed from a workspace, even if the target repo's .gitignore misses them.
LOCAL_EXCLUDES = ("bin/", "obj/", "TestResults/", ".rezerv-results/")


def _exclude_build_output(path: Path) -> None:
    exclude = path / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    existing = exclude.read_text(encoding="utf-8") if exclude.is_file() else ""
    lines = "".join(f"{entry}\n" for entry in LOCAL_EXCLUDES)
    exclude.write_text(existing.rstrip("\n") + ("\n" if existing.strip() else "") + lines, encoding="utf-8")


class Workspace:
    """An isolated checkout for one run.

    Create with ``Workspace.create``; reopen with ``Workspace.open``.
    """

    def __init__(self, *, path: Path, run_id: str, branch: str, base_sha: str, git: GitSettings) -> None:
        self.path = path
        self.run_id = validate_run_id(run_id)
        self.branch = branch
        self.base_sha = base_sha
        self._git_settings = git

    @classmethod
    async def create(
        cls,
        *,
        source: str,
        run_id: str,
        title: str,
        base_branch: str,
        workspaces_dir: Path,
        git: GitSettings,
    ) -> Workspace:
        """Clone ``source`` (local path or URL) and create the run's branch from ``base_branch``."""
        validate_run_id(run_id)
        if source.startswith("-") or base_branch.startswith("-"):
            raise WorkspaceError("source and base branch must not start with '-'")
        # git clone runs with cwd=workspaces_dir, so every path it gets must be absolute.
        workspaces_dir = workspaces_dir.resolve()
        if Path(source).exists():  # local path (URLs are passed through unchanged)
            source = str(Path(source).resolve())
        workspaces_dir.mkdir(parents=True, exist_ok=True)
        path = workspaces_dir / run_id
        if path.exists():
            raise WorkspaceExistsError(f"workspace already exists: {path}")

        await _git(
            ["clone", "--no-hardlinks", "--single-branch", "--branch", base_branch, "--", source, str(path)],
            cwd=workspaces_dir,
            git=git,
        )
        try:
            base_sha = (await _git(["rev-parse", "HEAD"], cwd=path, git=git)).strip()
            branch = branch_name(run_id, title)
            await _git(["checkout", "-q", "-b", branch], cwd=path, git=git)
            _exclude_build_output(path)
        except Exception:
            shutil.rmtree(path, ignore_errors=True)
            raise
        return cls(path=path, run_id=run_id, branch=branch, base_sha=base_sha, git=git)

    @classmethod
    def open(cls, *, path: Path, run_id: str, branch: str, base_sha: str, git: GitSettings) -> Workspace:
        """Reattach to an existing workspace (e.g. when a run resumes)."""
        if not (path / ".git").is_dir():
            raise WorkspaceError(f"not a workspace: {path}")
        return cls(path=path, run_id=run_id, branch=branch, base_sha=base_sha, git=git)

    async def _run(self, *args: str) -> str:
        return await _git(list(args), cwd=self.path, git=self._git_settings)

    async def _stage_all(self) -> None:
        await self._run("add", "-A")

    async def head_sha(self) -> str:
        return (await self._run("rev-parse", "HEAD")).strip()

    async def current_branch(self) -> str:
        return (await self._run("rev-parse", "--abbrev-ref", "HEAD")).strip()

    async def diff(self) -> str:
        """Unified diff of the working tree (including new files) against ``base_sha``."""
        await self._stage_all()
        return await self._run(
            "diff", "--cached", "--no-color", "--no-ext-diff", "--no-textconv", self.base_sha
        )

    async def changed_files(self, since: str | None = None) -> list[ChangedFile]:
        """Files added, modified, deleted or renamed relative to ``since`` (default ``base_sha``)."""
        await self._stage_all()
        out = await self._run(
            "diff", "--cached", "--name-status", "-z", "--no-renames", since or self.base_sha
        )
        fields = [f for f in out.split("\0") if f]
        changes: list[ChangedFile] = []
        for status, path in zip(fields[::2], fields[1::2], strict=True):
            changes.append(ChangedFile(path=path, status=_STATUS.get(status[:1], "other")))
        return changes

    async def commit(self, role: AgentRole, summary: str) -> str | None:
        """Commit all changes. Returns the new commit SHA, or None if there was nothing to commit."""
        await self._stage_all()
        staged = await self._run("diff", "--cached", "--name-only")
        if not staged.strip():
            return None
        await self._run("commit", "-q", "--no-verify", "-m", commit_message(role, self.run_id, summary))
        return await self.head_sha()

    async def remove(self) -> None:
        await asyncio.to_thread(shutil.rmtree, self.path, True)


def next_run_id(*dirs: Path) -> str:
    """Next free ``R-NNNN`` across the given directories (entries named ``R-NNNN`` or ``R-NNNN-*``).

    A stopgap for the CLI milestones; from M4 run IDs come from the database.
    """
    highest = 0
    pattern = re.compile(r"^R-(\d{4,})")
    for directory in dirs:
        if not directory.is_dir():
            continue
        for entry in directory.iterdir():
            m = pattern.match(entry.name)
            if m is not None:
                highest = max(highest, int(m.group(1)))
    return f"R-{highest + 1:04d}"
