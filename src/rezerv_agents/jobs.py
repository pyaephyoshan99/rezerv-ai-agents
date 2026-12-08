"""The job runner: claims queued stage jobs from PostgreSQL and runs them (BUILD_SPEC.md section 5).

``serve`` is the long-running loop used by ``rezerv-agents serve``. ``run_until_idle`` drives one run until it
has no runnable job left (it is waiting for a human, or finished); the interactive ``run`` command and the
tests use it.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from rezerv_agents.agents.planner import render_plan_markdown
from rezerv_agents.db.store import RunStore, StalePlanError, default_worker_id
from rezerv_agents.domain.plan import Plan
from rezerv_agents.domain.run import Decision, Run
from rezerv_agents.logs import get_logger
from rezerv_agents.pipeline import Services, process_job
from rezerv_agents.statemachine import RunState

_log = get_logger(__name__)


@dataclass(frozen=True)
class Approval:
    """An engineer's answer to a plan: approve, revise (with feedback) or stop."""

    action: Decision
    feedback: str = ""


Approver = Callable[[Plan, str], Awaitable[Approval]]


class JobRunner:
    def __init__(self, store: RunStore, services: Services, *, worker_id: str | None = None) -> None:
        self.store = store
        self.services = services
        self.worker_id = worker_id or default_worker_id()

    async def run_once(self, run_id: str | None = None) -> Run | None:
        """Claim and run one job. Returns the run it moved, or None if nothing was queued."""
        job = await self.store.claim_job(self.worker_id, run_id=run_id)
        if job is None:
            return None
        return await process_job(self.store, self.services, job)

    async def run_until_idle(self, run_id: str) -> Run:
        """Run ``run_id``'s jobs one after another until none is queued. Returns the run's state then."""
        while await self.run_once(run_id) is not None:
            pass
        return await self.store.get_run(run_id)

    async def drive(self, run_id: str, approve: Approver, *, actor: str) -> Run:
        """Run ``run_id`` here, asking ``approve`` at each plan approval, until nothing is left to run.

        Used by the interactive ``run`` and ``resume`` commands. Returns the run when it has stopped, or when
        it has no queued job (for example another worker holds it).
        """
        while True:
            run = await self.run_until_idle(run_id)
            if run.state != RunState.AWAITING_APPROVAL:
                return run
            latest = (await self.store.plans(run_id))[-1]
            answer = await approve(latest.plan, render_plan_markdown(latest.plan, title=run.task.title))
            try:
                await self.store.decide(
                    run_id, answer.action, actor=actor, plan_version=latest.version, feedback=answer.feedback
                )
            except StalePlanError as exc:  # revised while the engineer was reading: show the new plan
                self.services.notify(f"[{run_id}] {exc}")

    async def recover(self) -> list[str]:
        """Move runs whose job was left running by a dead process to NEEDS_HUMAN."""
        stale_after = self.services.settings.jobs.stale_after_seconds
        recovered = await self.store.recover_stale_jobs(stale_after)
        for run_id in recovered:
            self.services.notify(f"[{run_id}] needs_human: its worker stopped responding")
        return recovered

    async def serve(self, stop: asyncio.Event) -> None:
        """Run jobs until ``stop`` is set. The job in progress is finished first."""
        await self.recover()
        poll = self.services.settings.jobs.poll_interval_seconds
        _log.info("job runner started", extra={"worker": self.worker_id})
        while not stop.is_set():
            if await self.run_once() is not None:
                continue
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=poll)
        _log.info("job runner stopped", extra={"worker": self.worker_id})
