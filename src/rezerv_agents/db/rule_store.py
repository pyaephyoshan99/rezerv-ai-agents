"""Persistence for rule proposals (BUILD_SPEC.md section 9.4): drafting, decisions and rules PRs.

Work queues (drafting ``proposed`` rows, opening PRs for ``approved`` rows) are claimed with
``FOR UPDATE SKIP LOCKED`` plus a lease, so several ``serve`` processes can share them and a crashed one's
claim expires. Every status change is a single guarded ``UPDATE``/locked read, so a decision can never be
applied twice or to a row in the wrong status.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from rezerv_agents.db.engine import make_sessionmaker
from rezerv_agents.db.models import RuleProposalRow
from rezerv_agents.domain.rule_proposal import (
    APPROVABLE,
    REJECTABLE,
    RuleDraft,
    RuleProposal,
    RuleStatus,
)

MAX_ERROR_CHARS = 2_000


class RuleStoreError(Exception):
    pass


class ProposalNotFoundError(RuleStoreError):
    pass


class WrongStatusError(RuleStoreError):
    """The proposal is not in a status that allows this action (for example, approving a rejected one)."""


class SelfApprovalError(RuleStoreError):
    """The approver proposed the rule; another pilot member must approve it (section 9.4)."""


def _proposal(row: RuleProposalRow) -> RuleProposal:
    return RuleProposal(
        id=row.id,
        repo=row.repo,
        area=row.area,
        text=row.text,
        source=row.source,  # type: ignore[arg-type]  # constrained by a CHECK
        source_run_id=row.source_run_id,
        proposed_by=row.proposed_by,
        status=row.status,  # type: ignore[arg-type]
        draft=RuleDraft.model_validate(row.draft_json) if row.draft_json is not None else None,
        rule_markdown=row.rule_markdown,
        draft_attempts=row.draft_attempts,
        last_error=row.last_error,
        decided_by=row.decided_by,
        decided_at=row.decided_at,
        decision_note=row.decision_note,
        eval_result=row.eval_result_json,
        pr_number=row.pr_number,
        pr_url=row.pr_url,
        pr_branch=row.pr_branch,
        pr_attempts=row.pr_attempts,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _now() -> datetime:
    return datetime.now(UTC)


class RuleStore:
    def __init__(self, engine: AsyncEngine) -> None:
        self._sessions = make_sessionmaker(engine)

    # ------------------------------------------------------------------ reads

    async def get(self, proposal_id: int) -> RuleProposal:
        async with self._sessions() as session:
            row = await session.get(RuleProposalRow, proposal_id)
            if row is None:
                raise ProposalNotFoundError(f"rule proposal #{proposal_id} not found")
            return _proposal(row)

    async def list_proposals(
        self, *, statuses: list[RuleStatus] | None = None, repo: str | None = None, limit: int = 200
    ) -> list[RuleProposal]:
        """Newest first."""
        query = select(RuleProposalRow).order_by(RuleProposalRow.id.desc()).limit(limit)
        if statuses:
            query = query.where(RuleProposalRow.status.in_(statuses))
        if repo is not None:
            query = query.where(RuleProposalRow.repo == repo)
        async with self._sessions() as session:
            return [_proposal(r) for r in (await session.execute(query)).scalars()]

    async def find_by_pr(self, repo: str, number: int) -> RuleProposal | None:
        async with self._sessions() as session:
            row = (
                await session.execute(
                    select(RuleProposalRow)
                    .where(RuleProposalRow.repo == repo, RuleProposalRow.pr_number == number)
                    .order_by(RuleProposalRow.id.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            return _proposal(row) if row is not None else None

    # ------------------------------------------------------------------ drafting

    async def claim_for_drafting(self, *, lease_seconds: float) -> RuleProposal | None:
        """The oldest ``proposed`` row nobody is working on; counts the attempt and leases it."""
        return await self._claim("proposed", lease_seconds, "draft_attempts")

    async def save_draft(
        self, proposal_id: int, *, draft: RuleDraft, status: RuleStatus, rule_markdown: str | None
    ) -> RuleProposal:
        if status not in ("drafted", "duplicate", "not_a_rule"):
            raise ValueError(f"not a drafting outcome: {status}")
        async with self._sessions() as session, session.begin():
            row = await self._locked(session, proposal_id)
            self._require(row, {"proposed"}, "save a draft for")
            row.status = status
            row.draft_json = draft.model_dump(mode="json")
            row.area = draft.area
            row.rule_markdown = rule_markdown
            row.last_error = None
            row.lease_until = None
            row.updated_at = _now()
            return _proposal(row)

    async def drafting_failed(
        self, proposal_id: int, *, error: str, give_up: bool, retry_after_seconds: float
    ) -> RuleProposal:
        """Record a failed draft. The row is retried after a pause, or becomes ``draft_failed``."""
        async with self._sessions() as session, session.begin():
            row = await self._locked(session, proposal_id)
            self._require(row, {"proposed"}, "record a drafting failure for")
            row.last_error = error[:MAX_ERROR_CHARS]
            if give_up:
                row.status = "draft_failed"
                row.lease_until = None
            else:
                row.lease_until = _now() + timedelta(seconds=retry_after_seconds)
            row.updated_at = _now()
            return _proposal(row)

    # ------------------------------------------------------------------ decisions

    async def approve(self, proposal_id: int, *, actor: str, allow_self: bool) -> RuleProposal:
        """``drafted``/``duplicate`` -> ``approved``. Refuses the proposer unless ``allow_self``."""
        async with self._sessions() as session, session.begin():
            row = await self._locked(session, proposal_id)
            self._require(row, APPROVABLE, "approve")
            if row.rule_markdown is None:
                raise WrongStatusError(f"rule proposal #{proposal_id} has no rule text to add")
            if row.proposed_by == actor and not allow_self:
                raise SelfApprovalError(
                    f"{actor} proposed rule #{proposal_id}; another pilot member must approve it"
                )
            row.status = "approved"
            row.decided_by = actor
            row.decided_at = _now()
            row.lease_until = None
            row.last_error = None
            row.updated_at = _now()
            return _proposal(row)

    async def reject(self, proposal_id: int, *, actor: str, note: str) -> RuleProposal:
        async with self._sessions() as session, session.begin():
            row = await self._locked(session, proposal_id)
            self._require(row, REJECTABLE, "reject")
            row.status = "rejected"
            row.decided_by = actor
            row.decided_at = _now()
            row.decision_note = note or None
            row.lease_until = None
            row.updated_at = _now()
            return _proposal(row)

    # ------------------------------------------------------------------ rules PRs

    async def claim_for_pr(self, *, lease_seconds: float) -> RuleProposal | None:
        """The oldest ``approved`` row whose PR is not being opened; counts the attempt and leases it."""
        return await self._claim("approved", lease_seconds, "pr_attempts")

    async def pr_opened(
        self, proposal_id: int, *, branch: str, number: int | None, url: str | None
    ) -> RuleProposal:
        async with self._sessions() as session, session.begin():
            row = await self._locked(session, proposal_id)
            self._require(row, {"approved"}, "record a PR for")
            row.status = "pr_open"
            row.pr_branch = branch
            row.pr_number = number
            row.pr_url = url
            row.last_error = None
            row.lease_until = None
            row.updated_at = _now()
            return _proposal(row)

    async def pr_failed(
        self, proposal_id: int, *, error: str, give_up: bool, retry_after_seconds: float
    ) -> RuleProposal:
        async with self._sessions() as session, session.begin():
            row = await self._locked(session, proposal_id)
            self._require(row, {"approved"}, "record a PR failure for")
            row.last_error = error[:MAX_ERROR_CHARS]
            if give_up:
                row.status = "pr_failed"
                row.lease_until = None
            else:
                row.lease_until = _now() + timedelta(seconds=retry_after_seconds)
            row.updated_at = _now()
            return _proposal(row)

    async def pr_closed(self, proposal_id: int, *, merged: bool, actor: str) -> RuleProposal | None:
        """``pr_open`` -> ``merged``/``closed``. None if the proposal is not waiting on its PR."""
        async with self._sessions() as session, session.begin():
            row = await self._locked(session, proposal_id)
            if row.status != "pr_open":
                return None
            row.status = "merged" if merged else "closed"
            row.decision_note = f"PR {'merged' if merged else 'closed'} by {actor}"
            row.updated_at = _now()
            return _proposal(row)

    # ------------------------------------------------------------------ eval results (M8b)

    async def set_eval_result(self, proposal_id: int, result: dict[str, Any]) -> None:
        async with self._sessions() as session, session.begin():
            row = await self._locked(session, proposal_id)
            row.eval_result_json = result
            row.updated_at = _now()

    # ------------------------------------------------------------------ helpers

    async def _claim(self, status: str, lease_seconds: float, counter: str) -> RuleProposal | None:
        async with self._sessions() as session, session.begin():
            row = (
                await session.execute(
                    select(RuleProposalRow)
                    .where(
                        RuleProposalRow.status == status,
                        or_(RuleProposalRow.lease_until.is_(None), RuleProposalRow.lease_until < func.now()),
                    )
                    .order_by(RuleProposalRow.id)
                    .limit(1)
                    .with_for_update(skip_locked=True)
                )
            ).scalar_one_or_none()
            if row is None:
                return None
            setattr(row, counter, getattr(row, counter) + 1)
            row.lease_until = _now() + timedelta(seconds=lease_seconds)
            row.updated_at = _now()
            return _proposal(row)

    @staticmethod
    async def _locked(session: AsyncSession, proposal_id: int) -> RuleProposalRow:
        row = (
            await session.execute(
                select(RuleProposalRow).where(RuleProposalRow.id == proposal_id).with_for_update()
            )
        ).scalar_one_or_none()
        if row is None:
            raise ProposalNotFoundError(f"rule proposal #{proposal_id} not found")
        return row

    @staticmethod
    def _require(row: RuleProposalRow, allowed: set[str] | frozenset[RuleStatus], action: str) -> None:
        if row.status not in allowed:
            raise WrongStatusError(f"cannot {action} rule proposal #{row.id}: it is {row.status}")
