"""GitHub webhook handling (BUILD_SPEC.md sections 8.2 and 14.3-14.5).

Every delivery is checked before anything else:
1. the body is at most ``MAX_BODY_BYTES``;
2. ``X-Hub-Signature-256`` is the HMAC of the body with the webhook secret (otherwise 401);
3. the repository is one of ``github.repos`` (otherwise ignored);
4. the delivery ID has not been processed before (GitHub redelivers; a redelivery does nothing).

Then:
- ``pull_request`` closed on an agent PR: merged -> ``DONE``, closed -> ``CANCELLED`` (the workspace is
  removed). A run busy with an `/agent fix` goes to ``NEEDS_HUMAN``.
- ``pull_request`` closed on a rules PR (``agent/rules-*``, M8): its rule proposal becomes ``merged`` or
  ``closed``.
- ``issue_comment`` created on an agent PR, starting with a command:
  - ``/agent fix <instruction>`` -> a new Coder cycle on the same branch (``RunStore.request_fix``), and a
    rule proposal (source ``agent_fix``; the Rule Drafter dismisses one-off fixes as ``not_a_rule``);
  - ``/remember <rule>`` -> a rule proposal (status ``proposed``; drafted, then reviewed in the Console).
  Only logins in ``github.allowed_users`` may use them; others get a short reply and nothing happens.
  Comments from bots (including this App) are ignored.

Comment text is untrusted: it is stored and later given to agents only inside delimited blocks.
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from rezerv_agents.config import Settings
from rezerv_agents.db.rule_store import RuleStore
from rezerv_agents.db.store import NotPrOpenError, RunStore
from rezerv_agents.domain.run import Run
from rezerv_agents.integrations.github import GitHubError, verify_signature
from rezerv_agents.integrations.rules_repo import is_rules_branch
from rezerv_agents.logs import get_logger
from rezerv_agents.statemachine import RunState
from rezerv_agents.workspace import BRANCH_PREFIX

MAX_BODY_BYTES = 5 * 1024 * 1024
MAX_INSTRUCTION_CHARS = 4_000
SOURCE = "github"

_FIX = re.compile(r"\A\s*/agent\s+fix\b(?P<rest>.*)\Z", re.IGNORECASE | re.DOTALL)
_REMEMBER = re.compile(r"\A\s*/remember\b(?P<rest>.*)\Z", re.IGNORECASE | re.DOTALL)

_log = get_logger(__name__)


class Commenter(Protocol):
    async def comment(self, repo: str, number: int, body: str) -> None: ...


@dataclass(frozen=True)
class WebhookResponse:
    status: int
    outcome: str

    def body(self) -> dict[str, str]:
        return {"outcome": self.outcome}


@dataclass(frozen=True)
class Command:
    name: str  # "fix" | "remember"
    text: str


def parse_command(body: str) -> Command | None:
    """The command a comment starts with, if any. The rest of the comment is its argument."""
    for name, pattern in (("fix", _FIX), ("remember", _REMEMBER)):
        match = pattern.match(body)
        if match is not None:
            return Command(name=name, text=match.group("rest").strip())
    return None


class GitHubWebhooks:
    def __init__(
        self,
        *,
        store: RunStore,
        settings: Settings,
        github: Commenter,
        secret: str,
        rules: RuleStore | None = None,
    ) -> None:
        if not secret:
            raise ValueError("a webhook secret is required")
        self._store = store
        self._rules = rules if rules is not None else RuleStore(store.engine)
        self._settings = settings
        self._github = github
        self._secret = secret

    async def handle(
        self, *, event: str | None, delivery: str | None, signature: str | None, body: bytes
    ) -> WebhookResponse:
        if len(body) > MAX_BODY_BYTES:
            return WebhookResponse(413, "payload too large")
        if not verify_signature(self._secret, body, signature):
            _log.warning("github webhook with a bad signature", extra={"delivery": delivery, "event": event})
            return WebhookResponse(401, "invalid signature")
        if not event or not delivery:
            return WebhookResponse(400, "missing X-GitHub-Event or X-GitHub-Delivery")
        try:
            payload = json.loads(body)
        except ValueError:
            return WebhookResponse(400, "body is not JSON")
        if not isinstance(payload, dict):
            return WebhookResponse(400, "body is not a JSON object")
        if event == "ping":
            return WebhookResponse(200, "pong")
        repo = _str(payload, "repository", "full_name")
        if not self._settings.github.is_github_repo(repo):
            return WebhookResponse(202, "ignored: not a configured repo")
        if not await self._store.record_delivery(delivery, source=SOURCE, event=event):
            return WebhookResponse(200, "duplicate delivery: already processed")
        log = _log.bind(delivery=delivery, event=event, repo=repo)
        try:
            outcome = await self._dispatch(event, repo, payload)
        except Exception:
            log.exception("github webhook failed")
            await self._store.forget_delivery(delivery)  # let GitHub's redelivery try again
            return WebhookResponse(500, "internal error")
        await self._store.finish_delivery(delivery, outcome)
        log.info("github webhook handled", extra={"outcome": outcome})
        return WebhookResponse(200, outcome)

    # ------------------------------------------------------------------ events

    async def _dispatch(self, event: str, repo: str, payload: dict[str, Any]) -> str:
        if event == "pull_request":
            return await self._pull_request(repo, payload)
        if event == "issue_comment":
            return await self._comment(repo, payload)
        return f"ignored: event {event}"

    async def _pull_request(self, repo: str, payload: dict[str, Any]) -> str:
        if payload.get("action") != "closed":
            return f"ignored: pull_request {payload.get('action')}"
        pr = payload.get("pull_request") or {}
        number = int(pr.get("number") or 0)
        head = _str(pr, "head", "ref")
        if is_rules_branch(head):
            return await self._rules_pr_closed(repo, number, head, payload)
        run = await self._agent_run(repo, number, head)
        if run is None:
            return f"ignored: PR #{number} is not an agent PR"
        merged = bool(pr.get("merged"))
        actor = "github:" + (_str(payload, "sender", "login") or "unknown")
        updated = await self._store.close_pr(run.id, merged=merged, actor=actor)
        if updated is None:
            return f"ignored: {run.id} is already {run.state.value}"
        if updated.state in (RunState.DONE, RunState.CANCELLED):
            await self._remove_workspace(updated)
        return f"{run.id}: {updated.state.value}"

    async def _rules_pr_closed(self, repo: str, number: int, head: str, payload: dict[str, Any]) -> str:
        proposal = await self._rules.find_by_pr(repo, number) if number else None
        if proposal is None or proposal.pr_branch != head:
            return f"ignored: PR #{number} is not a rules PR"
        merged = bool((payload.get("pull_request") or {}).get("merged"))
        actor = "github:" + (_str(payload, "sender", "login") or "unknown")
        updated = await self._rules.pr_closed(proposal.id, merged=merged, actor=actor)
        if updated is None:
            return f"ignored: rule proposal #{proposal.id} is already {proposal.status}"
        return f"rule proposal #{proposal.id}: {updated.status}"

    async def _comment(self, repo: str, payload: dict[str, Any]) -> str:
        if payload.get("action") != "created":
            return f"ignored: issue_comment {payload.get('action')}"
        issue = payload.get("issue") or {}
        if not issue.get("pull_request"):
            return "ignored: comment on an issue, not a PR"
        comment = payload.get("comment") or {}
        user = comment.get("user") or {}
        login = str(user.get("login") or "")
        if user.get("type") == "Bot" or login.endswith("[bot]"):
            return "ignored: comment from a bot"
        command = parse_command(str(comment.get("body") or ""))
        if command is None:
            return "ignored: no command"
        number = int(issue.get("number") or 0)
        run = await self._store.find_run_by_pr(repo, number)
        if run is None:
            return f"ignored: PR #{number} is not an agent PR"
        if not self._settings.github.is_allowed(login):
            await self._reply(
                repo,
                number,
                f"Sorry, {login} is not on this pilot's list of people who can use agent commands, so I "
                "did nothing. Ask the pilot owner to add you.",
            )
            return f"refused: {login} is not allowed"
        actor = f"github:{login}"
        source = str(comment.get("html_url") or "")
        # identifies this command, so a redelivery after a failure is not handled twice
        key = f"github-comment:{comment['id']}" if isinstance(comment.get("id"), int) else None
        if command.name == "fix":
            return await self._fix(repo, number, run, actor, command.text, source, key)
        return await self._remember(repo, number, run, actor, command.text, key)

    async def _fix(
        self, repo: str, number: int, run: Run, actor: str, text: str, source: str, key: str | None
    ) -> str:
        if not text:
            await self._reply(repo, number, "Usage: `/agent fix <what to change>`. Nothing was started.")
            return "refused: empty /agent fix"
        if len(text) > MAX_INSTRUCTION_CHARS:
            await self._reply(
                repo, number, f"That instruction is too long (over {MAX_INSTRUCTION_CHARS} characters)."
            )
            return "refused: /agent fix too long"
        try:
            # Section 9.4: fixes can teach a rule (the Rule Drafter marks one-off fixes `not_a_rule`). The
            # fix and its proposal are saved together, so a failure cannot leave one without the other.
            fix = await self._store.request_fix(
                run.id, actor=actor, instruction=text, source=source, source_key=key, rule_repo=repo
            )
        except NotPrOpenError:
            await self._reply(
                repo,
                number,
                f"{run.id} is {run.state.value}. `/agent fix` works only while the PR is open and no other "
                "fix is running. Nothing was started.",
            )
            return f"refused: {run.id} is {run.state.value}"
        if fix.duplicate:
            return f"{run.id}: /agent fix #{fix.number} already queued (rule proposal #{fix.proposal_id})"
        await self._reply(
            repo,
            number,
            f"Working on `/agent fix` #{fix.number} for {run.id}. I'll push to this branch and comment "
            "here when the build, tests and review pass.",
        )
        return f"{run.id}: /agent fix #{fix.number} queued (rule proposal #{fix.proposal_id})"

    async def _remember(
        self, repo: str, number: int, run: Run, actor: str, text: str, key: str | None
    ) -> str:
        if not text:
            await self._reply(repo, number, "Usage: `/remember <rule>`. Nothing was saved.")
            return "refused: empty /remember"
        if len(text) > MAX_INSTRUCTION_CHARS:
            await self._reply(
                repo, number, f"That rule is too long (over {MAX_INSTRUCTION_CHARS} characters)."
            )
            return "refused: /remember too long"
        proposal = await self._store.add_rule_proposal(
            repo=repo, text=text, proposed_by=actor, source_run_id=run.id, source_key=key
        )
        await self._reply(
            repo,
            number,
            f"Saved as rule proposal #{proposal}. It will be drafted as a team rule; another pilot member "
            "reviews it in the Agent Console before a rules PR is opened.",
        )
        return f"{run.id}: rule proposal #{proposal} saved"

    # ------------------------------------------------------------------ helpers

    async def _agent_run(self, repo: str, number: int, head: str) -> Run | None:
        if not number or not head.startswith(BRANCH_PREFIX):
            return None
        run = await self._store.find_run_by_pr(repo, number)
        return run if run is not None and run.branch == head else None

    async def _reply(self, repo: str, number: int, text: str) -> None:
        try:
            await self._github.comment(repo, number, text)
        except GitHubError as exc:  # the state change already happened; a missing reply is not fatal
            _log.warning("could not reply on GitHub", extra={"repo": repo, "pr": number, "error": str(exc)})

    async def _remove_workspace(self, run: Run) -> None:
        if not run.workspace:
            return
        root = self._settings.workspaces_dir.resolve()
        path = Path(run.workspace).resolve()
        if path.parent != root or path.name != run.id:
            _log.warning("not removing a workspace outside workspaces_dir", extra={"path": str(path)})
            return
        await asyncio.to_thread(shutil.rmtree, path, True)


def _str(data: dict[str, Any], *keys: str) -> str:
    value: Any = data
    for key in keys:
        if not isinstance(value, dict):
            return ""
        value = value.get(key)
    return value if isinstance(value, str) else ""
