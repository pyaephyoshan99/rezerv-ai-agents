"""The CLI with GitHub (M5): `run --repo owner/name` to a draft PR, credentials checked before any work, and
the webhook endpoint that `serve` runs. GitHub's API is ``FakeGitHub`` (an httpx mock transport); its git
remote is a local bare repo."""

from __future__ import annotations

import hashlib
import hmac
import json
import socket
from pathlib import Path

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine
from typer.testing import CliRunner

from rezerv_agents.cli import Agents, AppContext, _agent_services, app
from rezerv_agents.config import GitHubSettings, Settings
from rezerv_agents.db.store import RunStore
from rezerv_agents.integrations.github import GitHubCredentials
from rezerv_agents.runtime.fake import FakeRuntime
from tests.conftest import _git
from tests.unit import test_pipeline as tp
from tests.unit.test_github_client import FakeGitHub

runner = CliRunner()
REPO = "acme/sandbox"
SECRET = "webhook-secret-for-tests"  # noqa: S105 - fake


@pytest.fixture(scope="module")
def private_key() -> str:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()


def _settings(tmp_path: Path, database_url: str, remotes: Path) -> Settings:
    return Settings(
        workspaces_dir=tmp_path / "ws",
        runs_dir=tmp_path / "runs",
        transcripts_dir=tmp_path / "t",
        database_url=database_url,
        github=GitHubSettings(
            app_id="12345", repos=(REPO,), allowed_users=("alice",), git_url=f"file://{remotes}"
        ),
    )


@pytest.fixture
def remotes(source_repo: Path, tmp_path: Path) -> Path:
    root = tmp_path / "remotes"
    (root / "acme").mkdir(parents=True)
    _git(tmp_path, "clone", "-q", "--bare", str(source_repo), str(root / "acme" / "sandbox.git"))
    return root


def _task_file(tmp_path: Path) -> Path:
    task_file = tmp_path / "task.md"
    task_file.write_text("# Bookings crossing midnight fail\n\nA reservation from 23:00 to 01:00 throws.\n")
    return task_file


def test_run_on_a_github_repo_opens_a_draft_pr(
    remotes: Path, tmp_path: Path, pg_url: str, db: AsyncEngine, private_key: str
) -> None:
    fake_api = FakeGitHub()
    fake = FakeRuntime([tp.step_planner(), tp.step_tester(), tp.step_coder(), tp.step_reviewer()])
    checks = tp.ScriptedChecks(tests=[tp.BASELINE, tp.FAIL_FIRST, tp.GREEN])
    obj = AppContext(
        settings=_settings(tmp_path, pg_url, remotes),
        runtime_factory=lambda s: fake,
        checks_factory=lambda w, c, s: checks,
        knowledge_factory=lambda s, e: None,
        github_credentials=lambda s: GitHubCredentials("12345", private_key, SECRET),
        github_transport=httpx.MockTransport(fake_api.handler),
    )
    args = ["run", "--repo", REPO, "--task-file", str(_task_file(tmp_path)), "--type", "bug"]
    result = runner.invoke(app, args, obj=obj, input="y\n")

    assert result.exit_code == 0, result.output
    assert "Run R-0001: PR_OPEN: draft PR #42 opened" in result.output
    assert "Branch: agent/R-0001-bookings-crossing-midnight-fail (pushed; PR #42)" in result.output
    assert f"Pull request: file://{remotes}/acme/sandbox/pull/42" in result.output
    created = [r for r in fake_api.requests if r.method == "POST" and r.url.path == f"/repos/{REPO}/pulls"]
    (request,) = created
    sent = json.loads(request.content)
    assert sent["draft"] is True
    assert sent["head"] == "agent/R-0001-bookings-crossing-midnight-fail"
    remote_branch = _git(remotes / "acme" / "sandbox.git", "branch", "--list", "agent/*").strip()
    assert remote_branch == "agent/R-0001-bookings-crossing-midnight-fail"


def test_github_repo_without_credentials_fails_before_any_work(
    remotes: Path, tmp_path: Path, pg_url: str, db: AsyncEngine
) -> None:
    fake = FakeRuntime([])
    obj = AppContext(settings=_settings(tmp_path, pg_url, remotes), runtime_factory=lambda s: fake)
    args = ["run", "--repo", REPO, "--task-file", str(_task_file(tmp_path))]
    result = runner.invoke(app, args, obj=obj)
    assert result.exit_code == 1
    assert "private key is missing" in result.output
    listed = runner.invoke(app, ["runs"], obj=obj)
    assert "no runs yet" in listed.output


def test_unknown_repo_names_are_explained(tmp_path: Path, pg_url: str, remotes: Path) -> None:
    obj = AppContext(settings=_settings(tmp_path, pg_url, remotes))
    args = ["submit", "--repo", "acme/other", "--task-file", str(_task_file(tmp_path))]
    result = runner.invoke(app, args, obj=obj)
    assert result.exit_code == 1
    assert "acme/other: not a directory (to use a GitHub repo, list it in github.repos)" in result.output


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
        return port


async def test_serve_answers_github_webhooks(
    tmp_path: Path, pg_url: str, db: AsyncEngine, remotes: Path, private_key: str
) -> None:
    obj = AppContext(settings=_settings(tmp_path, pg_url, remotes))
    agents = Agents(
        runtime=FakeRuntime([]), api_key=None, github=GitHubCredentials("12345", private_key, SECRET)
    )
    port = _free_port()
    body = json.dumps({"zen": "hi", "repository": {"full_name": REPO}}).encode()
    signature = "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
    async with _agent_services(obj, agents, RunStore(db), port=0, webhook_port=port) as services:
        assert services.github is not None
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
            signed = await client.post(
                "/webhooks/github",
                content=body,
                headers={
                    "X-GitHub-Event": "ping",
                    "X-GitHub-Delivery": "d1",
                    "X-Hub-Signature-256": signature,
                },
            )
            unsigned = await client.post(
                "/webhooks/github",
                content=body,
                headers={"X-GitHub-Event": "ping", "X-GitHub-Delivery": "d2"},
            )
    assert signed.status_code == 200
    assert signed.json() == {"outcome": "pong"}
    assert unsigned.status_code == 401


async def test_without_github_there_is_no_client_and_no_endpoint(tmp_path: Path, db: AsyncEngine) -> None:
    obj = AppContext(settings=Settings(workspaces_dir=tmp_path / "ws"))
    agents = Agents(runtime=FakeRuntime([]), api_key=None)
    async with _agent_services(obj, agents, RunStore(db), port=0, webhook_port=None) as services:
        assert services.github is None
        assert services.gateway is None
