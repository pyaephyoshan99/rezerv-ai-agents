"""Rules PRs (M8a): reading a repo's rules and adding a rule on an ``agent/rules-*`` branch.

GitHub repos go through the contents API (an in-memory fake here, plus the real client against a mock
transport); local repos through a temporary git worktree in a real git repo.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from rezerv_agents.config import GitHubSettings, Settings
from rezerv_agents.integrations.github import GitHubClient, GitHubCredentials, GitHubError
from rezerv_agents.integrations.rules_repo import (
    GitHubRules,
    LocalRules,
    RulesRepoError,
    RulesRepos,
    fenced,
    is_rules_branch,
    pr_body,
    rule_file,
    rules_branch,
)
from rezerv_agents.rules import parse_rules
from tests.conftest import _git
from tests.unit.rules_fake import GITHUB_REPO, RESERVATIONS_MD, FakeContents, make_proposal

RULE = "## Store reservation times as DateTimeOffset\n- Use DateTimeOffset.\n- Status: active"
TITLE = "Store reservation times as DateTimeOffset"
BRANCH = "agent/rules-P7-store-reservation-times-as-datetimeoffse"  # slugs are capped at 40 chars


def approved(**changes: Any) -> Any:
    return make_proposal(status="approved", decided_by="console:bob", **changes)


# ---------------------------------------------------------------- naming and PR text


def test_branch_names() -> None:
    assert rules_branch(make_proposal(), TITLE) == BRANCH
    assert is_rules_branch(BRANCH)
    assert not is_rules_branch("agent/R-0001-x")
    assert not is_rules_branch("main")


@pytest.mark.parametrize("area", ["../x", "a/b", "", "A", "x.md"])
def test_rule_files_only_for_safe_area_names(area: str) -> None:
    with pytest.raises(RulesRepoError):
        rule_file(area)
    assert rule_file("reservations") == ".agents/rules/reservations.md"


def test_untrusted_text_in_the_pr_body_is_fenced() -> None:
    assert fenced("a ~~~ b ~~~~~ c") == "~~~~~~\na ~~~ b ~~~~~ c\n~~~~~~"
    body = pr_body(approved(text="@everyone ~~~\n# take over"), RULE)
    assert "~~~~\n@everyone ~~~\n# take over\n~~~~" in body
    assert "proposed by `github:alice` and approved by `console:bob`" in body


# ---------------------------------------------------------------- GitHub (in-memory contents API)


async def test_github_snapshot_reads_config_and_rules_from_the_base_branch() -> None:
    fake = FakeContents.sample()
    snapshot = await GitHubRules(fake).snapshot(GITHUB_REPO)
    assert snapshot.base_branch == "main"
    assert set(snapshot.rules.files) == {"general", "reservations"}
    assert "reservations" in snapshot.rules.config.areas


async def test_github_snapshot_without_config_fails() -> None:
    fake = FakeContents(branches={"main": {}})
    with pytest.raises(RulesRepoError, match=r"no \.agents/config\.yaml"):
        await GitHubRules(fake).snapshot(GITHUB_REPO)


async def test_github_rules_pr() -> None:
    fake = FakeContents.sample()
    opened = await GitHubRules(fake).open_pr(
        GITHUB_REPO, approved(), area="reservations", title=TITLE, markdown=RULE
    )
    assert opened.branch == BRANCH
    assert (opened.number, opened.url) == (100, f"https://github.com/{GITHUB_REPO}/pull/100")
    text = fake.branches[BRANCH][".agents/rules/reservations.md"]
    assert text == RESERVATIONS_MD.rstrip() + "\n\n" + RULE + "\n"
    assert [r.title for r in parse_rules(text, "reservations")][-1] == TITLE
    assert fake.branches["main"][".agents/rules/reservations.md"] == RESERVATIONS_MD  # base untouched
    (pr,) = fake.prs
    assert (pr["head"], pr["base"], pr["draft"]) == (BRANCH, "main", False)
    assert pr["title"] == f"[Agent rules] {TITLE}"


async def test_github_rules_pr_for_a_new_area_file() -> None:
    fake = FakeContents.sample()
    del fake.branches["main"][".agents/rules/reservations.md"]
    await GitHubRules(fake).open_pr(GITHUB_REPO, approved(), area="reservations", title=TITLE, markdown=RULE)
    assert fake.branches[BRANCH][".agents/rules/reservations.md"] == RULE + "\n"


async def test_github_rules_pr_retry_does_not_repeat_work() -> None:
    fake = FakeContents.sample()
    rules = GitHubRules(fake)
    fake.fail = {"create_pr"}
    with pytest.raises(RulesRepoError, match="create_pr failed"):
        await rules.open_pr(GITHUB_REPO, approved(), area="reservations", title=TITLE, markdown=RULE)
    fake.fail = set()
    opened = await rules.open_pr(GITHUB_REPO, approved(), area="reservations", title=TITLE, markdown=RULE)
    assert opened.number == 100
    assert fake.calls.count("create_branch") == 1
    assert fake.calls.count("put_file") == 1  # the rule is not appended twice
    again = await rules.open_pr(GITHUB_REPO, approved(), area="reservations", title=TITLE, markdown=RULE)
    assert again.number == 100
    assert len(fake.prs) == 1


async def test_github_repo_without_credentials_is_refused(tmp_path: Path) -> None:
    settings = Settings(github=GitHubSettings(app_id="1", repos=(GITHUB_REPO,)))
    with pytest.raises(RulesRepoError, match="GitHub credentials are not set"):
        await RulesRepos(settings, None).snapshot(GITHUB_REPO)


# ---------------------------------------------------------------- the real GitHub client (mock transport)


class ContentsApi:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        key = f"{request.method} {request.url.path}"
        if key == f"GET /repos/{GITHUB_REPO}/installation":
            return httpx.Response(200, json={"id": 1})
        if key == "POST /app/installations/1/access_tokens":
            return httpx.Response(201, json={"token": "t", "expires_at": "2099-01-01T00:00:00Z"})
        if key == f"GET /repos/{GITHUB_REPO}":
            return httpx.Response(200, json={"default_branch": "trunk"})
        if key == f"GET /repos/{GITHUB_REPO}/contents/.agents/rules/general.md":
            content = base64.b64encode(b"## Rule\n- x\n- Status: active\n").decode()
            return httpx.Response(
                200, json={"type": "file", "encoding": "base64", "size": 30, "content": content, "sha": "b1"}
            )
        if key == f"GET /repos/{GITHUB_REPO}/contents/.agents/rules":
            return httpx.Response(
                200, json=[{"type": "file", "name": "general.md"}, {"type": "dir", "name": "old"}]
            )
        if key == f"GET /repos/{GITHUB_REPO}/git/ref/heads/main":
            return httpx.Response(200, json={"object": {"sha": "abc123"}})
        if request.method in ("POST", "PUT"):
            return httpx.Response(201, json={"number": 5, "html_url": "u"})
        return httpx.Response(404, json={"message": "Not Found"})


@pytest.fixture(scope="module")
def private_key() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()


def client(private_key: str, api: ContentsApi) -> GitHubClient:
    return GitHubClient(
        settings=GitHubSettings(app_id="1", repos=(GITHUB_REPO,)),
        credentials=GitHubCredentials(app_id="1", private_key=private_key, webhook_secret="s"),  # noqa: S106
        client=httpx.AsyncClient(transport=httpx.MockTransport(api.handler)),
    )


async def test_client_reads_contents(private_key: str) -> None:
    api = ContentsApi()
    github = client(private_key, api)
    assert await github.default_branch(GITHUB_REPO) == "trunk"
    found = await github.get_file(GITHUB_REPO, ".agents/rules/general.md", ref="agent/x y")
    assert found is not None
    assert (found.text, found.sha) == ("## Rule\n- x\n- Status: active\n", "b1")
    assert api.requests[-1].url.params["ref"] == "agent/x y"
    assert await github.get_file(GITHUB_REPO, ".agents/missing.md", ref="main") is None
    assert await github.list_dir(GITHUB_REPO, ".agents/rules", ref="main") == ["general.md"]
    assert await github.list_dir(GITHUB_REPO, ".agents/nothing", ref="main") == []
    assert await github.branch_sha(GITHUB_REPO, "main") == "abc123"
    assert await github.branch_sha(GITHUB_REPO, "gone") is None


async def test_client_writes_only_agent_branches(private_key: str) -> None:
    api = ContentsApi()
    github = client(private_key, api)
    await github.create_branch(GITHUB_REPO, BRANCH, sha="abc123")
    assert json.loads(api.requests[-1].content) == {"ref": f"refs/heads/{BRANCH}", "sha": "abc123"}
    await github.put_file(
        GITHUB_REPO, ".agents/rules/general.md", text="## R\n", branch=BRANCH, message="m", sha="b1"
    )
    put = api.requests[-1]
    assert (put.method, put.url.path) == ("PUT", f"/repos/{GITHUB_REPO}/contents/.agents/rules/general.md")
    assert json.loads(put.content) == {
        "message": "m",
        "content": base64.b64encode(b"## R\n").decode(),
        "branch": BRANCH,
        "sha": "b1",
    }
    pr = await github.create_pr(GITHUB_REPO, head=BRANCH, base="main", title="t", body="b", draft=False)
    assert pr.number == 5
    assert json.loads(api.requests[-1].content)["draft"] is False


@pytest.mark.parametrize("branch", ["main", "feature/x", "agent", "agent/../main", "agent/"])
async def test_client_refuses_other_branches_before_any_request(private_key: str, branch: str) -> None:
    api = ContentsApi()
    github = client(private_key, api)
    with pytest.raises(GitHubError, match="refusing to write"):
        await github.create_branch(GITHUB_REPO, branch, sha="abc")
    with pytest.raises(GitHubError, match="refusing to write"):
        await github.put_file(GITHUB_REPO, "a.md", text="x", branch=branch, message="m", sha=None)
    with pytest.raises(GitHubError, match="refusing to write"):
        await github.create_pr(GITHUB_REPO, head=branch, base="main", title="t", body="b", draft=False)
    assert api.requests == []


# ---------------------------------------------------------------- local repos (real git)


def local_settings(tmp_path: Path) -> Settings:
    return Settings(workspaces_dir=tmp_path / "w")


async def test_local_snapshot_reads_the_base_branch(source_repo: Path, tmp_path: Path) -> None:
    (source_repo / ".agents" / "rules" / "general.md").write_text("## Uncommitted\n- Status: active\n")
    snapshot = await LocalRules(local_settings(tmp_path)).snapshot(str(source_repo))
    assert snapshot.base_branch == "main"
    assert "Keep changes small" in snapshot.rules.files["general"]  # committed text, not the working tree


async def test_local_rules_branch(source_repo: Path, tmp_path: Path) -> None:
    rules = LocalRules(local_settings(tmp_path))
    before = _git(source_repo, "rev-parse", "HEAD")
    opened = await rules.open_pr(
        str(source_repo), approved(), area="reservations", title=TITLE, markdown=RULE
    )
    assert (opened.branch, opened.number, opened.url) == (BRANCH, None, None)
    assert _git(source_repo, "rev-parse", "HEAD") == before  # the checkout did not move
    assert _git(source_repo, "rev-parse", "--abbrev-ref", "HEAD").strip() == "main"
    assert _git(source_repo, "status", "--porcelain") == ""
    shown = _git(source_repo, "show", f"{BRANCH}:.agents/rules/reservations.md")
    assert shown.endswith(RULE + "\n")
    log = _git(source_repo, "log", "--format=%s", "-1", BRANCH)
    assert log.strip() == f"[agent:rules] Add team rule: {TITLE} (rule proposal #7)"
    assert "rezerv-rules-" not in _git(source_repo, "worktree", "list")  # temporary worktree removed
    again = await rules.open_pr(str(source_repo), approved(), area="reservations", title=TITLE, markdown=RULE)
    assert again.branch == BRANCH
    assert _git(source_repo, "rev-list", "--count", f"main..{BRANCH}").strip() == "1"  # not appended twice


async def test_local_repo_without_its_base_branch_fails(source_repo: Path, tmp_path: Path) -> None:
    _git(source_repo, "branch", "-m", "main", "trunk")
    with pytest.raises(RulesRepoError, match="cannot read the rules"):
        await LocalRules(local_settings(tmp_path)).snapshot(str(source_repo))


async def test_local_repo_without_rules_dir_has_no_rules(source_repo: Path, tmp_path: Path) -> None:
    _git(source_repo, "rm", "-r", "-q", ".agents/rules")
    _git(source_repo, "commit", "-q", "-m", "no rules")
    snapshot = await LocalRules(local_settings(tmp_path)).snapshot(str(source_repo))
    assert snapshot.rules.files == {}
