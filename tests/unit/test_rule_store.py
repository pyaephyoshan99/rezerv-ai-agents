"""Rule proposal persistence (M8a): work claims with leases, drafts, decisions and refusals, rules PRs."""

from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from rezerv_agents.db.rule_store import (
    ProposalNotFoundError,
    RuleStore,
    SelfApprovalError,
    WrongStatusError,
)
from rezerv_agents.db.store import RunStore
from rezerv_agents.domain.rule_proposal import RuleDraft
from tests.unit.rules_fake import GITHUB_REPO, draft_dict
from tests.unit.test_pipeline import TASK

MARKDOWN = "## Store reservation times as DateTimeOffset\n- x\n- Status: active"


@pytest.fixture
async def stores(db: AsyncEngine) -> tuple[RunStore, RuleStore]:
    return RunStore(db), RuleStore(db)


async def new_proposal(runs: RunStore, *, by: str = "github:alice") -> int:
    run = await runs.create_run(task=TASK, repo=GITHUB_REPO, created_by="t")
    return await runs.add_rule_proposal(
        repo=GITHUB_REPO, text="Use DateTimeOffset", proposed_by=by, source_run_id=run.id
    )


async def drafted(runs: RunStore, rules: RuleStore, *, by: str = "github:alice") -> int:
    pid = await new_proposal(runs, by=by)
    claimed = await rules.claim_for_drafting(lease_seconds=60)
    assert claimed is not None
    await rules.save_draft(
        pid, draft=RuleDraft.model_validate(draft_dict()), status="drafted", rule_markdown=MARKDOWN
    )
    return pid


async def test_claim_for_drafting_leases_the_row(stores: tuple[RunStore, RuleStore]) -> None:
    runs, rules = stores
    pid = await new_proposal(runs)
    claimed = await rules.claim_for_drafting(lease_seconds=60)
    assert claimed is not None
    assert (claimed.id, claimed.draft_attempts, claimed.source) == (pid, 1, "remember")
    assert await rules.claim_for_drafting(lease_seconds=60) is None  # leased: nobody else takes it


async def test_an_expired_lease_can_be_claimed_again(stores: tuple[RunStore, RuleStore]) -> None:
    runs, rules = stores
    await new_proposal(runs)
    await rules.claim_for_drafting(lease_seconds=0.001)
    async with rules._sessions() as session, session.begin():  # a crashed process's claim, long expired
        await session.execute(text("UPDATE rule_proposals SET lease_until = now() - interval '1 minute'"))
    again = await rules.claim_for_drafting(lease_seconds=60)
    assert again is not None
    assert again.draft_attempts == 2


async def test_save_draft(stores: tuple[RunStore, RuleStore]) -> None:
    runs, rules = stores
    pid = await drafted(runs, rules)
    proposal = await rules.get(pid)
    assert proposal.status == "drafted"
    assert proposal.area == "reservations"
    assert proposal.draft is not None
    assert proposal.draft.title == "Store reservation times as DateTimeOffset"
    assert proposal.rule_markdown == MARKDOWN
    with pytest.raises(WrongStatusError):  # only once
        await rules.save_draft(pid, draft=proposal.draft, status="drafted", rule_markdown=MARKDOWN)


async def test_drafting_failures_are_retried_then_given_up(stores: tuple[RunStore, RuleStore]) -> None:
    runs, rules = stores
    pid = await new_proposal(runs)
    await rules.claim_for_drafting(lease_seconds=60)
    retry = await rules.drafting_failed(pid, error="boom", give_up=False, retry_after_seconds=3600)
    assert (retry.status, retry.last_error) == ("proposed", "boom")
    assert await rules.claim_for_drafting(lease_seconds=60) is None  # waits out the pause
    final = await rules.drafting_failed(pid, error="boom again", give_up=True, retry_after_seconds=0)
    assert final.status == "draft_failed"


async def test_approve(stores: tuple[RunStore, RuleStore]) -> None:
    runs, rules = stores
    pid = await drafted(runs, rules)
    proposal = await rules.approve(pid, actor="console:bob", allow_self=False)
    assert (proposal.status, proposal.decided_by) == ("approved", "console:bob")
    assert proposal.decided_at is not None


async def test_the_proposer_cannot_approve_their_own_rule(stores: tuple[RunStore, RuleStore]) -> None:
    runs, rules = stores
    pid = await drafted(runs, rules, by="console:alice")
    with pytest.raises(SelfApprovalError, match="another pilot member"):
        await rules.approve(pid, actor="console:alice", allow_self=False)
    assert (await rules.get(pid)).status == "drafted"
    approved = await rules.approve(pid, actor="console:alice", allow_self=True)  # a one-person pilot
    assert approved.status == "approved"


@pytest.mark.parametrize(
    "status", ["proposed", "not_a_rule", "draft_failed", "rejected", "pr_open", "merged"]
)
async def test_only_drafts_can_be_approved(stores: tuple[RunStore, RuleStore], status: str) -> None:
    runs, rules = stores
    pid = await drafted(runs, rules)
    async with rules._sessions() as session, session.begin():
        await session.execute(text("UPDATE rule_proposals SET status = :s"), {"s": status})
    with pytest.raises(WrongStatusError):
        await rules.approve(pid, actor="console:bob", allow_self=False)


async def test_a_duplicate_can_be_approved(stores: tuple[RunStore, RuleStore]) -> None:
    runs, rules = stores
    pid = await new_proposal(runs)
    await rules.claim_for_drafting(lease_seconds=60)
    await rules.save_draft(
        pid,
        draft=RuleDraft.model_validate(draft_dict(duplicate_of="X")),
        status="duplicate",
        rule_markdown=MARKDOWN,
    )
    assert (await rules.approve(pid, actor="console:bob", allow_self=False)).status == "approved"


async def test_reject(stores: tuple[RunStore, RuleStore]) -> None:
    runs, rules = stores
    pid = await drafted(runs, rules)
    rejected = await rules.reject(pid, actor="console:bob", note="too vague")
    assert (rejected.status, rejected.decision_note) == ("rejected", "too vague")
    with pytest.raises(WrongStatusError):
        await rules.reject(pid, actor="console:bob", note="")
    with pytest.raises(WrongStatusError):
        await rules.approve(pid, actor="console:bob", allow_self=False)


async def test_unknown_proposal(stores: tuple[RunStore, RuleStore]) -> None:
    _, rules = stores
    with pytest.raises(ProposalNotFoundError):
        await rules.get(404)
    with pytest.raises(ProposalNotFoundError):
        await rules.approve(404, actor="x", allow_self=False)


async def test_rules_pr_lifecycle(stores: tuple[RunStore, RuleStore]) -> None:
    runs, rules = stores
    pid = await drafted(runs, rules)
    assert await rules.claim_for_pr(lease_seconds=60) is None  # not approved yet
    await rules.approve(pid, actor="console:bob", allow_self=False)
    claimed = await rules.claim_for_pr(lease_seconds=60)
    assert claimed is not None
    assert claimed.pr_attempts == 1
    assert await rules.claim_for_pr(lease_seconds=60) is None
    opened = await rules.pr_opened(pid, branch="agent/rules-P1-x", number=12, url="https://x/12")
    assert (opened.status, opened.pr_number, opened.pr_branch) == ("pr_open", 12, "agent/rules-P1-x")
    found = await rules.find_by_pr(GITHUB_REPO, 12)
    assert found is not None
    assert found.id == pid
    assert await rules.find_by_pr(GITHUB_REPO, 13) is None
    with pytest.raises(WrongStatusError):  # too late to reject: close the PR instead
        await rules.reject(pid, actor="console:bob", note="")
    merged = await rules.pr_closed(pid, merged=True, actor="github:carol")
    assert merged is not None
    assert merged.status == "merged"
    assert await rules.pr_closed(pid, merged=False, actor="github:carol") is None  # already merged


async def test_pr_failures_are_retried_then_given_up(stores: tuple[RunStore, RuleStore]) -> None:
    runs, rules = stores
    pid = await drafted(runs, rules)
    await rules.approve(pid, actor="console:bob", allow_self=False)
    await rules.claim_for_pr(lease_seconds=60)
    retry = await rules.pr_failed(pid, error="502", give_up=False, retry_after_seconds=3600)
    assert retry.status == "approved"
    final = await rules.pr_failed(pid, error="502", give_up=True, retry_after_seconds=0)
    assert final.status == "pr_failed"
    assert (await rules.reject(pid, actor="console:bob", note="give up")).status == "rejected"


async def test_list_newest_first_and_by_status(stores: tuple[RunStore, RuleStore]) -> None:
    runs, rules = stores
    first = await new_proposal(runs)
    second = await drafted(runs, rules)
    assert [p.id for p in await rules.list_proposals()] == [second, first]
    assert [p.id for p in await rules.list_proposals(statuses=["proposed"])] == [first]


async def test_status_and_source_are_constrained(db: AsyncEngine, stores: tuple[RunStore, RuleStore]) -> None:
    runs, _ = stores
    await new_proposal(runs)
    for column, value in (("status", "approvedd"), ("source", "email")):
        with pytest.raises(IntegrityError):
            async with db.begin() as conn:
                await conn.execute(text(f"UPDATE rule_proposals SET {column} = :v"), {"v": value})  # noqa: S608
