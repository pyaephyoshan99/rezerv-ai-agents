"""The copy of the target repo one eval task runs on (BUILD_SPEC.md M8).

For each task the repo is cloned into the eval's own folder and checked out at the task's ``base`` commit.
Then today's ``.agents/`` setup (config, AGENTS.md, evals) from the repo's base branch is copied in, with the
chosen rule set as ``.agents/rules``, and committed. That commit is what the pipeline clones as its base, so
the setup and the rules are never part of the agent's diff. The copy has no remote, so nothing can be pushed
from it, and the target repo itself is only read.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from rezerv_agents.config import GitSettings
from rezerv_agents.domain.repo_config import AGENTS_DIR, CONFIG_FILENAME, RepoConfig, RepoConfigError
from rezerv_agents.evals.tasks import EvalTask
from rezerv_agents.integrations.rules_repo import RULES_PATH, parse_config_text
from rezerv_agents.workspace import GitError, run_git

_RULE_FILE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}\.md")
_REF = re.compile(r"[A-Za-z0-9._/-]{1,200}")


class EvalSourceError(Exception):
    """The target repo, a ref or a commit could not be read."""


@dataclass(frozen=True)
class RuleSet:
    """A complete ``.agents/rules`` folder: file name (``<area>.md``) -> text."""

    name: str
    files: dict[str, str]

    def __post_init__(self) -> None:
        for name in self.files:
            if not _RULE_FILE.fullmatch(name):
                raise EvalSourceError(f"rule set {self.name}: invalid rule file name {name!r}")


class SourceRepo:
    """Read-only git access to the target repo (a local path)."""

    def __init__(self, path: Path, git: GitSettings) -> None:
        self.path = path.resolve()
        self._git_settings = git

    async def git(self, *args: str) -> str:
        return await run_git(list(args), cwd=self.path, git=self._git_settings)

    async def commit(self, ref: str) -> str:
        """The full SHA ``ref`` names. Refuses option-like or odd refs."""
        if not _REF.fullmatch(ref) or ref.startswith("-") or ".." in ref:
            raise EvalSourceError(f"invalid git ref: {ref!r}")
        try:
            return (await self.git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")).strip()
        except GitError as exc:
            raise EvalSourceError(f"{self.path}: no commit {ref!r}") from exc

    async def show(self, commit: str, path: str) -> str | None:
        try:
            return await self.git("show", f"{commit}:{path}")
        except GitError:
            return None

    async def list_dir(self, commit: str, path: str) -> list[str]:
        try:
            out = await self.git("ls-tree", "--name-only", f"{commit}:{path}")
        except GitError:
            return []
        return [line.strip() for line in out.splitlines() if line.strip()]

    async def config(self, commit: str) -> RepoConfig:
        text = await self.show(commit, f"{AGENTS_DIR}/{CONFIG_FILENAME}")
        if text is None:
            raise EvalSourceError(f"{self.path}: no {AGENTS_DIR}/{CONFIG_FILENAME} at {commit[:12]}")
        try:
            return parse_config_text(text, f"{self.path}@{commit[:12]}")
        except RepoConfigError as exc:
            raise EvalSourceError(str(exc)) from exc

    async def rule_set(self, commit: str, name: str) -> RuleSet:
        files = {}
        for entry in await self.list_dir(commit, RULES_PATH):
            if _RULE_FILE.fullmatch(entry):
                text = await self.show(commit, f"{RULES_PATH}/{entry}")
                if text is not None:
                    files[entry] = text
        return RuleSet(name=name, files=files)

    async def changed_files(self, base: str, fix: str) -> list[str]:
        out = await self.git("diff", "--name-only", "--no-renames", base, fix)
        return [line for line in out.splitlines() if line]


def rule_set_from_dir(path: Path, name: str | None = None) -> RuleSet:
    if not path.is_dir():
        raise EvalSourceError(f"rule set folder not found: {path}")
    files = {p.name: p.read_text(encoding="utf-8") for p in sorted(path.glob("*.md")) if p.is_file()}
    return RuleSet(name=name or path.name, files=files)


async def prepare_source(
    *,
    source: SourceRepo,
    task: EvalTask,
    setup_commit: str,
    base_branch: str,
    rules: RuleSet,
    dest: Path,
    git: GitSettings,
) -> Path:
    """Make ``dest``: the repo at ``task.base`` plus today's ``.agents/`` and ``rules`` on ``base_branch``."""
    if dest.exists():
        raise EvalSourceError(f"eval folder already exists: {dest}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    base = await source.commit(task.base)
    clone = ["clone", "--quiet", "--no-hardlinks", "--no-checkout", "--", str(source.path), str(dest)]
    await run_git(clone, cwd=dest.parent, git=git)

    async def here(*args: str) -> str:
        return await run_git(list(args), cwd=dest, git=git)

    await here("checkout", "--quiet", "-B", base_branch, base)
    await here("remote", "remove", "origin")
    await here("rm", "-r", "-q", "--ignore-unmatch", "--", AGENTS_DIR)
    await here("checkout", setup_commit, "--", AGENTS_DIR)
    await here("rm", "-r", "-q", "--ignore-unmatch", "--", RULES_PATH)
    rules_dir = dest / RULES_PATH
    rules_dir.mkdir(parents=True, exist_ok=True)
    for name, text in rules.files.items():
        (rules_dir / name).write_text(text, encoding="utf-8")
    await here("add", "-A", "--", AGENTS_DIR)
    message = f"[eval] {task.id}: .agents from {setup_commit[:12]}, rule set {rules.name}"
    await here("commit", "--quiet", "--allow-empty", "-m", message)
    return dest
