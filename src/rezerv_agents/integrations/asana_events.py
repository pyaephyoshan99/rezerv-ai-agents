"""What an Asana event does (BUILD_SPEC.md section 8.1). Events come from ``asana_inbox`` (webhook or poller).

Event bodies are only hints: the task and the comment are always read again from the API, so a forged or
stale event can at most cause a re-check. Events caused by the bot user itself are ignored.

**Trigger.** A custom field changed on a task. A run starts when all of these hold:
- the task is in the pilot project and not completed;
- **Agent status** is "Ready for agent";
- the task has no run in progress (otherwise nothing happens, silently);
- the person who changed the field is on the allowlist;
- **Repo** is set to an option listed in ``asana.repos``.
For the last two, the task gets a short reply saying why nothing started.

**Commands.** A comment whose first word is ``/approve``, ``/revise <feedback>``, ``/stop`` or
``/remember <rule>`` (case-insensitive) acts on the task's latest run. ``/approve v2`` names the plan version
read; a bare ``/approve`` is accepted only while the run has one plan, so a revision nobody read is never
approved. Only allowlisted authors may use them; others get a polite reply and nothing happens. The run's
state changes are reported back by the outbox sender.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from rezerv_agents.config import Settings
from rezerv_agents.db.store import (
    NoPlanError,
    NotAwaitingApprovalError,
    RunStore,
    StalePlanError,
    TaskBusyError,
)
from rezerv_agents.domain.repo_config import RepoConfigError, load_repo_config
from rezerv_agents.domain.run import Decision, Run
from rezerv_agents.integrations.asana import AsanaClient, AsanaError
from rezerv_agents.integrations.asana_task import read_task
from rezerv_agents.logs import get_logger
from rezerv_agents.statemachine import TERMINAL

READY = "Ready for agent"
MAX_COMMAND_CHARS = 4_000
_COMMAND = re.compile(
    r"\A\s*/(?P<name>approve|revise|stop|remember)\b(?P<rest>.*)\Z", re.IGNORECASE | re.DOTALL
)

_VERSION = re.compile(r"\Av(?P<version>\d{1,6})\b", re.IGNORECASE)

_log = get_logger(__name__)


@dataclass(frozen=True)
class Command:
    name: str  # approve | revise | stop | remember
    text: str


def parse_command(text: str) -> Command | None:
    match = _COMMAND.match(text)
    if match is None:
        return None
    return Command(name=match.group("name").lower(), text=match.group("rest").strip())


def plan_version_of(text: str) -> int | None:
    """The plan version named after ``/approve`` (``/approve v2``), or None if it names none."""
    match = _VERSION.match(text.strip())
    return int(match.group("version")) if match else None


def resolve_repo(settings: Settings, target: str) -> str:
    """``owner/name`` of a configured GitHub repo, or a local repo path with a valid ``.agents/`` folder."""
    if settings.github.is_github_repo(target):
        return target
    path = Path(target).expanduser().resolve()
    if not path.is_dir():
        raise RepoConfigError(f"{target}: not a configured GitHub repo or a local directory")
    load_repo_config(path)
    return str(path)


class AsanaEvents:
    def __init__(
        self, *, runs: RunStore, client: AsanaClient, settings: Settings, min_number: int = 0
    ) -> None:
        if settings.asana.fields is None or settings.asana.project_gid is None:
            raise ValueError("Asana is not configured")
        self._runs = runs
        self._client = client
        self._settings = settings
        self._asana = settings.asana
        self._fields = settings.asana.fields
        self._project = settings.asana.project_gid
        self._min_number = min_number

    async def process(self, event: dict[str, Any]) -> str:
        """Act on one event. Returns a short outcome for the inbox. Raises on errors worth retrying."""
        user = _gid(event.get("user"))
        bot = (await self._client.me())["gid"]
        if user is not None and user == bot:
            return "ignored: caused by the bot"
        raw = event.get("resource")
        resource: dict[str, Any] = raw if isinstance(raw, dict) else {}
        kind = resource.get("resource_type")
        gid = _gid(resource)
        action = event.get("action")
        if gid is None:
            return "ignored: no resource"
        try:
            if kind == "task" and action in ("changed", "added"):
                change = event.get("change")
                if (
                    action == "changed"
                    and isinstance(change, dict)
                    and change.get("field") != "custom_fields"
                ):
                    return f"ignored: task {change.get('field')} changed"
                return await self._task_changed(gid, user)
            if kind == "story" and action == "added":
                subtype = resource.get("resource_subtype")
                if subtype not in (None, "comment_added"):
                    return f"ignored: story {subtype}"
                return await self._comment_added(gid, bot)
        except AsanaError as exc:
            if exc.status in (403, 404):  # deleted, or not visible to the bot: retrying will not help
                return f"ignored: {kind} {gid} not readable ({exc.status})"
            raise
        return f"ignored: {kind} {action}"

    # ------------------------------------------------------------------ trigger

    async def _task_changed(self, task_gid: str, user: str | None) -> str:
        task = await self._client.get_task(task_gid)
        if self._project not in task.projects:
            return f"ignored: task {task_gid} is not in the pilot project"
        status = task.option(self._fields.agent_status)
        if status != READY:
            return f"ignored: Agent status is {status!r}"
        if task.completed:
            return f"ignored: task {task_gid} is completed"
        active = [r for r in await self._runs.runs_for_task(task_gid) if r.state not in TERMINAL]
        if active:
            return f"ignored: {active[0].id} is already working on this task"
        if not self._asana.is_allowed(user):
            await self._reply(
                task_gid,
                "Sorry, only people on the agent pilot's list can start agent runs, so nothing was started. "
                "Ask the pilot owner to add you.",
            )
            return f"refused: user {user} is not allowed"
        repo_option = task.option(self._fields.repo)
        if not repo_option:
            await self._reply(task_gid, "Set the Repo field, then set Agent status to Ready for agent again.")
            return "refused: Repo is not set"
        target = self._asana.repos.get(repo_option)
        if target is None:
            await self._reply(task_gid, f"The agents are not set up for the repo {repo_option!r} yet.")
            return f"refused: repo option {repo_option!r} is not in asana.repos"
        try:
            repo = resolve_repo(self._settings, target)
        except RepoConfigError as exc:
            _log.error("asana repo mapping is broken", extra={"repo": repo_option, "error": str(exc)})
            await self._reply(task_gid, f"The agents' setup for {repo_option!r} is broken; nothing started.")
            return f"refused: {exc}"
        bot = (await self._client.me())["gid"]
        agent_task = await read_task(self._client, task, self._asana, bot_gid=bot)
        try:
            run = await self._runs.create_run(
                task=agent_task,
                repo=repo,
                created_by=f"asana:{user}",
                min_number=self._min_number,
                asana_task_gid=task_gid,
            )
        except TaskBusyError as exc:  # another trigger for this task won the race since the check above
            return f"ignored: {exc.run_id} is already working on this task"
        _log.info("run started from asana", extra={"run_id": run.id, "task": task_gid})
        return f"{run.id} started"

    # ------------------------------------------------------------------ commands

    async def _comment_added(self, story_gid: str, bot: str) -> str:
        story = await self._client.get_story(story_gid)
        if story.subtype != "comment_added":
            return f"ignored: story {story.subtype}"
        if story.author_gid == bot:
            return "ignored: the bot's own comment"
        command = parse_command(story.text)
        if command is None:
            return "ignored: no command"
        if story.task_gid is None:
            return "ignored: comment is not on a task"
        task_gid = story.task_gid
        runs = await self._runs.runs_for_task(task_gid)
        if not runs:
            return "ignored: no agent run on this task"
        if not self._asana.is_allowed(story.author_gid):
            await self._reply(
                task_gid,
                f"Sorry, only people on the agent pilot's list can use /{command.name}, so nothing happened. "
                "Ask the pilot owner to add you.",
            )
            return f"refused: user {story.author_gid} is not allowed"
        actor = f"asana:{story.author_gid}"
        run = runs[0]
        if len(command.text) > MAX_COMMAND_CHARS:
            await self._reply(task_gid, f"That is too long (over {MAX_COMMAND_CHARS} characters).")
            return f"refused: /{command.name} too long"
        if command.name == "remember":
            return await self._remember(task_gid, run, actor, command.text, f"asana-story:{story_gid}")
        decision: Decision = command.name  # type: ignore[assignment]
        return await self._decide(task_gid, run, decision, actor, command.text)

    async def _decide(self, task_gid: str, run: Run, decision: Decision, actor: str, text: str) -> str:
        version = plan_version_of(text) if decision == "approve" else None
        try:
            await self._runs.decide(run.id, decision, actor=actor, plan_version=version, feedback=text)
        except StalePlanError as exc:
            await self._reply(
                task_gid,
                f"Nothing was approved: {exc}. Once you have read it, reply /approve v{exc.latest}.",
            )
            return f"refused: {run.id} now has plan v{exc.latest}"
        except NotAwaitingApprovalError:
            current = await self._runs.get_run(run.id)
            await self._reply(
                task_gid,
                f"{run.id} is {current.state.value}, not waiting for plan approval, "
                f"so /{decision} did nothing."
                + (" To stop a run that is working, use the kill switch." if decision == "stop" else ""),
            )
            return f"refused: {run.id} is {current.state.value}"
        except NoPlanError:
            await self._reply(task_gid, f"{run.id} has no plan to approve yet.")
            return f"refused: {run.id} has no plan"
        return f"{run.id}: {decision}"

    async def _remember(self, task_gid: str, run: Run, actor: str, text: str, key: str) -> str:
        if not text:
            await self._reply(task_gid, "Usage: /remember <rule>. Nothing was saved.")
            return "refused: empty /remember"
        proposal = await self._runs.add_rule_proposal(
            repo=run.repo, text=text, proposed_by=actor, source_run_id=run.id, source_key=key
        )
        await self._reply(
            task_gid,
            f"Saved as rule proposal #{proposal}. It will be drafted as a team rule; another pilot member "
            "reviews it in the Agent Console before a rules PR is opened.",
        )
        return f"{run.id}: rule proposal #{proposal} saved"

    async def _reply(self, task_gid: str, text: str) -> None:
        try:
            await self._client.add_comment(task_gid, text)
        except AsanaError as exc:  # the decision is already made; a missing reply is not fatal
            _log.warning("could not reply on Asana", extra={"task": task_gid, "error": str(exc)})


def _gid(value: object) -> str | None:
    if not isinstance(value, dict):
        return None
    gid = value.get("gid")
    return gid if isinstance(gid, str) and gid.isascii() and gid.isdigit() else None
