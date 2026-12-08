"""Test helpers for rule proposals (M8a): proposals, drafts, and an in-memory GitHub contents API."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from rezerv_agents.agents.rule_drafter import RepoRules
from rezerv_agents.domain.repo_config import load_repo_config
from rezerv_agents.domain.rule_proposal import RuleProposal
from rezerv_agents.integrations.github import GitHubError, PullRequest, RepoFile
from tests.conftest import SAMPLE_REPO

GITHUB_REPO = "acme/sandbox"
CONFIG_YAML = (SAMPLE_REPO / ".agents" / "config.yaml").read_text()
GENERAL_MD = (SAMPLE_REPO / ".agents" / "rules" / "general.md").read_text()
RESERVATIONS_MD = (SAMPLE_REPO / ".agents" / "rules" / "reservations.md").read_text()


def sample_rules() -> RepoRules:
    return RepoRules(
        config=load_repo_config(SAMPLE_REPO),
        files={"general": GENERAL_MD, "reservations": RESERVATIONS_MD},
    )


def make_proposal(**changes: Any) -> RuleProposal:
    data: dict[str, Any] = {
        "id": 7,
        "repo": GITHUB_REPO,
        "area": None,
        "text": "Use DateTimeOffset for reservation times, plain DateTime lost the offset in R-0001.",
        "source": "remember",
        "source_run_id": "R-0001",
        "proposed_by": "github:alice",
        "status": "proposed",
        "draft": None,
        "rule_markdown": None,
        "draft_attempts": 1,
        "last_error": None,
        "decided_by": None,
        "decided_at": None,
        "decision_note": None,
        "eval_result": None,
        "pr_number": None,
        "pr_url": None,
        "pr_branch": None,
        "pr_attempts": 0,
        "created_at": datetime(2026, 12, 8, 9, 0, tzinfo=UTC),
        "updated_at": datetime(2026, 12, 8, 9, 0, tzinfo=UTC),
    }
    data.update(changes)
    return RuleProposal.model_validate(data)


def draft_dict(**changes: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "is_rule": True,
        "title": "Store reservation times as DateTimeOffset",
        "bullets": ["Use DateTimeOffset for reservation start and end times; never DateTime."],
        "why": "Plain DateTime lost the venue's offset.",
        "area": "reservations",
        "applies_to": ["src/Rezerv.Sample/Reservations/**"],
        "duplicate_of": None,
        "reason": "A lasting convention for reservation code.",
    }
    data.update(changes)
    return data


@dataclass
class FakeContents:
    """An in-memory GitHub repo behind the ``GitHubContents`` protocol. Branch -> {path: text}."""

    default: str = "main"
    branches: dict[str, dict[str, str]] = field(default_factory=dict)
    prs: list[dict[str, Any]] = field(default_factory=list)
    calls: list[str] = field(default_factory=list)
    fail: set[str] = field(default_factory=set)  # method names that raise GitHubError(500)

    @classmethod
    def sample(cls) -> FakeContents:
        files = {
            ".agents/config.yaml": CONFIG_YAML,
            ".agents/rules/general.md": GENERAL_MD,
            ".agents/rules/reservations.md": RESERVATIONS_MD,
            "README.md": "x",
        }
        return cls(branches={"main": files})

    def _call(self, name: str) -> None:
        self.calls.append(name)
        if name in self.fail:
            raise GitHubError(f"{name} failed", status=500)

    async def default_branch(self, repo: str) -> str:
        self._call("default_branch")
        return self.default

    async def get_file(self, repo: str, path: str, *, ref: str) -> RepoFile | None:
        self._call("get_file")
        text = self.branches.get(ref, {}).get(path)
        return None if text is None else RepoFile(path=path, text=text, sha=f"sha-{len(text)}")

    async def list_dir(self, repo: str, path: str, *, ref: str) -> list[str]:
        self._call("list_dir")
        prefix = path.rstrip("/") + "/"
        return sorted(
            p[len(prefix) :]
            for p in self.branches.get(ref, {})
            if p.startswith(prefix) and "/" not in p[len(prefix) :]
        )

    async def branch_sha(self, repo: str, branch: str) -> str | None:
        self._call("branch_sha")
        return f"commit-{branch}" if branch in self.branches else None

    async def create_branch(self, repo: str, branch: str, *, sha: str) -> None:
        self._call("create_branch")
        assert branch.startswith("agent/")
        source = sha.removeprefix("commit-")
        self.branches[branch] = dict(self.branches[source])

    async def put_file(
        self, repo: str, path: str, *, text: str, branch: str, message: str, sha: str | None
    ) -> None:
        self._call("put_file")
        assert branch.startswith("agent/")
        current = self.branches[branch].get(path)
        assert (sha is None) == (current is None), "the blob SHA must be sent to update a file"
        self.branches[branch][path] = text

    async def find_open_pr(self, repo: str, *, head: str) -> PullRequest | None:
        self._call("find_open_pr")
        for pr in self.prs:
            if pr["head"] == head:
                return PullRequest(number=pr["number"], url=pr["url"])
        return None

    async def create_pr(
        self, repo: str, *, head: str, base: str, title: str, body: str, draft: bool
    ) -> PullRequest:
        self._call("create_pr")
        number = 100 + len(self.prs)
        url = f"https://github.com/{repo}/pull/{number}"
        self.prs.append(
            {
                "head": head,
                "base": base,
                "title": title,
                "body": body,
                "draft": draft,
                "number": number,
                "url": url,
            }
        )
        return PullRequest(number=number, url=url)
