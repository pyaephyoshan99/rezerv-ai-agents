"""The rule proposal loop (M8a): drafting with the Rule Drafter, opening rules PRs, merge tracking, and the
section 16 "done when": a `/remember` creates a proposal, and approval opens a rules PR.

Drafting uses ``FakeRuntime`` (no Claude). GitHub repos use the in-memory contents API; local repos real git.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from rezerv_agents.api.console import CONSOLE_HEADER, create_console_app
from rezerv_agents.config import AgentRole, GitHubSettings, RulesSettings, Settings
from rezerv_agents.db.rule_store import RuleStore
from rezerv_agents.db.store import RunStore
from rezerv_agents.gateway.store import RULE_DRAFTING_STAGE, GatewayStore
from rezerv_agents.integrations.rules_repo import RulesRepos
from rezerv_agents.pipeline import GatewayAccess
from rezerv_agents.rule_proposals import RuleProposals
from rezerv_agents.rules import parse_rules
from rezerv_agents.runtime.fake import FakeRuntime, ScriptedAttempt
from rezerv_agents.runtime.subprocess import GatewayCredentials, Meter, SubprocessRuntime
from rezerv_agents.statemachine import RunState
from tests.conftest import _git
from tests.unit.rules_fake import GITHUB_REPO, FakeContents, draft_dict
from tests.unit.test_github_webhooks import Commenter, comment_payload, payload
from tests.unit.test_github_webhooks import Rig as WebhookRig
from tests.unit.test_pipeline import TASK


def settings_for(tmp_path: Path, **rules: Any) -> Settings:
    return Settings(
        workspaces_dir=tmp_path / "w",
        github=GitHubSettings(app_id="1", repos=(GITHUB_REPO,), allowed_users=("alice", "bob")),
        rules=RulesSettings(retry_after_seconds=0, max_draft_attempts=2, max_pr_attempts=2, **rules),
    )


class Rig:
    def __init__(self, db: AsyncEngine, tmp_path: Path, script: list[ScriptedAttempt], **rules: Any) -> None:
        self.runs = RunStore(db)
        self.rules = RuleStore(db)
        self.settings = settings_for(tmp_path, **rules)
        self.github = FakeContents.sample()
        self.runtime = FakeRuntime(script)
        self.service = RuleProposals(
            rules=self.rules,
            runs=self.runs,
            repos=RulesRepos(self.settings, self.github),
            settings=self.settings,
            runtime=self.runtime,
        )

    async def proposal(self, repo: str = GITHUB_REPO, text: str = "Use DateTimeOffset", **kw: Any) -> int:
        run = await self.runs.create_run(task=TASK, repo=repo, created_by="t")
        return await self.runs.add_rule_proposal(
            repo=repo, text=text, proposed_by=kw.get("by", "github:alice"), source_run_id=run.id
        )


def attempt(**changes: Any) -> ScriptedAttempt:
    return ScriptedAttempt(role=AgentRole.RULE_DRAFTER, output=draft_dict(**changes), cost_usd=0.002)


# ---------------------------------------------------------------- drafting


async def test_a_proposal_is_drafted(db: AsyncEngine, tmp_path: Path) -> None:
    rig = Rig(db, tmp_path, [attempt()])
    pid = await rig.proposal()
    drafted = await rig.service.draft_next()
    assert drafted is not None
    assert (drafted.id, drafted.status, drafted.area) == (pid, "drafted", "reservations")
    assert drafted.rule_markdown is not None
    assert drafted.rule_markdown.endswith("- Status: active")
    assert "<request>\nUse DateTimeOffset\n</request>" in rig.runtime.calls[0].task_input
    assert "## Keep changes small and focused" in rig.runtime.calls[0].task_input  # existing rules seen
    assert await rig.service.draft_next() is None  # nothing left


async def test_duplicates_and_non_rules(db: AsyncEngine, tmp_path: Path) -> None:
    rig = Rig(
        db,
        tmp_path,
        [attempt(duplicate_of="Keep changes small and focused"), attempt(is_rule=False, reason="one-off")],
    )
    first, second = await rig.proposal(), await rig.proposal(text="rename x to y")
    assert (await rig.service.draft_next()).status == "duplicate"  # type: ignore[union-attr]
    not_rule = await rig.service.draft_next()
    assert not_rule is not None
    assert (not_rule.id, not_rule.status, not_rule.rule_markdown) == (second, "not_a_rule", None)
    assert (await rig.rules.get(first)).draft.duplicate_of == "Keep changes small and focused"  # type: ignore[union-attr]


async def test_drafting_failures_are_retried_then_given_up(db: AsyncEngine, tmp_path: Path) -> None:
    bad = [attempt(title=""), attempt(title="")]  # two invalid outputs = one failed drafting call
    rig = Rig(db, tmp_path, bad + bad)
    pid = await rig.proposal()
    first = await rig.service.draft_next()
    assert first is not None
    assert (first.status, first.draft_attempts) == ("proposed", 1)
    assert "no title" in (first.last_error or "")
    second = await rig.service.draft_next()  # retry_after_seconds=0 in these settings
    assert second is not None
    assert (second.id, second.status) == (pid, "draft_failed")


async def test_unreadable_repo_fails_the_draft(db: AsyncEngine, tmp_path: Path) -> None:
    rig = Rig(db, tmp_path, [])
    await rig.proposal(repo=str(tmp_path / "missing"))
    failed = await rig.service.draft_next()
    assert failed is not None
    assert "cannot read the rules" in (failed.last_error or "")
    assert rig.runtime.calls == []  # no model call without the rules


async def test_nothing_happens_while_the_kill_switch_is_on(db: AsyncEngine, tmp_path: Path) -> None:
    rig = Rig(db, tmp_path, [attempt()])
    pid = await rig.proposal()
    await rig.runs.set_kill_switch(True, actor="ops")
    assert await rig.service.draft_next() is None
    assert (await rig.rules.get(pid)).status == "proposed"
    await rig.runs.set_kill_switch(False, actor="ops")
    assert await rig.service.draft_next() is not None


# ---------------------------------------------------------------- real agents go through the gateway


class GatewayBoundRuntime(SubprocessRuntime):
    """A SubprocessRuntime whose bound runtime is scripted, to check token issuance without a worker."""

    def __init__(self, settings: Settings, inner: FakeRuntime) -> None:
        super().__init__(settings=settings)
        self.inner = inner
        self.credentials: list[GatewayCredentials] = []

    def bind(self, credentials: GatewayCredentials, meter: Meter) -> Any:
        self.credentials.append(credentials)
        return self.inner


async def test_drafting_uses_a_capped_gateway_token_for_the_source_run(
    db: AsyncEngine, tmp_path: Path
) -> None:
    rig = Rig(db, tmp_path, [])
    gateway = GatewayStore(db)
    runtime = GatewayBoundRuntime(rig.settings, FakeRuntime([attempt()]))
    service = RuleProposals(
        rules=rig.rules,
        runs=rig.runs,
        repos=RulesRepos(rig.settings, rig.github),
        settings=rig.settings,
        runtime=runtime,
        gateway=GatewayAccess(base_url="http://127.0.0.1:1", store=gateway),
    )
    pid = await rig.proposal()
    source = (await rig.rules.get(pid)).source_run_id
    assert source is not None
    await rig.runs.transition(source, RunState.FAILED, reason="the run stopped before /remember was drafted")
    drafted = await service.draft_next()
    assert drafted is not None
    assert drafted.status == "drafted"
    (credentials,) = runtime.credentials
    assert credentials.token.startswith("rzg_")
    assert await gateway.grant(credentials.token) is None  # revoked once the call is done
    async with rig.rules._sessions() as session:
        row = (
            await session.execute(
                text("SELECT run_id, job_id, stage, run_limit_usd, revoked_at FROM run_tokens")
            )
        ).one()
    assert (row.run_id, row.job_id, row.stage) == (source, None, RULE_DRAFTING_STAGE)
    assert float(row.run_limit_usd) == pytest.approx(rig.settings.rules.draft_max_cost_usd)
    assert row.revoked_at is not None


async def test_real_agents_need_the_gateway(db: AsyncEngine, tmp_path: Path) -> None:
    rig = Rig(db, tmp_path, [])
    service = RuleProposals(
        rules=rig.rules,
        runs=rig.runs,
        repos=RulesRepos(rig.settings, rig.github),
        settings=rig.settings,
        runtime=SubprocessRuntime(settings=rig.settings),
    )
    await rig.proposal()
    failed = await service.draft_next()
    assert failed is not None
    assert "only through the LLM gateway" in (failed.last_error or "")


# ---------------------------------------------------------------- rules PRs


async def approved_proposal(rig: Rig, **kw: Any) -> int:
    pid = await rig.proposal(**kw)
    await rig.service.draft_next()
    await rig.rules.approve(pid, actor="console:bob", allow_self=False)
    return pid


async def test_an_approved_rule_gets_a_github_pr(db: AsyncEngine, tmp_path: Path) -> None:
    rig = Rig(db, tmp_path, [attempt()])
    pid = await approved_proposal(rig)
    opened = await rig.service.open_next_pr()
    assert opened is not None
    assert (opened.id, opened.status, opened.pr_number) == (pid, "pr_open", 100)
    assert opened.pr_branch == f"agent/rules-P{pid}-store-reservation-times-as-datetimeoffse"
    text = rig.github.branches[opened.pr_branch][".agents/rules/reservations.md"]
    assert [r.title for r in parse_rules(text, "reservations")][
        -1
    ] == "Store reservation times as DateTimeOffset"
    assert await rig.service.open_next_pr() is None


async def test_rules_pr_failures_are_retried_then_given_up(db: AsyncEngine, tmp_path: Path) -> None:
    rig = Rig(db, tmp_path, [attempt()])
    await approved_proposal(rig)
    rig.github.fail = {"create_pr"}
    first = await rig.service.open_next_pr()
    assert first is not None
    assert first.status == "approved"
    second = await rig.service.open_next_pr()
    assert second is not None
    assert second.status == "pr_failed"
    assert "create_pr failed" in (second.last_error or "")


async def test_an_approved_rule_for_a_local_repo_gets_a_local_branch(
    db: AsyncEngine, tmp_path: Path, source_repo: Path
) -> None:
    rig = Rig(db, tmp_path, [attempt()])
    await approved_proposal(rig, repo=str(source_repo))
    opened = await rig.service.open_next_pr()
    assert opened is not None
    assert (opened.status, opened.pr_number, opened.pr_url) == ("pr_open", None, None)
    assert opened.pr_branch is not None
    shown = _git(source_repo, "show", f"{opened.pr_branch}:.agents/rules/reservations.md")
    assert "## Store reservation times as DateTimeOffset" in shown


async def test_no_rules_prs_while_the_kill_switch_is_on(db: AsyncEngine, tmp_path: Path) -> None:
    rig = Rig(db, tmp_path, [attempt()])
    await approved_proposal(rig)
    await rig.runs.set_kill_switch(True, actor="ops")
    assert await rig.service.open_next_pr() is None
    assert rig.github.prs == []


# ---------------------------------------------------------------- webhooks: /agent fix and merge tracking


@pytest.fixture
def hooks(db: AsyncEngine, tmp_path: Path) -> WebhookRig:
    return WebhookRig(db, tmp_path)


async def test_agent_fix_also_proposes_a_rule(hooks: WebhookRig) -> None:
    run = await hooks.open_pr_run()
    await hooks.send("issue_comment", comment_payload("/agent fix Use DateTimeOffset everywhere"))
    (proposal,) = await RuleStore(hooks.store.engine).list_proposals()
    assert (proposal.source, proposal.text, proposal.source_run_id) == (
        "agent_fix",
        "Use DateTimeOffset everywhere",
        run.id,
    )
    assert proposal.proposed_by == "github:alice"


async def test_refused_agent_fix_proposes_nothing(hooks: WebhookRig) -> None:
    await hooks.open_pr_run(state=RunState.CODING)
    await hooks.send("issue_comment", comment_payload("/agent fix x"))
    assert await RuleStore(hooks.store.engine).list_proposals() == []


def rules_pr_closed(branch: str, number: int, *, merged: bool) -> dict[str, Any]:
    data = payload("pull_request.closed")
    data["pull_request"]["number"] = number
    data["pull_request"]["head"]["ref"] = branch
    data["pull_request"]["merged"] = merged
    data["number"] = number
    return data


async def open_rules_pr(store: RunStore, number: int) -> tuple[int, str]:
    rules = RuleStore(store.engine)
    run = await store.create_run(task=TASK, repo=GITHUB_REPO, created_by="t")
    pid = await store.add_rule_proposal(
        repo=GITHUB_REPO, text="x", proposed_by="github:alice", source_run_id=run.id
    )
    async with rules._sessions() as session, session.begin():
        await session.execute(text("UPDATE rule_proposals SET status = 'approved'"))
    branch = f"agent/rules-P{pid}-x"
    await rules.pr_opened(pid, branch=branch, number=number, url="u")
    return pid, branch


@pytest.mark.parametrize(("merged", "status"), [(True, "merged"), (False, "closed")])
async def test_rules_pr_merged_or_closed(hooks: WebhookRig, merged: bool, status: str) -> None:
    pid, branch = await open_rules_pr(hooks.store, 77)
    code, outcome = await hooks.send("pull_request", rules_pr_closed(branch, 77, merged=merged))
    assert (code, outcome) == (200, f"rule proposal #{pid}: {status}")
    assert (await RuleStore(hooks.store.engine).get(pid)).status == status


async def test_rules_pr_events_must_match_the_proposal(hooks: WebhookRig) -> None:
    pid, branch = await open_rules_pr(hooks.store, 77)
    assert await hooks.send("pull_request", rules_pr_closed(branch, 78, merged=True)) == (
        200,
        "ignored: PR #78 is not a rules PR",
    )
    assert await hooks.send("pull_request", rules_pr_closed("agent/rules-P99-other", 77, merged=True)) == (
        200,
        "ignored: PR #77 is not a rules PR",
    )
    assert (await RuleStore(hooks.store.engine).get(pid)).status == "pr_open"


# ---------------------------------------------------------------- M8 "done when": /remember -> rules PR


async def test_remember_to_rules_pr_end_to_end(db: AsyncEngine, tmp_path: Path) -> None:
    hooks = WebhookRig(db, tmp_path, Commenter())
    run = await hooks.open_pr_run()
    code, outcome = await hooks.send(
        "issue_comment", comment_payload("/remember Use DateTimeOffset for bookings")
    )
    assert (code, outcome) == (200, f"{run.id}: rule proposal #1 saved")

    rig = Rig(db, tmp_path, [attempt()])
    drafted = await rig.service.draft_next()
    assert drafted is not None
    assert drafted.status == "drafted"

    console = create_console_app(
        store=rig.runs, gateway=GatewayStore(db), settings=rig.settings, actor="console:bob", rules=rig.rules
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=console), base_url="http://127.0.0.1:8790"
    ) as http:
        response = await http.post("/api/console/rules/1/approve", json={}, headers={CONSOLE_HEADER: "1"})
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "approved"

    opened = await rig.service.open_next_pr()
    assert opened is not None
    assert (opened.status, opened.pr_number) == ("pr_open", 100)
    (pr,) = rig.github.prs
    assert pr["head"] == opened.pr_branch
    assert "Use DateTimeOffset for bookings" in pr["body"]

    code, outcome = await hooks.send("pull_request", rules_pr_closed(pr["head"], 100, merged=True))
    assert outcome == "rule proposal #1: merged"


async def test_serve_loop_drafts_and_stops(db: AsyncEngine, tmp_path: Path) -> None:
    import asyncio

    rig = Rig(db, tmp_path, [attempt()], interval_seconds=0.01)
    pid = await rig.proposal()
    stop = asyncio.Event()
    task = asyncio.create_task(rig.service.serve(stop))
    for _ in range(200):
        if (await rig.rules.get(pid)).status != "proposed":
            break
        await asyncio.sleep(0.01)
    stop.set()
    await asyncio.wait_for(task, timeout=5)
    assert (await rig.rules.get(pid)).status == "drafted"
