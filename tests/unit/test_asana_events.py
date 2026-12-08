"""What Asana events do (BUILD_SPEC.md section 8.1): the "Ready for agent" trigger and every reason it does
not fire, and the comment commands /approve, /revise, /stop, /remember with their refusals."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from rezerv_agents.config import GitHubSettings, Settings
from rezerv_agents.db.asana_store import AsanaStore
from rezerv_agents.db.store import Change, RunStore, TaskBusyError
from rezerv_agents.domain.plan import Plan
from rezerv_agents.domain.run import Run
from rezerv_agents.integrations.asana_events import AsanaEvents, parse_command
from rezerv_agents.statemachine import RunState
from tests.conftest import make_plan_dict
from tests.unit.asana_fake import (
    ALICE,
    BOT,
    MALLORY,
    REPO_FIELD,
    STATUS,
    TASK_GID,
    FakeAsana,
    fixture,
    make_client,
    task_event,
    with_asana,
)
from tests.unit.test_pipeline import TASK

REPO = "acme/sandbox"
TO_AWAITING = [RunState.INTAKE, RunState.CONTEXT, RunState.PLANNING, RunState.AWAITING_APPROVAL]


def comment_event(story_gid: str, user: str = ALICE) -> dict[str, Any]:
    event = fixture("event.comment_added")
    event["resource"]["gid"] = story_gid
    event["user"]["gid"] = user
    return event


class Rig:
    def __init__(self, db: AsyncEngine, tmp_path: Path, **asana: Any) -> None:
        self.runs = RunStore(db)
        self.asana_store = AsanaStore(db)
        base = Settings(
            workspaces_dir=tmp_path / "w",
            github=GitHubSettings(app_id="1", repos=(REPO,), allowed_users=("alice",)),
        )
        self.settings = with_asana(base, **asana)
        self.fake = FakeAsana()
        self.events = AsanaEvents(runs=self.runs, client=make_client(self.fake), settings=self.settings)

    async def process(self, event: dict[str, Any]) -> str:
        return await self.events.process(event)

    async def comment(self, text: str, author: str = ALICE) -> str:
        story = self.fake.add_comment(TASK_GID, text, author=author)
        return await self.process(comment_event(story, user=author))

    async def waiting_run(self) -> Run:
        run = await self.runs.create_run(task=TASK, repo=REPO, created_by="t", asana_task_gid=TASK_GID)
        job = await self.runs.claim_job("test", run_id=run.id)
        assert job is not None
        return await self.runs.apply(
            run.id,
            Change(
                plan=Plan.model_validate(make_plan_dict()),
                transitions=[(s, "test") for s in TO_AWAITING],
                finish_job=job.id,
            ),
        )


@pytest.fixture
def rig(db: AsyncEngine, tmp_path: Path) -> Rig:
    return Rig(db, tmp_path)


# ---------------------------------------------------------------- trigger


async def test_ready_for_agent_starts_a_run(rig: Rig) -> None:
    rig.fake.add_comment(TASK_GID, "Seen on mobile too.", author=MALLORY)
    outcome = await rig.process(task_event())
    assert outcome == "R-0001 started"
    run = await rig.runs.get_run("R-0001")
    assert run.repo == REPO
    assert run.asana_task_gid == TASK_GID
    assert run.created_by == f"asana:{ALICE}"
    assert run.task.source == f"asana:{TASK_GID}"
    assert run.task.task_type == "bug"
    assert "returns 400" in run.task.description
    assert "Seen on mobile too." in run.task.description
    assert run.state == RunState.RECEIVED
    assert [o["to_state"] for o in await rig.asana_store.outbox()] == ["RECEIVED"]


async def test_trigger_is_ignored_while_a_run_is_active(rig: Rig) -> None:
    await rig.process(task_event())
    assert (
        await rig.process(task_event(field_gid=REPO_FIELD))
        == "ignored: R-0001 is already working on this task"
    )
    assert len(await rig.runs.runs_for_task(TASK_GID)) == 1
    assert rig.fake.comment_texts() == []


async def test_two_triggers_at_once_start_one_run(rig: Rig) -> None:
    # the webhook and the poller (or two workers) can see the trigger at the same moment (review P2)
    outcomes = await asyncio.gather(rig.process(task_event()), rig.process(task_event(field_gid=REPO_FIELD)))
    assert sorted(outcomes) == ["R-0001 started", "ignored: R-0001 is already working on this task"]
    assert len(await rig.runs.runs_for_task(TASK_GID)) == 1


async def test_the_store_refuses_a_second_active_run_for_a_task(rig: Rig) -> None:
    async def start() -> Run:
        return await rig.runs.create_run(task=TASK, repo="/r", created_by="t", asana_task_gid=TASK_GID)

    results = await asyncio.gather(start(), start(), start(), return_exceptions=True)
    started = [r for r in results if isinstance(r, Run)]
    busy = [r for r in results if isinstance(r, TaskBusyError)]
    assert (len(started), len(busy)) == (1, 2)
    assert busy[0].run_id == started[0].id
    # runs without a task, and runs for other tasks, are not affected
    await rig.runs.create_run(task=TASK, repo="/r", created_by="t")
    await rig.runs.create_run(task=TASK, repo="/r", created_by="t", asana_task_gid="5002")


async def test_a_finished_task_can_start_again(rig: Rig) -> None:
    await rig.process(task_event())
    await rig.runs.transition("R-0001", RunState.FAILED, reason="test")
    assert await rig.process(task_event()) == "R-0002 started"


async def test_not_allowed_user_gets_a_reply_and_nothing_starts(rig: Rig) -> None:
    outcome = await rig.process(task_event(user=MALLORY))
    assert outcome == f"refused: user {MALLORY} is not allowed"
    assert await rig.runs.runs_for_task(TASK_GID) == []
    assert "only people on the agent pilot's list" in rig.fake.comment_texts()[0]


async def test_event_without_user_is_not_allowed(rig: Rig) -> None:
    event = task_event()
    event["user"] = None
    assert (await rig.process(event)).startswith("refused: user None")


async def test_repo_not_set(rig: Rig) -> None:
    rig.fake.set_option(TASK_GID, REPO_FIELD, None)
    assert await rig.process(task_event()) == "refused: Repo is not set"
    assert "Set the Repo field" in rig.fake.comment_texts()[0]
    assert await rig.runs.runs_for_task(TASK_GID) == []


async def test_repo_option_not_mapped(rig: Rig) -> None:
    rig.fake.set_option(TASK_GID, REPO_FIELD, "Website")
    assert await rig.process(task_event()) == "refused: repo option 'Website' is not in asana.repos"
    assert "not set up for the repo 'Website'" in rig.fake.comment_texts()[0]


async def test_repo_mapping_to_a_missing_path(db: AsyncEngine, tmp_path: Path) -> None:
    rig = Rig(db, tmp_path, repos={"Sandbox": str(tmp_path / "nope")})
    assert (await rig.process(task_event())).startswith("refused:")
    assert "setup for 'Sandbox' is broken" in rig.fake.comment_texts()[0]


async def test_local_repo_mapping(db: AsyncEngine, tmp_path: Path, source_repo: Path) -> None:
    rig = Rig(db, tmp_path, repos={"Sandbox": str(source_repo)})
    assert await rig.process(task_event()) == "R-0001 started"
    assert (await rig.runs.get_run("R-0001")).repo == str(source_repo.resolve())


@pytest.mark.parametrize(
    ("change", "outcome"),
    [
        ("status", "ignored: Agent status is 'Planning'"),
        ("project", "ignored: task 5001 is not in the pilot project"),
        ("completed", "ignored: task 5001 is completed"),
    ],
)
async def test_trigger_conditions(rig: Rig, change: str, outcome: str) -> None:
    task = rig.fake.tasks[TASK_GID]
    if change == "status":
        rig.fake.set_option(TASK_GID, STATUS, "Planning")
    elif change == "project":
        task["memberships"] = [{"project": {"gid": "7999"}}]
    else:
        task["completed"] = True
    assert await rig.process(task_event()) == outcome
    assert await rig.runs.runs_for_task(TASK_GID) == []
    assert rig.fake.comment_texts() == []


async def test_events_from_the_bot_are_ignored(rig: Rig) -> None:
    assert await rig.process(task_event(user=BOT)) == "ignored: caused by the bot"
    assert rig.fake.calls("GET", f"/tasks/{TASK_GID}") == []


async def test_other_task_changes_are_ignored(rig: Rig) -> None:
    event = task_event()
    event["change"] = {"field": "name", "action": "changed"}
    assert await rig.process(event) == "ignored: task name changed"
    assert await rig.process({"action": "deleted", "resource": {"gid": "1", "resource_type": "task"}}) == (
        "ignored: task deleted"
    )
    assert await rig.process({"action": "changed"}) == "ignored: no resource"
    assert await rig.process({"resource": {"gid": "../x", "resource_type": "task"}}) == "ignored: no resource"


async def test_deleted_task_is_ignored_not_retried(rig: Rig) -> None:
    assert await rig.process(task_event(task="5999")) == "ignored: task 5999 not readable (404)"


async def test_server_errors_are_raised_for_retry(rig: Rig) -> None:
    rig.fake.fail(f"/tasks/{TASK_GID}", 500)
    with pytest.raises(Exception, match="500"):
        await rig.process(task_event())


# ---------------------------------------------------------------- commands


def test_parse_command() -> None:
    assert parse_command("/approve") is not None
    command = parse_command("  /Revise  Use a TimeSpan instead.\nThanks")
    assert command is not None
    assert (command.name, command.text) == ("revise", "Use a TimeSpan instead.\nThanks")
    assert parse_command("/approved") is None
    assert parse_command("I /approve") is None
    assert parse_command("/agent fix x") is None


async def test_approve(rig: Rig) -> None:
    run = await rig.waiting_run()
    assert await rig.comment("/approve") == f"{run.id}: approve"
    approved = await rig.runs.get_run(run.id)
    assert approved.state == RunState.APPROVED
    events = await rig.runs.events(run.id)
    assert events[-1].actor == f"asana:{ALICE}"
    assert (await rig.runs.plans(run.id))[-1].approved_by == f"asana:{ALICE}"


async def _revise_to_v2(rig: Rig, run: Run) -> None:
    await rig.runs.decide(run.id, "revise", actor="other", plan_version=1, feedback="more")
    job = await rig.runs.claim_job("test", run_id=run.id)
    assert job is not None
    await rig.runs.apply(
        run.id,
        Change(
            plan=Plan.model_validate(make_plan_dict()),
            transitions=[(RunState.AWAITING_APPROVAL, "v2")],
            finish_job=job.id,
        ),
    )


async def test_approve_names_the_plan_version(rig: Rig) -> None:
    run = await rig.waiting_run()
    await _revise_to_v2(rig, run)
    assert await rig.comment("/approve v1") == f"refused: {run.id} now has plan v2"
    assert "now has plan v2, not v1" in rig.fake.comment_texts()[-1]
    assert "/approve v2" in rig.fake.comment_texts()[-1]
    # no version, after a revision
    assert await rig.comment("/approve") == f"refused: {run.id} now has plan v2"
    assert (await rig.runs.get_run(run.id)).state == RunState.AWAITING_APPROVAL
    assert all(p.approved_by is None for p in await rig.runs.plans(run.id))
    assert await rig.comment("/approve V2 looks good") == f"{run.id}: approve"
    assert (await rig.runs.plans(run.id))[-1].approved_by == f"asana:{ALICE}"


async def test_approve_with_text_that_is_not_a_version(rig: Rig) -> None:
    run = await rig.waiting_run()
    assert await rig.comment("/approve looks good") == f"{run.id}: approve"  # v1 is the only plan


async def test_revise_passes_feedback(rig: Rig) -> None:
    run = await rig.waiting_run()
    assert await rig.comment("/revise Also cover 24:00.") == f"{run.id}: revise"
    assert (await rig.runs.get_run(run.id)).state == RunState.PLANNING
    assert (await rig.runs.plans(run.id))[-1].feedback == "Also cover 24:00."


async def test_stop(rig: Rig) -> None:
    run = await rig.waiting_run()
    assert await rig.comment("/STOP") == f"{run.id}: stop"
    assert (await rig.runs.get_run(run.id)).state == RunState.CANCELLED


async def test_commands_need_the_run_to_wait_for_approval(rig: Rig) -> None:
    run = await rig.runs.create_run(task=TASK, repo=REPO, created_by="t", asana_task_gid=TASK_GID)
    assert await rig.comment("/stop") == f"refused: {run.id} is RECEIVED"
    assert "not waiting for plan approval" in rig.fake.comment_texts()[0]
    assert "kill switch" in rig.fake.comment_texts()[0]
    assert (await rig.runs.get_run(run.id)).state == RunState.RECEIVED


async def test_not_allowed_author_cannot_approve(rig: Rig) -> None:
    run = await rig.waiting_run()
    assert await rig.comment("/approve", author=MALLORY) == f"refused: user {MALLORY} is not allowed"
    assert (await rig.runs.get_run(run.id)).state == RunState.AWAITING_APPROVAL
    assert "can use /approve" in rig.fake.comment_texts()[0]


async def test_comment_author_counts_not_event_user(rig: Rig) -> None:
    """The story's author is read from the API; a forged event user does not make a comment allowed."""
    run = await rig.waiting_run()
    story = rig.fake.add_comment(TASK_GID, "/approve", author=MALLORY)
    assert (await rig.process(comment_event(story, user=ALICE))).startswith("refused")
    assert (await rig.runs.get_run(run.id)).state == RunState.AWAITING_APPROVAL


async def test_remember(rig: Rig) -> None:
    run = await rig.waiting_run()
    assert (
        await rig.comment("/remember Use DateTimeOffset for bookings") == f"{run.id}: rule proposal #1 saved"
    )
    proposals = await rig.runs.rule_proposals(REPO)
    assert proposals[0]["text"] == "Use DateTimeOffset for bookings"
    assert proposals[0]["proposed_by"] == f"asana:{ALICE}"
    assert proposals[0]["source_run_id"] == run.id
    assert "rule proposal #1" in rig.fake.comment_texts()[0]
    assert await rig.comment("/remember") == "refused: empty /remember"


async def test_remember_processed_twice_saves_one_proposal(rig: Rig) -> None:
    # the inbox retries an event whose processing failed part-way; the comment's story is the key
    run = await rig.waiting_run()
    story = rig.fake.add_comment(TASK_GID, "/remember Use DateTimeOffset for bookings", author=ALICE)
    assert await rig.process(comment_event(story)) == f"{run.id}: rule proposal #1 saved"
    assert await rig.process(comment_event(story)) == f"{run.id}: rule proposal #1 saved"
    assert len(await rig.runs.rule_proposals(REPO)) == 1


async def test_too_long_command(rig: Rig) -> None:
    await rig.waiting_run()
    assert await rig.comment("/revise " + "x" * 5_000) == "refused: /revise too long"


async def test_comments_that_do_nothing(rig: Rig) -> None:
    assert await rig.comment("/approve") == "ignored: no agent run on this task"
    await rig.waiting_run()
    assert await rig.comment("Looks good to me") == "ignored: no command"
    bot_story = rig.fake.add_comment(TASK_GID, "/approve", author=BOT)
    assert await rig.process(comment_event(bot_story, user=ALICE)) == "ignored: the bot's own comment"
    rig.fake.stories[TASK_GID][-1]["resource_subtype"] = "assigned"
    assert await rig.process(comment_event(bot_story, user=ALICE)) == "ignored: story assigned"
    event = comment_event("6999")
    event["resource"]["resource_subtype"] = "marked_complete"
    assert await rig.process(event) == "ignored: story marked_complete"
    assert rig.fake.comment_texts() == []
