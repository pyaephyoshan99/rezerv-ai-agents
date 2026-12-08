"""Per-run workspace: an isolated checkout of the target repo (BUILD_SPEC.md section 7.1).

- Clones the target repo into ``<workspaces_dir>/<run-id>`` and creates ``agent/<run-id>-<slug>``
  from the base branch.
- Records ``base_sha`` at creation. Every diff and changed-file list is against ``base_sha``.
- Commits use ``[agent:<role>] <run-id>: <summary>``.
- The target repo's git hooks never run (``core.hooksPath`` points at an empty location and commits use
  ``--no-verify``), and user/system git config is ignored, so the host's settings can't leak in.
- ``push`` (M5) pushes only the run's own ``agent/<run-id>-…`` branch, to the same name, never forced: a
  remote branch that moved is a ``PushRejectedError``. ``sync_with_remote`` takes in commits a person pushed
  to that branch, fast-forward only. Credentials for both arrive as environment variables for that one git
  command (``auth_env``), never in argv or ``.git/config``.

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


class PushRefusedError(WorkspaceError):
    """The push would break the rules: not the run's own ``agent/*`` branch, or not checked out."""


class PushRejectedError(WorkspaceError):
    """The remote refused the push, for example because its branch has commits we don't have."""


class BranchDivergedError(WorkspaceError):
    """The remote branch cannot be fast-forwarded into the workspace."""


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


async def _git(
    args: list[str], *, cwd: Path, git: GitSettings, auth_env: Mapping[str, str] | None = None
) -> str:
    env = _git_env(git)
    if auth_env:
        env.update(auth_env)
    proc = await asyncio.create_subprocess_exec(
        "git",
        *_GIT_SAFETY,
        *args,
        cwd=cwd,
        env=env,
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
        base_branch: str | None,
        workspaces_dir: Path,
        git: GitSettings,
        auth_env: Mapping[str, str] | None = None,
    ) -> Workspace:
        """Clone ``source`` (local path or URL) and create the run's branch from ``base_branch``.

        ``base_branch=None`` uses the remote's default branch (a GitHub run reads ``.agents/config.yaml``
        from it first, then re-creates the workspace if the config names another base branch).
        """
        validate_run_id(run_id)
        if source.startswith("-") or (base_branch or "").startswith("-"):
            raise WorkspaceError("source and base branch must not start with '-'")
        # git clone runs with cwd=workspaces_dir, so every path it gets must be absolute.
        workspaces_dir = workspaces_dir.resolve()
        if Path(source).exists():  # local path (URLs are passed through unchanged)
            source = str(Path(source).resolve())
        workspaces_dir.mkdir(parents=True, exist_ok=True)
        path = workspaces_dir / run_id
        if path.exists():
            raise WorkspaceExistsError(f"workspace already exists: {path}")

        branch_args = ["--branch", base_branch] if base_branch else []
        await _git(
            ["clone", "--no-hardlinks", "--single-branch", *branch_args, "--", source, str(path)],
            cwd=workspaces_dir,
            git=git,
            auth_env=auth_env,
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
    async def clone_branch(
        cls,
        *,
        source: str,
        path: Path,
        run_id: str,
        branch: str,
        base_sha: str,
        git: GitSettings,
        auth_env: Mapping[str, str] | None = None,
    ) -> Workspace:
        """Re-create a run's workspace from its pushed branch (when the original checkout is gone)."""
        _check_own_branch(run_id, branch)
        if source.startswith("-"):
            raise WorkspaceError("source must not start with '-'")
        path = path.resolve()
        if path.exists():
            raise WorkspaceExistsError(f"workspace already exists: {path}")
        path.parent.mkdir(parents=True, exist_ok=True)
        await _git(
            ["clone", "--no-hardlinks", "--single-branch", "--branch", branch, "--", source, str(path)],
            cwd=path.parent,
            git=git,
            auth_env=auth_env,
        )
        try:
            await _git(["cat-file", "-e", f"{base_sha}^{{commit}}"], cwd=path, git=git)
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

    async def cloned_branch(self) -> str:
        """The remote branch this single-branch clone was made from (``main`` for ``origin/main``)."""
        out = await self._run("for-each-ref", "--format=%(refname:lstrip=3)", "refs/remotes/origin/")
        names = [name for name in out.split() if name and name != "HEAD"]
        if len(names) != 1:
            raise WorkspaceError(f"cannot tell which branch was cloned: {names}")
        return names[0]

    async def is_clean(self) -> bool:
        return not (await self._run("status", "--porcelain", "--untracked-files=all")).strip()

    async def push(self, *, auth_env: Mapping[str, str] | None = None) -> str:
        """Push the run's branch to ``origin`` under the same name. Never forced. Returns the pushed SHA."""
        _check_own_branch(self.run_id, self.branch)
        if await self.current_branch() != self.branch:
            raise PushRefusedError(f"{self.branch} is not checked out in {self.path}")
        ref = f"refs/heads/{self.branch}"
        try:
            await _git(
                ["push", "--porcelain", "--no-verify", "origin", f"{ref}:{ref}"],
                cwd=self.path,
                git=self._git_settings,
                auth_env=auth_env,
            )
        except GitError as exc:
            if "rejected" in exc.output or "non-fast-forward" in exc.output or "fetch first" in exc.output:
                raise PushRejectedError(
                    f"the remote refused the push of {self.branch} (it has commits the workspace doesn't)"
                ) from exc
            raise
        return await self.head_sha()

    async def sync_with_remote(self, *, auth_env: Mapping[str, str] | None = None) -> str:
        """Fast-forward to ``origin``'s copy of the run's branch (commits a person pushed). Returns HEAD."""
        _check_own_branch(self.run_id, self.branch)
        if not await self.is_clean():
            raise WorkspaceError(f"the workspace {self.path} has uncommitted changes")
        await _git(
            ["fetch", "--no-tags", "origin", f"refs/heads/{self.branch}"],
            cwd=self.path,
            git=self._git_settings,
            auth_env=auth_env,
        )
        try:
            await self._run("merge", "--ff-only", "--no-edit", "FETCH_HEAD")
        except GitError as exc:
            raise BranchDivergedError(
                f"{self.branch} on the remote cannot be fast-forwarded into the workspace"
            ) from exc
        return await self.head_sha()

    async def remove(self) -> None:
        await asyncio.to_thread(shutil.rmtree, self.path, True)


def _check_own_branch(run_id: str, branch: str) -> None:
    """Pushes and syncs only ever touch ``agent/<run-id>-<slug>`` (section 14.7)."""
    prefix = f"{BRANCH_PREFIX}{validate_run_id(run_id)}-"
    slug = branch[len(prefix) :]
    if not branch.startswith(prefix) or not slug or slugify(slug) != slug:
        raise PushRefusedError(f"refusing to push {branch!r}: only the run's own {prefix}… branch is allowed")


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


async def run_git(args: list[str], *, cwd: Path, git: GitSettings) -> str:
    """Run one git command with the same isolated environment and safety options as workspace commands."""
    return await _git(args, cwd=cwd, git=git)
