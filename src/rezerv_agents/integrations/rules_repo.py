"""Reading a target repo's rules and opening a rules PR (BUILD_SPEC.md section 9.4).

- GitHub repos (``github.repos``): through the REST contents API, no clone. The rule goes on a new branch
  ``agent/rules-P<id>-<slug>`` made from the repo's ``base_branch``; the PR is opened for a human to merge.
- Local repos (a path, for local runs): a local branch made through a temporary ``git worktree``, so the
  repo's own checkout and working tree are never touched. Nothing is pushed.

Both are idempotent, so an interrupted attempt can simply be retried: an existing branch is reused, the rule
is only appended if the file does not already contain it, and an open PR from the branch is reused.
"""

from __future__ import annotations

import asyncio
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import yaml

from rezerv_agents.agents.rule_drafter import RepoRules, append_rule
from rezerv_agents.config import Settings
from rezerv_agents.domain.repo_config import (
    AGENTS_DIR,
    CONFIG_FILENAME,
    RepoConfig,
    RepoConfigError,
    load_repo_config,
    parse_repo_config,
)
from rezerv_agents.domain.rule_proposal import RuleProposal
from rezerv_agents.integrations.github import GitHubError, PullRequest, RepoFile
from rezerv_agents.rules import RULES_DIR
from rezerv_agents.workspace import BRANCH_PREFIX, GitError, run_git, slugify

RULES_PATH = f"{AGENTS_DIR}/{RULES_DIR}"
RULES_BRANCH_PREFIX = f"{BRANCH_PREFIX}rules-"
MAX_RULE_FILES = 50
_RULE_FILE = re.compile(r"(?P<area>[a-z0-9][a-z0-9_-]{0,63})\.md")


class RulesRepoError(Exception):
    """Reading the rules or opening the rules PR failed."""


@dataclass(frozen=True)
class Snapshot:
    base_branch: str
    rules: RepoRules


@dataclass(frozen=True)
class OpenedPr:
    branch: str
    number: int | None  # None for local repos (a local branch, no PR)
    url: str | None


class GitHubContents(Protocol):
    """The parts of ``integrations.github.GitHubClient`` rules PRs use (a fake in tests)."""

    async def default_branch(self, repo: str) -> str: ...
    async def get_file(self, repo: str, path: str, *, ref: str) -> RepoFile | None: ...
    async def list_dir(self, repo: str, path: str, *, ref: str) -> list[str]: ...
    async def branch_sha(self, repo: str, branch: str) -> str | None: ...
    async def create_branch(self, repo: str, branch: str, *, sha: str) -> None: ...
    async def put_file(
        self, repo: str, path: str, *, text: str, branch: str, message: str, sha: str | None
    ) -> None: ...
    async def find_open_pr(self, repo: str, *, head: str) -> PullRequest | None: ...
    async def create_pr(
        self, repo: str, *, head: str, base: str, title: str, body: str, draft: bool
    ) -> PullRequest: ...


def rules_branch(proposal: RuleProposal, title: str) -> str:
    return f"{RULES_BRANCH_PREFIX}P{proposal.id}-{slugify(title)}"


def is_rules_branch(branch: str) -> bool:
    return branch.startswith(RULES_BRANCH_PREFIX)


def rule_file(area: str) -> str:
    if not _RULE_FILE.fullmatch(f"{area}.md"):
        raise RulesRepoError(f"invalid area name {area!r}")
    return f"{RULES_PATH}/{area}.md"


def commit_message(proposal: RuleProposal, title: str) -> str:
    return f"[agent:rules] Add team rule: {' '.join(title.split())[:100]} (rule proposal #{proposal.id})"


def fenced(text: str) -> str:
    """``text`` in a fenced block that ``text`` cannot close (and where @mentions notify nobody)."""
    longest = max((len(m) for m in re.findall(r"~+", text)), default=0)
    fence = "~" * max(3, longest + 1)
    return f"{fence}\n{text}\n{fence}"


def pr_body(proposal: RuleProposal, markdown: str) -> str:
    origin = f" on {proposal.source_run_id}" if proposal.source_run_id else ""
    return "\n\n".join(
        [
            f"Adds a team rule from rule proposal #{proposal.id} ({proposal.source}{origin}), proposed by "
            f"`{proposal.proposed_by}` and approved by `{proposal.decided_by}` in the Agent Console.",
            "Merging it makes the rule active for every agent run on matching code. "
            "Closing it drops the rule.",
            "**Rule added** (`Status: active`):",
            fenced(markdown),
            "**Original request** (as written):",
            fenced(proposal.text),
            "_Opened by rezerv-agents. A human must review and merge it; the agents never merge._",
        ]
    )


# ------------------------------------------------------------------------------------------- GitHub


class GitHubRules:
    def __init__(self, client: GitHubContents) -> None:
        self._client = client

    async def snapshot(self, repo: str) -> Snapshot:
        try:
            default = await self._client.default_branch(repo)
            config_file = await self._client.get_file(repo, f"{AGENTS_DIR}/{CONFIG_FILENAME}", ref=default)
            if config_file is None:
                raise RulesRepoError(f"{repo} has no {AGENTS_DIR}/{CONFIG_FILENAME} on {default}")
            config = parse_config_text(config_file.text, f"{repo}:{default}")
            base = config.base_branch
            files: dict[str, str] = {}
            for name in (await self._client.list_dir(repo, RULES_PATH, ref=base))[:MAX_RULE_FILES]:
                match = _RULE_FILE.fullmatch(name)
                if match is None:
                    continue
                found = await self._client.get_file(repo, f"{RULES_PATH}/{name}", ref=base)
                if found is not None:
                    files[match.group("area")] = found.text
        except (GitHubError, RepoConfigError) as exc:
            raise RulesRepoError(f"cannot read the rules of {repo}: {exc}") from exc
        return Snapshot(base_branch=base, rules=RepoRules(config=config, files=files))

    async def open_pr(
        self, repo: str, proposal: RuleProposal, *, area: str, title: str, markdown: str
    ) -> OpenedPr:
        branch = rules_branch(proposal, title)
        path = rule_file(area)
        client = self._client
        try:
            base = (await self.snapshot(repo)).base_branch
            if await client.branch_sha(repo, branch) is None:
                base_sha = await client.branch_sha(repo, base)
                if base_sha is None:
                    raise RulesRepoError(f"{repo} has no branch {base}")
                await client.create_branch(repo, branch, sha=base_sha)
            current = await client.get_file(repo, path, ref=branch)
            if current is None or markdown not in current.text:
                await client.put_file(
                    repo,
                    path,
                    text=append_rule(current.text if current else None, markdown),
                    branch=branch,
                    message=commit_message(proposal, title),
                    sha=current.sha if current else None,
                )
            pr = await client.find_open_pr(repo, head=branch) or await client.create_pr(
                repo,
                head=branch,
                base=base,
                title=f"[Agent rules] {title}"[:256],
                body=pr_body(proposal, markdown),
                draft=False,
            )
        except GitHubError as exc:
            raise RulesRepoError(f"cannot open the rules PR on {repo}: {exc}") from exc
        return OpenedPr(branch=branch, number=pr.number, url=pr.url)


# ------------------------------------------------------------------------------------------- local repos


class LocalRules:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    async def snapshot(self, repo: str) -> Snapshot:
        root = Path(repo)
        try:
            config = load_repo_config(root)
            base = config.base_branch
            await self._git(["rev-parse", "--verify", "--quiet", f"refs/heads/{base}^{{commit}}"], root)
            try:
                listing = await self._git(["ls-tree", "--name-only", f"{base}:{RULES_PATH}"], root)
            except GitError:  # no rules directory on the base branch yet
                listing = ""
            files: dict[str, str] = {}
            for name in listing.splitlines()[:MAX_RULE_FILES]:
                match = _RULE_FILE.fullmatch(name.strip())
                if match is not None:
                    files[match.group("area")] = await self._git(
                        ["show", f"{base}:{RULES_PATH}/{name}"], root
                    )
        except (RepoConfigError, GitError) as exc:
            raise RulesRepoError(f"cannot read the rules of {repo}: {exc}") from exc
        return Snapshot(base_branch=base, rules=RepoRules(config=config, files=files))

    async def open_pr(
        self, repo: str, proposal: RuleProposal, *, area: str, title: str, markdown: str
    ) -> OpenedPr:
        root = Path(repo)
        branch = rules_branch(proposal, title)
        path = rule_file(area)
        scratch = Path(tempfile.mkdtemp(prefix="rezerv-rules-"))
        tree = scratch / "tree"
        try:
            base = (await self.snapshot(repo)).base_branch
            exists = await self._branch_exists(root, branch)
            add = (
                ["worktree", "add", str(tree), branch]
                if exists
                else ["worktree", "add", "-b", branch, str(tree), base]
            )
            await self._git(add, root)
            try:
                target = tree / path
                current = target.read_text(encoding="utf-8") if target.is_file() else None
                if current is None or markdown not in current:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(append_rule(current, markdown), encoding="utf-8")
                    await self._git(["add", "--", path], tree)
                    await self._git(["commit", "-m", commit_message(proposal, title)], tree)
            finally:
                await self._git(["worktree", "remove", "--force", str(tree)], root)
        except (GitError, OSError) as exc:
            raise RulesRepoError(f"cannot create the rules branch in {repo}: {exc}") from exc
        finally:
            await asyncio.to_thread(shutil.rmtree, scratch, True)
        return OpenedPr(branch=branch, number=None, url=None)

    async def _branch_exists(self, root: Path, branch: str) -> bool:
        try:
            await self._git(["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], root)
        except GitError:
            return False
        return True

    async def _git(self, args: list[str], cwd: Path) -> str:
        return await run_git(args, cwd=cwd, git=self._settings.git)


# ------------------------------------------------------------------------------------------- dispatch


class RulesRepos:
    """GitHub for configured GitHub repos, local git for paths."""

    def __init__(self, settings: Settings, github: GitHubContents | None) -> None:
        self._settings = settings
        self._github = GitHubRules(github) if github is not None else None
        self._local = LocalRules(settings)

    def _for(self, repo: str) -> GitHubRules | LocalRules:
        if self._settings.github.is_github_repo(repo):
            if self._github is None:
                raise RulesRepoError(f"{repo} is a GitHub repo, but GitHub credentials are not set")
            return self._github
        return self._local

    async def snapshot(self, repo: str) -> Snapshot:
        return await self._for(repo).snapshot(repo)

    async def open_pr(
        self, repo: str, proposal: RuleProposal, *, area: str, title: str, markdown: str
    ) -> OpenedPr:
        return await self._for(repo).open_pr(repo, proposal, area=area, title=title, markdown=markdown)


def parse_config_text(text: str, source: str) -> RepoConfig:
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise RepoConfigError(f"{source}: invalid YAML ({exc})") from exc
    return parse_repo_config(data, source=source)
