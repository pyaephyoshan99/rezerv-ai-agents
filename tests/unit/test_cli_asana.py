"""The CLI with Asana (M6): `asana check`, `asana webhook create|list|delete`, and `serve` wiring (credentials
checked first, the /webhooks/asana endpoint served). Asana is ``FakeAsana`` behind an httpx mock transport."""

from __future__ import annotations

import asyncio
import socket
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine
from typer.testing import CliRunner

from rezerv_agents.api.asana_webhooks import AsanaWebhooks
from rezerv_agents.cli import Agents, AppContext, _agent_services, app
from rezerv_agents.config import GitHubSettings, Settings
from rezerv_agents.db.asana_store import AsanaStore
from rezerv_agents.db.engine import make_engine
from rezerv_agents.db.store import RunStore
from rezerv_agents.integrations.asana import TOKEN_ENV
from rezerv_agents.runtime.fake import FakeRuntime
from tests.unit.asana_fake import PROJECT, REPO_FIELD, RISK, RUN_ID, STATUS, TOKEN, FakeAsana, with_asana

runner = CliRunner()
REPO = "acme/sandbox"
TARGET = "https://agents.example.test/webhooks/asana"
HOOK_SECRET = "9f8e7d6c5b4a39281706f5e4d3c2b1a0"  # noqa: S105 - fake


def _settings(
    tmp_path: Path, database_url: str = "postgresql+asyncpg://unused@127.0.0.1:1/x", **asana: Any
) -> Settings:
    base = Settings(
        workspaces_dir=tmp_path / "ws",
        runs_dir=tmp_path / "runs",
        database_url=database_url,
        github=GitHubSettings(app_id="1", repos=(REPO,), allowed_users=("alice",)),
    )
    return with_asana(base, **asana)


def _obj(settings: Settings, fake: FakeAsana) -> AppContext:
    return AppContext(settings=settings, asana_token=lambda s: TOKEN, asana_transport=fake.transport())


def _secret(pg_url: str) -> str | None:
    async def main() -> str | None:
        engine = make_engine(pg_url)
        try:
            return await AsanaStore(engine).webhook_secret()
        finally:
            await engine.dispose()

    return asyncio.run(main())


# ---------------------------------------------------------------- asana check


def test_check_passes_on_a_complete_setup(tmp_path: Path) -> None:
    fake = FakeAsana()
    result = runner.invoke(app, ["asana", "check"], obj=_obj(_settings(tmp_path), fake))
    assert result.exit_code == 0, result.output
    assert "token works: bot user 'Rezerv Agents (bot)' (1000)" in result.output
    assert "Agent status has every option" in result.output
    assert "Repo 'Sandbox' -> acme/sandbox" in result.output
    assert "note     Repo options not set up for agents (tasks get a reply): Website" in result.output
    assert "Asana setup looks good" in result.output


def test_check_reports_problems(tmp_path: Path) -> None:
    fake = FakeAsana(project_fields=(STATUS, REPO_FIELD, RISK))  # Run ID is not on the project
    del fake.status_options["Cancelled"]
    settings = _settings(
        tmp_path, allowed_users=(), repos={"Sandbox": REPO, "Mobile": REPO}, workspace_gid="9999"
    )
    result = runner.invoke(app, ["asana", "check"], obj=_obj(settings, fake))
    assert result.exit_code == 1
    assert f"PROBLEM  Run ID field ({RUN_ID}) is not on the project" in result.output
    assert "PROBLEM  Agent status is missing options: Cancelled" in result.output
    assert "PROBLEM  asana.repos lists 'Mobile', but the Repo field has no such option" in result.output
    assert "PROBLEM  asana.allowed_users is empty" in result.output
    assert "PROBLEM  the project is in workspace 9001, not asana.workspace_gid 9999" in result.output
    assert "5 problem(s) found" in result.output


def test_check_without_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(TOKEN_ENV, raising=False)
    result = runner.invoke(app, ["asana", "check"], obj=AppContext(settings=_settings(tmp_path)))
    assert result.exit_code == 1
    assert f"{TOKEN_ENV} is not set" in result.output


def test_check_with_a_bad_token(tmp_path: Path) -> None:
    fake = FakeAsana()
    obj = AppContext(
        settings=_settings(tmp_path), asana_token=lambda s: "wrong", asana_transport=fake.transport()
    )
    result = runner.invoke(app, ["asana", "check"], obj=obj)
    assert result.exit_code == 1
    assert "returned 401: Not Authorized" in result.output
    assert "wrong" not in result.output


# ---------------------------------------------------------------- asana webhook


@pytest.mark.parametrize(
    ("target", "error"),
    [
        ("http://agents.example.test/webhooks/asana", "must be an https:// URL"),
        ("https://agents.example.test/hooks", "must end with /webhooks/asana"),
    ],
)
def test_webhook_create_checks_the_target(tmp_path: Path, pg_url: str, target: str, error: str) -> None:
    fake = FakeAsana()
    result = runner.invoke(
        app, ["asana", "webhook", "create", "--target", target], obj=_obj(_settings(tmp_path, pg_url), fake)
    )
    assert result.exit_code == 1
    assert error in result.output
    assert fake.webhooks == []


def test_webhook_create_with_handshake(tmp_path: Path, pg_url: str, db: AsyncEngine) -> None:
    fake = FakeAsana()

    async def handshake(hook: dict[str, Any]) -> None:  # what Asana does before answering the create call
        engine = make_engine(pg_url)
        try:
            result = await AsanaWebhooks(store=AsanaStore(engine)).handle(
                hook_secret=HOOK_SECRET, signature=None, body=b""
            )
            assert result.status == 200
        finally:
            await engine.dispose()

    fake.on_webhook_create = handshake
    obj = _obj(_settings(tmp_path, pg_url), fake)
    result = runner.invoke(app, ["asana", "webhook", "create", "--target", TARGET], obj=obj)
    assert result.exit_code == 0, result.output
    assert f"webhook 9500 created for project {PROJECT} -> {TARGET}" in result.output
    (hook,) = fake.webhooks
    assert hook["resource"] == PROJECT
    assert {f["resource_type"] for f in hook["filters"]} == {"task", "story"}
    assert _secret(pg_url) == HOOK_SECRET

    again = runner.invoke(app, ["asana", "webhook", "create", "--target", TARGET], obj=obj)
    assert again.exit_code == 1
    assert "already has webhook(s) 9500" in again.output

    listed = runner.invoke(app, ["asana", "webhook", "list"], obj=obj)
    assert listed.exit_code == 0
    assert f"9500  active  resource {PROJECT} -> {TARGET}" in listed.output

    deleted = runner.invoke(app, ["asana", "webhook", "delete", "9500"], obj=obj)
    assert deleted.exit_code == 0, deleted.output
    assert fake.webhooks == []
    assert _secret(pg_url) is None


def test_webhook_create_without_handshake_fails(tmp_path: Path, pg_url: str, db: AsyncEngine) -> None:
    fake = FakeAsana()  # Asana "creates" it but this service never sees the handshake
    result = runner.invoke(
        app, ["asana", "webhook", "create", "--target", TARGET], obj=_obj(_settings(tmp_path, pg_url), fake)
    )
    assert result.exit_code == 1
    assert "did not receive its handshake" in result.output

    async def late_handshake() -> int:  # the window was closed after the attempt
        engine = make_engine(pg_url)
        try:
            hooks = AsanaWebhooks(store=AsanaStore(engine))
            return (await hooks.handle(hook_secret=HOOK_SECRET, signature=None, body=b"")).status
        finally:
            await engine.dispose()

    assert asyncio.run(late_handshake()) == 403


def test_webhook_list_needs_the_workspace(tmp_path: Path) -> None:
    result = runner.invoke(
        app, ["asana", "webhook", "list"], obj=_obj(_settings(tmp_path, workspace_gid=None), FakeAsana())
    )
    assert result.exit_code == 1
    assert "set asana.workspace_gid" in result.output


# ---------------------------------------------------------------- serve


def test_serve_needs_the_asana_token_first(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(TOKEN_ENV, raising=False)
    settings = with_asana(Settings(workspaces_dir=tmp_path / "ws"))  # Asana only, no GitHub
    obj = AppContext(settings=settings, runtime_factory=lambda s: FakeRuntime([]))
    result = runner.invoke(app, ["serve"], obj=obj)
    assert result.exit_code == 1
    assert f"{TOKEN_ENV} is not set" in result.output


def test_serve_poll_needs_asana(tmp_path: Path) -> None:
    obj = AppContext(
        settings=Settings(workspaces_dir=tmp_path / "ws"), runtime_factory=lambda s: FakeRuntime([])
    )
    result = runner.invoke(app, ["serve", "--asana-poll"], obj=obj)
    assert result.exit_code == 1
    assert "--asana-poll needs Asana configured" in result.output


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
        return port


async def test_asana_endpoint_is_served_without_github(tmp_path: Path, db: AsyncEngine) -> None:
    obj = AppContext(settings=_settings(tmp_path))
    agents = Agents(runtime=FakeRuntime([]), api_key=None)  # no GitHub credentials
    hooks = AsanaWebhooks(store=AsanaStore(db))
    port = _free_port()
    async with (
        _agent_services(obj, agents, RunStore(db), port=0, webhook_port=port, asana=hooks),
        httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client,
    ):
        handshake = await client.post("/webhooks/asana", headers={"X-Hook-Secret": HOOK_SECRET})
        github = await client.post("/webhooks/github", content=b"{}")
    assert handshake.status_code == 403  # no handshake window open
    assert github.status_code == 404
