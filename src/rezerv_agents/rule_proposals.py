"""The rule proposal loop in ``serve`` (BUILD_SPEC.md section 9.4).

Two steps, each claimed from the database so several ``serve`` processes can share the work:

1. **Draft:** a ``proposed`` row -> the Rule Drafter (Haiku) -> ``drafted`` / ``duplicate`` / ``not_a_rule``.
   Real agents call Claude only through the LLM gateway, with a token for this one call billed to the
   proposal's source run (stage ``rule_drafting``) and capped at ``rules.draft_max_cost_usd``. Failures are
   retried, then the row becomes ``draft_failed``.
2. **Rules PR:** an ``approved`` row (a person approved it in the Console) -> a branch and PR on the target
   repo adding the rule with ``Status: active`` (``integrations.rules_repo``). Failures are retried, then the
   row becomes ``pr_failed``. Humans merge the PR; the GitHub webhook records ``merged`` or ``closed``.

Nothing happens while the kill switch is on.
"""

from __future__ import annotations

import asyncio
import contextlib
import shutil
import tempfile
from collections.abc import Awaitable, Callable
from pathlib import Path

from rezerv_agents.agents.rule_drafter import DraftRejectedError, clean_and_render, run_rule_drafter
from rezerv_agents.config import Settings
from rezerv_agents.db.rule_store import RuleStore
from rezerv_agents.db.store import RunStore
from rezerv_agents.domain.rule_proposal import RuleProposal
from rezerv_agents.gateway.store import RULE_DRAFTING_STAGE
from rezerv_agents.integrations.rules_repo import RulesRepoError, RulesRepos
from rezerv_agents.logs import get_logger
from rezerv_agents.pipeline import GatewayAccess
from rezerv_agents.runtime.base import AgentRuntime, AgentRuntimeError, RunBudget
from rezerv_agents.runtime.subprocess import GatewayCredentials, SubprocessRuntime

_log = get_logger(__name__)


class RuleProposals:
    def __init__(
        self,
        *,
        rules: RuleStore,
        runs: RunStore,
        repos: RulesRepos,
        settings: Settings,
        runtime: AgentRuntime | SubprocessRuntime,
        gateway: GatewayAccess | None = None,
    ) -> None:
        self._rules = rules
        self._runs = runs
        self._repos = repos
        self._settings = settings
        self._runtime = runtime
        self._gateway = gateway

    async def serve(self, stop: asyncio.Event) -> None:
        _log.info("rule proposals started")
        await asyncio.gather(self._loop(stop, self.draft_next), self._loop(stop, self.open_next_pr))
        _log.info("rule proposals stopped")

    async def _loop(self, stop: asyncio.Event, step: Callable[[], Awaitable[RuleProposal | None]]) -> None:
        while not stop.is_set():
            try:
                busy = await step() is not None
            except Exception:  # keep serving: one broken step must not stop jobs or the other loops
                _log.exception("rule proposal step failed", extra={"step": step.__name__})
                busy = False
            if busy:
                continue
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=self._settings.rules.interval_seconds)

    # ------------------------------------------------------------------ drafting

    async def draft_next(self) -> RuleProposal | None:
        """Draft the oldest waiting proposal and return it in its new state (None: nothing to do)."""
        if (await self._runs.kill_switch()).on:
            return None
        cfg = self._settings.rules
        proposal = await self._rules.claim_for_drafting(lease_seconds=cfg.lease_seconds)
        if proposal is None:
            return None
        log = _log.bind(run_id=proposal.source_run_id, proposal=proposal.id)
        scratch = Path(tempfile.mkdtemp(prefix="rezerv-rule-draft-"))
        token: str | None = None
        try:
            snapshot = await self._repos.snapshot(proposal.repo)
            runtime, token = await self._bound_runtime(proposal)
            result = await run_rule_drafter(
                runtime=runtime,
                settings=self._settings,
                proposal=proposal,
                repo=snapshot.rules,
                workspace=scratch,
                budget=RunBudget(max_turns=cfg.draft_max_turns, max_cost_usd=cfg.draft_max_cost_usd),
            )
            clean = clean_and_render(result.output, proposal, snapshot.rules)
        except (RulesRepoError, AgentRuntimeError, DraftRejectedError) as exc:
            give_up = proposal.draft_attempts >= cfg.max_draft_attempts
            log.warning("rule drafting failed", extra={"error": str(exc), "give_up": give_up})
            return await self._rules.drafting_failed(
                proposal.id, error=str(exc), give_up=give_up, retry_after_seconds=cfg.retry_after_seconds
            )
        finally:
            if token is not None and self._gateway is not None:
                await self._gateway.store.revoke(token)
            await asyncio.to_thread(shutil.rmtree, scratch, True)
        saved = await self._rules.save_draft(
            proposal.id, draft=clean.draft, status=clean.status, rule_markdown=clean.markdown
        )
        log.info("rule drafted", extra={"status": saved.status, "cost_usd": result.cost_usd})
        return saved

    async def _bound_runtime(self, proposal: RuleProposal) -> tuple[AgentRuntime, str | None]:
        runtime = self._runtime
        if not isinstance(runtime, SubprocessRuntime):
            return runtime, None  # FakeRuntime in tests
        if self._gateway is None:
            raise AgentRuntimeError("agents run only through the LLM gateway, and no gateway is running")
        if proposal.source_run_id is None:
            raise AgentRuntimeError("the proposal has no source run to bill the drafting call to")
        store = self._gateway.store
        spent = await store.spent_by_run(proposal.source_run_id)
        token = await store.issue(
            run_id=proposal.source_run_id,
            job_id=None,
            stage=RULE_DRAFTING_STAGE,
            run_limit_usd=spent + self._settings.rules.draft_max_cost_usd,
        )
        meter = lambda: store.totals(token)  # noqa: E731
        return runtime.bind(GatewayCredentials(base_url=self._gateway.base_url, token=token), meter), token

    # ------------------------------------------------------------------ rules PRs

    async def open_next_pr(self) -> RuleProposal | None:
        """Open the rules PR for the oldest approved proposal. None if there was nothing to do."""
        if (await self._runs.kill_switch()).on:
            return None
        cfg = self._settings.rules
        proposal = await self._rules.claim_for_pr(lease_seconds=cfg.lease_seconds)
        if proposal is None:
            return None
        log = _log.bind(run_id=proposal.source_run_id, proposal=proposal.id)
        draft, markdown = proposal.draft, proposal.rule_markdown
        try:
            if draft is None or markdown is None:
                raise RulesRepoError("the proposal has no drafted rule")
            opened = await self._repos.open_pr(
                proposal.repo, proposal, area=draft.area, title=draft.title, markdown=markdown
            )
        except RulesRepoError as exc:
            give_up = proposal.pr_attempts >= cfg.max_pr_attempts
            log.warning("rules PR failed", extra={"error": str(exc), "give_up": give_up})
            return await self._rules.pr_failed(
                proposal.id, error=str(exc), give_up=give_up, retry_after_seconds=cfg.retry_after_seconds
            )
        saved = await self._rules.pr_opened(
            proposal.id, branch=opened.branch, number=opened.number, url=opened.url
        )
        log.info("rules PR opened", extra={"branch": opened.branch, "pr": opened.number})
        return saved
