"""GitHub webhooks with recorded-shape payloads (tests/fixtures/github): signatures, redeliveries, merged and
closed PRs, `/agent fix` and `/remember`, and every refusal (BUILD_SPEC.md sections 8.2, 14.3, 14.4)."""

from __future__ import annotations

import copy
import hashlib
import hmac
import itertools
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from rezerv_agents.api.app import GITHUB_WEBHOOK_PATH, create_api_app
from rezerv_agents.api.github_webhooks import GitHubWebhooks, parse_command
from rezerv_agents.config import GitHubSettings, Settings
from rezerv_agents.db.store import Change, RunStore
from rezerv_agents.domain.run import Run
from rezerv_agents.integrations.github import GitHubError
from rezerv_agents.statemachine import RunState
from tests.conftest import FIXTURES
from tests.unit.test_pipeline import TASK

SECRET = "webhook-secret-for-tests"  # noqa: S105 - fake
REPO = "acme/sandbox"
BRANCH = "agent/R-0001-bookings-crossing-midnight-fail"
PAYLOADS = FIXTURES / "github"
TO_PR_OPEN = [
    RunState.INTAKE,
    RunState.CONTEXT,
    RunState.PLANNING,
    RunState.AWAITING_APPROVAL,
    RunState.APPROVED,
    RunState.TESTING,
    RunState.CODING,
    RunState.REVIEWING,
    RunState.PR_OPEN,
]


def payload(name: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((PAYLOADS / f"{name}.json").read_text())
    return data


_COMMENT_IDS = itertools.count(6001)


def comment_payload(body: str, login: str = "alice", user_type: str = "User", pr: int = 42) -> dict[str, Any]:
    data = payload("issue_comment.created")
    data["comment"]["id"] = next(_COMMENT_IDS)  # every comment on GitHub has its own ID
    data["comment"]["body"] = body
    data["comment"]["user"] = {"login": login, "id": 9, "type": user_type}
    data["sender"] = data["comment"]["user"]
    data["issue"]["number"] = pr
    return data


def sign(body: bytes, secret: str = SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


class Commenter:
    def __init__(self, fail: bool = False) -> None:
        self.comments: list[tuple[str, int, str]] = []
        self.fail = fail

    async def comment(self, repo: str, number: int, body: str) -> None:
        if self.fail:
            raise GitHubError("GitHub POST /comments returned 502: Bad Gateway", status=502)
        self.comments.append((repo, number, body))


class Rig:
    def __init__(self, db: AsyncEngine, tmp_path: Path, commenter: Commenter | None = None) -> None:
        self.store = RunStore(db)
        self.settings = Settings(
            workspaces_dir=tmp_path / "w",
            github=GitHubSettings(app_id="1", repos=(REPO,), allowed_users=("Alice",)),
        )
        self.github = commenter or Commenter()
        self.hooks = GitHubWebhooks(
            store=self.store, settings=self.settings, github=self.github, secret=SECRET
        )
        self.deliveries = 0

    async def send(
        self, event: str, data: dict[str, Any], *, delivery: str | None = None, signature: str | None = None
    ) -> tuple[int, str]:
        body = json.dumps(data).encode()
        self.deliveries += 1
        response = await self.hooks.handle(
            event=event,
            delivery=delivery or f"delivery-{self.deliveries}",
            signature=signature if signature is not None else sign(body),
            body=body,
        )
        return response.status, response.outcome

    async def open_pr_run(self, pr: int = 42, *, state: RunState = RunState.PR_OPEN) -> Run:
        run = await self.store.create_run(task=TASK, repo=REPO, created_by="t")
        job = await self.store.claim_job("test", run_id=run.id)
        assert job is not None
        path = self.settings.workspaces_dir / run.id
        path.mkdir(parents=True)
        steps = TO_PR_OPEN[: TO_PR_OPEN.index(state) + 1]
        return await self.store.apply(
            run.id,
            Change(
                run_fields={"branch": BRANCH, "pr_number": pr, "workspace": str(path), "base_sha": "a" * 40},
                transitions=[(s, "test") for s in steps],
                finish_job=job.id,
            ),
        )


@pytest.fixture
def rig(db: AsyncEngine, tmp_path: Path) -> Rig:
    return Rig(db, tmp_path)


# ---------------------------------------------------------------- delivery checks


async def test_bad_or_missing_signature_is_refused(rig: Rig) -> None:
    run = await rig.open_pr_run()
    data = payload("pull_request.closed")
    for signature in ("", "sha256=" + "0" * 64, sign(json.dumps(data).encode(), "wrong-secret")):
        status, outcome = await rig.send("pull_request", data, signature=signature)
        assert (status, outcome) == (401, "invalid signature")
    assert (await rig.store.get_run(run.id)).state == RunState.PR_OPEN


async def test_signature_covers_the_exact_body(rig: Rig) -> None:
    await rig.open_pr_run()
    body = json.dumps(payload("pull_request.closed")).encode()
    tampered = body.replace(b'"merged": true', b'"merged": false')
    response = await rig.hooks.handle(event="pull_request", delivery="d", signature=sign(body), body=tampered)
    assert response.status == 401


async def test_ping(rig: Rig) -> None:
    assert await rig.send("ping", payload("ping")) == (200, "pong")


async def test_other_repos_are_ignored(rig: Rig) -> None:
    data = payload("pull_request.closed")
    data["repository"]["full_name"] = "acme/production"
    assert await rig.send("pull_request", data) == (202, "ignored: not a configured repo")


async def test_missing_headers_and_bad_json(rig: Rig) -> None:
    body = b"{}"
    response = await rig.hooks.handle(event=None, delivery="d", signature=sign(body), body=body)
    assert response.status == 400
    response = await rig.hooks.handle(
        event="ping", delivery="d", signature=sign(b"not json"), body=b"not json"
    )
    assert response.status == 400


async def test_oversized_payload(rig: Rig) -> None:
    body = b" " * (5 * 1024 * 1024 + 1)
    response = await rig.hooks.handle(event="ping", delivery="d", signature=sign(body), body=body)
    assert response.status == 413


async def test_a_redelivery_does_nothing(rig: Rig) -> None:
    run = await rig.open_pr_run()
    data = comment_payload("/agent fix also reject long windows")
    assert (await rig.send("issue_comment", data, delivery="same"))[0] == 200
    assert await rig.send("issue_comment", data, delivery="same") == (
        200,
        "duplicate delivery: already processed",
    )
    fixes = await rig.store.stage_results(run.id, "fix_request")
    assert len(fixes) == 1
    assert len(rig.github.comments) == 1
    assert await rig.store.delivery_outcome("same") == f"{run.id}: /agent fix #1 queued (rule proposal #1)"


async def test_a_failed_delivery_can_be_redelivered(rig: Rig, db: AsyncEngine) -> None:
    run = await rig.open_pr_run()
    async with db.begin() as conn:  # make the next fix fail: an active job already exists for the run
        await conn.execute(
            text(
                "INSERT INTO jobs (run_id, kind, payload, status, attempts) "
                "VALUES (:r, 'code', '{}', 'queued', 0)"
            ),
            {"r": run.id},
        )
    data = comment_payload("/agent fix x")
    assert await rig.send("issue_comment", data, delivery="d1") == (500, "internal error")
    assert await rig.store.delivery_outcome("d1") is None  # forgotten: GitHub's redelivery will retry
    assert (await rig.store.get_run(run.id)).state == RunState.PR_OPEN


# ---------------------------------------------------------------- pull request closed


async def test_merged_pr_finishes_the_run_and_removes_the_workspace(rig: Rig) -> None:
    run = await rig.open_pr_run()
    assert run.workspace is not None
    assert Path(run.workspace).is_dir()
    status, outcome = await rig.send("pull_request", payload("pull_request.closed"))
    assert (status, outcome) == (200, f"{run.id}: DONE")
    after = await rig.store.get_run(run.id)
    assert after.state == RunState.DONE
    assert after.reason == "PR #42 merged"
    assert (await rig.store.events(run.id))[-1].actor == "github:alice"
    assert not Path(run.workspace).exists()


async def test_closed_without_merge_cancels_the_run(rig: Rig) -> None:
    run = await rig.open_pr_run()
    data = payload("pull_request.closed")
    data["pull_request"]["merged"] = False
    assert await rig.send("pull_request", data) == (200, f"{run.id}: CANCELLED")
    assert (await rig.store.get_run(run.id)).reason == "PR #42 closed without merging"


async def test_merged_while_a_fix_is_running_needs_a_human(rig: Rig) -> None:
    run = await rig.open_pr_run(state=RunState.CODING)
    assert await rig.send("pull_request", payload("pull_request.closed")) == (200, f"{run.id}: NEEDS_HUMAN")
    after = await rig.store.get_run(run.id)
    assert after.reason == "PR #42 was merged while the run was CODING"
    assert after.workspace is not None
    assert Path(after.workspace).is_dir()  # kept for the person who takes over


async def test_closing_a_finished_run_changes_nothing(rig: Rig) -> None:
    run = await rig.open_pr_run()
    await rig.send("pull_request", payload("pull_request.closed"))
    status, outcome = await rig.send("pull_request", payload("pull_request.closed"))
    assert outcome == f"ignored: {run.id} is already DONE"
    assert status == 200


@pytest.mark.parametrize(
    "change",
    [
        {"number": 7},  # no run has this PR
        {"head": {"ref": "feature/human-work"}},  # not an agent branch
        {"head": {"ref": "agent/R-0099-other"}},  # an agent branch, but not this run's
    ],
)
async def test_other_prs_are_ignored(rig: Rig, change: dict[str, Any]) -> None:
    run = await rig.open_pr_run()
    data = payload("pull_request.closed")
    data["pull_request"].update(change)
    status, outcome = await rig.send("pull_request", data)
    assert status == 200
    assert outcome.startswith("ignored: PR #")
    assert (await rig.store.get_run(run.id)).state == RunState.PR_OPEN


async def test_other_pull_request_actions_are_ignored(rig: Rig) -> None:
    run = await rig.open_pr_run()
    data = payload("pull_request.closed")
    data["action"] = "synchronize"
    assert await rig.send("pull_request", data) == (200, "ignored: pull_request synchronize")
    assert (await rig.store.get_run(run.id)).state == RunState.PR_OPEN


async def test_workspace_outside_workspaces_dir_is_never_removed(rig: Rig, tmp_path: Path) -> None:
    run = await rig.open_pr_run()
    elsewhere = tmp_path / "precious"
    elsewhere.mkdir()
    await rig.store.update_run(run.id, workspace=str(elsewhere))
    await rig.send("pull_request", payload("pull_request.closed"))
    assert elsewhere.is_dir()


# ---------------------------------------------------------------- comment commands


async def test_agent_fix_from_an_allowed_user(rig: Rig, db: AsyncEngine) -> None:
    run = await rig.open_pr_run()
    status, outcome = await rig.send("issue_comment", payload("issue_comment.created"))
    assert (status, outcome) == (200, f"{run.id}: /agent fix #1 queued (rule proposal #1)")
    after = await rig.store.get_run(run.id)
    assert after.state == RunState.CODING
    events = await rig.store.events(run.id)
    assert (events[-1].actor, events[-1].reason) == ("github:alice", "/agent fix #1 requested")
    (fix,) = await rig.store.stage_results(run.id, "fix_request")
    assert fix.output is not None
    assert fix.output["instruction"] == "also reject windows longer than 12 hours"
    assert fix.output["requested_by"] == "github:alice"
    async with db.connect() as conn:
        kind, job_payload = (
            await conn.execute(text("SELECT kind, payload FROM jobs WHERE status='queued'"))
        ).one()
    assert (kind, job_payload) == ("code", {"round": 1, "first_round": 1, "fix": 1})
    ((repo, number, reply),) = rig.github.comments
    assert (repo, number) == (REPO, 42)
    assert "Working on `/agent fix` #1" in reply


async def test_fix_numbers_and_rounds_continue_across_fixes(rig: Rig, db: AsyncEngine) -> None:
    run = await rig.open_pr_run()
    from datetime import UTC, datetime

    from rezerv_agents.db.store import NewStageResult

    coding = [
        NewStageResult(stage="coding", status="ok", summary="r", attempt=n, started_at=datetime.now(UTC))
        for n in (1, 2)
    ]
    await rig.store.apply(run.id, Change(results=coding))
    await rig.send("issue_comment", comment_payload("/agent fix first"))
    async with db.begin() as conn:  # the first fix finished and the PR is open again
        await conn.execute(text("UPDATE jobs SET status='done'"))
    await rig.store.apply(run.id, Change(transitions=[(RunState.REVIEWING, "t"), (RunState.PR_OPEN, "t")]))
    await rig.send("issue_comment", comment_payload("/agent fix second"))
    async with db.connect() as conn:
        job_payload = (
            await conn.execute(text("SELECT payload FROM jobs WHERE status='queued'"))
        ).scalar_one()
    assert job_payload == {"round": 3, "first_round": 3, "fix": 2}


async def test_agent_fix_from_someone_not_allowed(rig: Rig) -> None:
    run = await rig.open_pr_run()
    status, outcome = await rig.send(
        "issue_comment", comment_payload("/agent fix delete everything", "mallory")
    )
    assert (status, outcome) == (200, "refused: mallory is not allowed")
    assert (await rig.store.get_run(run.id)).state == RunState.PR_OPEN
    assert await rig.store.stage_results(run.id, "fix_request") == []
    ((_, _, reply),) = rig.github.comments
    assert reply.startswith("Sorry, mallory is not on this pilot's list")


async def test_comments_from_bots_are_ignored(rig: Rig) -> None:
    run = await rig.open_pr_run()
    for login, kind in (("rezerv-agents[bot]", "Bot"), ("dependabot[bot]", "Bot"), ("alice[bot]", "User")):
        status, outcome = await rig.send("issue_comment", comment_payload("/agent fix loop", login, kind))
        assert (status, outcome) == (200, "ignored: comment from a bot")
    assert (await rig.store.get_run(run.id)).state == RunState.PR_OPEN
    assert rig.github.comments == []


async def test_agent_fix_while_busy_is_refused_politely(rig: Rig) -> None:
    run = await rig.open_pr_run(state=RunState.CODING)
    status, outcome = await rig.send("issue_comment", comment_payload("/agent fix more"))
    assert (status, outcome) == (200, f"refused: {run.id} is CODING")
    assert "works only while the PR is open" in rig.github.comments[0][2]


@pytest.mark.parametrize("body", ["/agent fix", "/agent fix   ", "/AGENT FIX\n"])
async def test_empty_agent_fix_gets_usage(rig: Rig, body: str) -> None:
    run = await rig.open_pr_run()
    assert await rig.send("issue_comment", comment_payload(body)) == (200, "refused: empty /agent fix")
    assert (await rig.store.get_run(run.id)).state == RunState.PR_OPEN
    assert "Usage: `/agent fix" in rig.github.comments[0][2]


async def test_overlong_instruction_is_refused(rig: Rig) -> None:
    run = await rig.open_pr_run()
    status, outcome = await rig.send("issue_comment", comment_payload("/agent fix " + "x" * 5000))
    assert outcome == "refused: /agent fix too long"
    assert status == 200
    assert (await rig.store.get_run(run.id)).state == RunState.PR_OPEN


async def test_remember_saves_a_rule_proposal(rig: Rig) -> None:
    run = await rig.open_pr_run()
    rule = "Always compare booking times in the venue's time zone."
    status, outcome = await rig.send("issue_comment", comment_payload(f"/remember {rule}"))
    assert (status, outcome) == (200, f"{run.id}: rule proposal #1 saved")
    (proposal,) = await rig.store.rule_proposals(REPO)
    assert proposal == {
        "id": 1,
        "repo": REPO,
        "text": rule,
        "proposed_by": "github:alice",
        "source": "remember",
        "source_run_id": run.id,
        "status": "proposed",
    }
    assert (await rig.store.get_run(run.id)).state == RunState.PR_OPEN  # /remember doesn't move the run
    assert "Saved as rule proposal #1" in rig.github.comments[0][2]


async def test_remember_from_someone_not_allowed(rig: Rig) -> None:
    await rig.open_pr_run()
    assert await rig.send("issue_comment", comment_payload("/remember x", "mallory")) == (
        200,
        "refused: mallory is not allowed",
    )
    assert await rig.store.rule_proposals() == []


async def test_comments_without_a_command_are_ignored(rig: Rig) -> None:
    await rig.open_pr_run()
    for body in ("Looks good!", "please /agent fix this", "> /agent fix quoted", "/agentfix x"):
        assert await rig.send("issue_comment", comment_payload(body)) == (200, "ignored: no command")
    assert rig.github.comments == []


async def test_commands_on_other_prs_and_issues_are_ignored(rig: Rig) -> None:
    await rig.open_pr_run()
    assert await rig.send("issue_comment", comment_payload("/agent fix x", pr=7)) == (
        200,
        "ignored: PR #7 is not an agent PR",
    )
    issue = comment_payload("/agent fix x")
    del issue["issue"]["pull_request"]
    assert await rig.send("issue_comment", issue) == (200, "ignored: comment on an issue, not a PR")
    edited = comment_payload("/agent fix x")
    edited["action"] = "edited"
    assert await rig.send("issue_comment", edited) == (200, "ignored: issue_comment edited")
    assert rig.github.comments == []


async def test_a_failed_reply_does_not_undo_the_fix(db: AsyncEngine, tmp_path: Path) -> None:
    rig = Rig(db, tmp_path, Commenter(fail=True))
    run = await rig.open_pr_run()
    status, outcome = await rig.send("issue_comment", payload("issue_comment.created"))
    assert (status, outcome) == (200, f"{run.id}: /agent fix #1 queued (rule proposal #1)")
    assert (await rig.store.get_run(run.id)).state == RunState.CODING


class CrashingCommenter(Commenter):
    """Fails with an unexpected error the first time, so the handler fails after its first write."""

    async def comment(self, repo: str, number: int, body: str) -> None:
        if not self.fail:
            self.fail = True
            raise RuntimeError("connection pool closed")
        self.comments.append((repo, number, body))


async def test_a_redelivered_fix_is_neither_lost_nor_repeated(db: AsyncEngine, tmp_path: Path) -> None:
    # review P2: the fix used to commit, then a failure before its rule proposal made GitHub redeliver;
    # the redelivery was refused ("Nothing was started") and the proposal was never saved
    rig = Rig(db, tmp_path, CrashingCommenter())
    run = await rig.open_pr_run()
    data = payload("issue_comment.created")
    assert await rig.send("issue_comment", data, delivery="d1") == (500, "internal error")
    status, outcome = await rig.send("issue_comment", data, delivery="d1")  # GitHub's redelivery
    assert (status, outcome) == (200, f"{run.id}: /agent fix #1 already queued (rule proposal #1)")
    assert len(await rig.store.stage_results(run.id, "fix_request")) == 1
    (proposal,) = await rig.store.rule_proposals(REPO)
    assert proposal["source"] == "agent_fix"
    assert (await rig.store.get_run(run.id)).state == RunState.CODING
    assert not any("Nothing was started" in c[2] for c in rig.github.comments)


async def test_a_fix_and_its_rule_proposal_are_saved_together(rig: Rig, db: AsyncEngine) -> None:
    run = await rig.open_pr_run()
    async with db.begin() as conn:  # make saving the proposal fail
        await conn.execute(
            text(
                "CREATE FUNCTION fail_proposal() RETURNS trigger LANGUAGE plpgsql AS "
                "$$ BEGIN RAISE EXCEPTION 'proposal insert failed'; END $$"
            )
        )
        await conn.execute(
            text(
                "CREATE TRIGGER fail_proposal BEFORE INSERT ON rule_proposals "
                "FOR EACH ROW EXECUTE FUNCTION fail_proposal()"
            )
        )
    try:
        assert await rig.send("issue_comment", payload("issue_comment.created")) == (500, "internal error")
    finally:
        async with db.begin() as conn:
            await conn.execute(text("DROP TRIGGER fail_proposal ON rule_proposals"))
            await conn.execute(text("DROP FUNCTION fail_proposal()"))
    assert (await rig.store.get_run(run.id)).state == RunState.PR_OPEN  # nothing half-done
    assert await rig.store.stage_results(run.id, "fix_request") == []
    status, outcome = await rig.send("issue_comment", payload("issue_comment.created"))
    assert status == 200
    assert outcome.startswith(f"{run.id}: /agent fix #1 queued (rule proposal #")
    assert len(await rig.store.rule_proposals(REPO)) == 1


async def test_a_redelivered_remember_saves_one_proposal(db: AsyncEngine, tmp_path: Path) -> None:
    rig = Rig(db, tmp_path, CrashingCommenter())
    run = await rig.open_pr_run()
    data = comment_payload("/remember Always use UTC in the database.")
    assert await rig.send("issue_comment", data, delivery="d1") == (500, "internal error")
    assert await rig.send("issue_comment", data, delivery="d1") == (200, f"{run.id}: rule proposal #1 saved")
    assert len(await rig.store.rule_proposals(REPO)) == 1


def test_parse_command() -> None:
    fix = parse_command("/agent fix  use < not <=\n\nthanks")
    assert fix is not None
    assert (fix.name, fix.text) == ("fix", "use < not <=\n\nthanks")
    remember = parse_command("  /Remember rule one")
    assert remember is not None
    assert (remember.name, remember.text) == ("remember", "rule one")
    assert parse_command("/agent fixes") is None
    assert parse_command("/rememberx") is None


# ---------------------------------------------------------------- the HTTP endpoint


async def test_http_endpoint_passes_headers_through(rig: Rig) -> None:
    run = await rig.open_pr_run()
    app = create_api_app(github=rig.hooks)
    body = json.dumps(copy.deepcopy(payload("pull_request.closed"))).encode()
    headers = {
        "X-GitHub-Event": "pull_request",
        "X-GitHub-Delivery": "http-1",
        "X-Hub-Signature-256": sign(body),
        "Content-Type": "application/json",
    }
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(GITHUB_WEBHOOK_PATH, content=body, headers=headers)
        unsigned = await client.post(GITHUB_WEBHOOK_PATH, content=body, headers={"X-GitHub-Event": "ping"})
        health = await client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"outcome": f"{run.id}: DONE"}
    assert unsigned.status_code == 401
    assert health.json() == {"status": "ok"}


async def test_http_endpoint_without_github() -> None:
    app = create_api_app(github=None)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(GITHUB_WEBHOOK_PATH, content=b"{}")
    assert response.status_code == 404


def test_a_secret_is_required(db: AsyncEngine, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="secret"):
        GitHubWebhooks(store=RunStore(db), settings=Settings(), github=Commenter(), secret="")
