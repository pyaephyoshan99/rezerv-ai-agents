"""Keeps Asana in step with runs (BUILD_SPEC.md sections 5 and 8.1). Runs inside ``serve``.

Three loops:
- **inbox**: processes stored Asana events (``AsanaEvents``), retrying when Asana is unavailable;
- **outbox**: for each state change of an Asana run, in order, sets **Agent status** (section 5 mapping),
  **Run ID** and **Risk**, and posts a comment where a person should know or act: the run started, the plan
  is ready (summary + how to approve), the plan was approved or sent back, the PR link, and why a run
  stopped. Every field change also shows in the task's activity feed, so other stage changes need no comment;
- **poller** (``serve --asana-poll``): reads the project's Events API instead of receiving webhooks, for
  setups where Asana cannot reach this service.

Comments are short plain text and link to the Console when ``asana.console_url`` is set.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable

from rezerv_agents.config import Settings
from rezerv_agents.console_links import console_run_url
from rezerv_agents.db.asana_store import AsanaStore, OutboxItem
from rezerv_agents.db.store import RunNotFoundError, RunStore
from rezerv_agents.domain.plan import Plan
from rezerv_agents.domain.run import Run
from rezerv_agents.integrations.asana import AsanaClient, AsanaError
from rezerv_agents.integrations.asana_events import AsanaEvents
from rezerv_agents.logs import get_logger
from rezerv_agents.reporting import pr_url
from rezerv_agents.statemachine import RunState, asana_status

MAX_EVENT_ATTEMPTS = 5
MAX_OUTBOX_ATTEMPTS = 10
MAX_REASON_CHARS = 1_000
MAX_LIST_ITEMS = 10
COMMANDS_HELP = (
    "Reply with a comment:\n"
    "/approve to start writing tests and code\n"
    "/revise <what to change> for a new plan\n"
    "/stop to cancel this run"
)

_log = get_logger(__name__)


class OutboxError(Exception):
    pass


def _clip(text: str, limit: int = MAX_REASON_CHARS) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 3] + "..."


def render_plan_comment(run: Run, plan: Plan, version: int) -> str:
    lines = [f"Plan ready for {run.id} (version {version}).", "", _clip(plan.summary, 2_000), "", "Steps:"]
    lines += [f"{step.id}. {_clip(step.description, 300)}" for step in plan.steps[:MAX_LIST_ITEMS]]
    if len(plan.steps) > MAX_LIST_ITEMS:
        lines.append(f"... and {len(plan.steps) - MAX_LIST_ITEMS} more")
    lines += ["", "Acceptance criteria:"]
    lines += [f"- {ac.id}: {_clip(ac.description, 300)}" for ac in plan.acceptance_criteria[:MAX_LIST_ITEMS]]
    if plan.files:
        shown = ", ".join(f.path for f in plan.files[:MAX_LIST_ITEMS])
        more = f" and {len(plan.files) - MAX_LIST_ITEMS} more" if len(plan.files) > MAX_LIST_ITEMS else ""
        lines += ["", f"Files: {shown}{more}"]
    if plan.risks:
        lines += ["", "Risks:"] + [f"- {_clip(r, 300)}" for r in plan.risks[:MAX_LIST_ITEMS]]
    lines += ["", COMMANDS_HELP.replace("/approve to", f"/approve v{version} to")]
    return "\n".join(lines)


class AsanaSync:
    def __init__(
        self,
        *,
        runs: RunStore,
        store: AsanaStore,
        client: AsanaClient,
        settings: Settings,
        min_number: int = 0,
        poll: bool = False,
    ) -> None:
        if settings.asana.fields is None or settings.asana.project_gid is None:
            raise ValueError("Asana is not configured")
        self._runs = runs
        self._store = store
        self._client = client
        self._settings = settings
        self._fields = settings.asana.fields
        self._project = settings.asana.project_gid
        self._events = AsanaEvents(runs=runs, client=client, settings=settings, min_number=min_number)
        self._poll = poll

    async def serve(self, stop: asyncio.Event) -> None:
        loops = [self._loop(stop, self.process_one), self._loop(stop, self.send_one)]
        if self._poll:
            loops.append(self._loop(stop, self.poll_once, self._settings.asana.poll_interval_seconds))
        _log.info("asana sync started", extra={"poll": self._poll})
        await asyncio.gather(*loops)
        _log.info("asana sync stopped")

    async def _loop(
        self, stop: asyncio.Event, step: Callable[[], Awaitable[bool]], idle: float | None = None
    ) -> None:
        wait = idle if idle is not None else self._settings.asana.sync_interval_seconds
        while not stop.is_set():
            try:
                busy = await step()
            except Exception:  # keep serving: one broken step must not stop jobs or the other loops
                _log.exception("asana sync step failed", extra={"step": step.__name__})
                busy = False
            if busy:
                continue
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=wait)

    # ------------------------------------------------------------------ inbox

    async def process_one(self) -> bool:
        item = await self._store.claim_event()
        if item is None:
            return False
        try:
            outcome = await self._events.process(item.event)
        except Exception as exc:
            _log.warning(
                "asana event failed", extra={"event_id": item.id, "attempt": item.attempts, "error": str(exc)}
            )
            await self._store.retry_event(
                item.id,
                f"{type(exc).__name__}: {exc}",
                attempts=item.attempts,
                max_attempts=MAX_EVENT_ATTEMPTS,
            )
            return True
        await self._store.finish_event(item.id, outcome)
        _log.info("asana event processed", extra={"event_id": item.id, "outcome": outcome})
        return True

    # ------------------------------------------------------------------ outbox

    async def send_one(self) -> bool:
        item = await self._store.claim_outbox()
        if item is None:
            return False
        log = _log.bind(run_id=item.run_id, outbox_id=item.id)
        try:
            await self.send(item)
        except Exception as exc:
            permanent = isinstance(exc, OutboxError | RunNotFoundError) or (
                isinstance(exc, AsanaError) and exc.status in (400, 403, 404)
            )
            log.warning("asana update failed", extra={"error": str(exc), "permanent": permanent})
            await self._store.retry_outbox(
                item.id,
                f"{type(exc).__name__}: {exc}",
                attempts=MAX_OUTBOX_ATTEMPTS if permanent else item.attempts,
                max_attempts=MAX_OUTBOX_ATTEMPTS,
            )
            return True
        await self._store.finish_outbox(item.id)
        log.info("asana task updated", extra={"to_state": item.to_state.value})
        return True

    async def send(self, item: OutboxItem) -> None:
        run = await self._runs.get_run(item.run_id)
        values: dict[str, str | None] = {
            self._fields.agent_status: await self._option(
                self._fields.agent_status, asana_status(item.to_state)
            ),
            self._fields.run_id: run.id,
        }
        if run.risk:
            values[self._fields.risk] = await self._option(self._fields.risk, run.risk)
        await self._client.set_fields(item.task_gid, values)
        text = await self.comment(item, run)
        if text:
            await self._client.add_comment(item.task_gid, text + self._console_link(run))

    async def _option(self, field_gid: str, name: str) -> str:
        options = await self._client.enum_options(field_gid)
        for option, gid in options.items():
            if option.strip().lower() == name.lower():
                return gid
        raise OutboxError(
            f"custom field {field_gid} has no option {name!r} (run `rezerv-agents asana check`)"
        )

    async def comment(self, item: OutboxItem, run: Run) -> str | None:
        """The comment for this state change, or None when the status field says enough."""
        reason = _clip(item.reason)
        human = item.actor != "system"
        match item.to_state:
            case RunState.RECEIVED:
                return (
                    f"Agent run {run.id} started on {run.repo}. The agents are reading the task; "
                    "a plan will be posted here for approval."
                )
            case RunState.AWAITING_APPROVAL:
                plans = await self._runs.plans(run.id)
                if not plans:
                    return f"{run.id} is waiting for plan approval.\n\n{COMMANDS_HELP}"
                return render_plan_comment(run, plans[-1].plan, plans[-1].version)
            case RunState.APPROVED:
                return f"Plan approved ({run.id}). The agents are writing tests and code now."
            case RunState.PLANNING if human:
                return f"Revising the plan for {run.id} with the feedback. A new plan will be posted here."
            case RunState.CODING if human:
                return f"A change was requested on the PR ({run.id}). The agents are working on it."
            case RunState.PR_OPEN:
                return (
                    f"Draft PR ready for review: {self._pr_url(run)}\n"
                    "Review and merge it on GitHub. For changes, comment "
                    "/agent fix <what to change> on the PR."
                )
            case RunState.DONE:
                return f"PR merged. {run.id} is done." if run.pr_number else f"{run.id} is done."
            case RunState.CANCELLED:
                return f"{run.id} was cancelled: {reason}"
            case RunState.MANUAL_ONLY:
                return f"This task should be done by a person, not the agents ({run.id}): {reason}"
            case RunState.NEEDS_HUMAN:
                return f"{run.id} stopped and needs a person: {reason}"
            case RunState.FAILED:
                return f"{run.id} failed: {reason}"
            case _:
                return None

    def _pr_url(self, run: Run) -> str:
        if run.pr_number is None:
            return "(no PR number recorded)"
        return pr_url(self._settings.github, run) or f"PR #{run.pr_number} on {run.repo}"

    def _console_link(self, run: Run) -> str:
        base = self._settings.asana.console_url
        return f"\n\nDetails: {console_run_url(base, run.id)}" if base else ""

    # ------------------------------------------------------------------ poller

    async def poll_once(self) -> bool:
        """Read new project events into the inbox. True if there may be more right away."""
        sync = await self._store.sync_token()
        page = await self._client.events(self._project, sync)
        if page.reset:
            if sync is not None:
                _log.warning("asana events sync token expired: events since the last poll may be missed")
            if page.sync:
                await self._store.save_sync_token(page.sync)
            return False
        new = await self._store.add_events(page.events, source="poll")
        if page.sync:
            await self._store.save_sync_token(page.sync)
        if new:
            _log.info("asana events polled", extra={"new": new})
        return page.has_more
