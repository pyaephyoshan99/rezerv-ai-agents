"""Keeping Asana in step (BUILD_SPEC.md sections 5 and 8.1): outbox rows for every change of an Asana run,
status/Run ID/Risk fields, the comments, strict order per run, retries and giving up; inbox processing with
retries; and the Events API poller."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from rezerv_agents.config import GitHubSettings, Settings
from rezerv_agents.db.asana_store import AsanaStore, backoff_seconds
from rezerv_agents.db.store import Change, RunStore
from rezerv_agents.domain.plan import Plan
from rezerv_agents.domain.run import Run
from rezerv_agents.integrations.asana_sync import (
    MAX_EVENT_ATTEMPTS,
    MAX_OUTBOX_ATTEMPTS,
    AsanaSync,
    render_plan_comment,
)
from rezerv_agents.statemachine import RunState
from tests.conftest import make_plan_dict
from tests.unit.asana_fake import (
    PROJECT,
    RISK,
    RUN_ID,
    STATUS,
    STATUS_OPTIONS,
    TASK_GID,
    FakeAsana,
    make_client,
    task_event,
    with_asana,
)
from tests.unit.test_pipeline import TASK

REPO = "acme/sandbox"


class Rig:
    def __init__(self, db: AsyncEngine, tmp_path: Path, *, poll: bool = False, **asana: Any) -> None:
        self.engine = db
        self.runs = RunStore(db)
        self.store = AsanaStore(db)
        base = Settings(
            workspaces_dir=tmp_path / "w",
            github=GitHubSettings(app_id="1", repos=(REPO,), allowed_users=("alice",)),
        )
        self.settings = with_asana(base, **asana)
        self.fake = FakeAsana()
        self.sync = AsanaSync(
            runs=self.runs, store=self.store, client=make_client(self.fake), settings=self.settings, poll=poll
        )

    async def asana_run(self, task_gid: str = TASK_GID) -> Run:
        return await self.runs.create_run(
            task=TASK, repo=REPO, created_by="asana:2001", asana_task_gid=task_gid
        )

    async def send_all(self) -> int:
        sent = 0
        while await self.sync.send_one():
            sent += 1
        return sent

    async def due_now(self, table: str = "asana_outbox") -> None:
        """Skip the backoff: make every pending row due."""
        async with self.engine.begin() as conn:
            await conn.execute(text(f"UPDATE {table} SET run_after = now() - interval '1 second'"))  # noqa: S608

    def status(self) -> str | None:
        return self.fake.field_option(TASK_GID, STATUS)


@pytest.fixture
def rig(db: AsyncEngine, tmp_path: Path) -> Rig:
    return Rig(db, tmp_path)


async def to_awaiting(rig: Rig, run: Run, *, risk: str | None = "medium") -> Run:
    job = await rig.runs.claim_job("t", run_id=run.id)
    assert job is not None
    return await rig.runs.apply(
        run.id,
        Change(
            plan=Plan.model_validate(make_plan_dict()),
            run_fields={"risk": risk} if risk else {},
            transitions=[
                (RunState.INTAKE, "intake"),
                (RunState.CONTEXT, "context"),
                (RunState.PLANNING, "planning"),
                (RunState.AWAITING_APPROVAL, "plan ready"),
            ],
            finish_job=job.id,
        ),
    )


# ---------------------------------------------------------------- outbox rows


async def test_outbox_rows_only_for_asana_runs(rig: Rig) -> None:
    cli_run = await rig.runs.create_run(task=TASK, repo=REPO, created_by="t")
    await rig.runs.transition(cli_run.id, RunState.FAILED, reason="x")
    assert await rig.store.outbox() == []

    run = await to_awaiting(rig, await rig.asana_run())
    await rig.runs.decide(run.id, "approve", actor="asana:2001", plan_version=None)
    rows = await rig.store.outbox(run.id)
    assert [r["to_state"] for r in rows] == [
        "RECEIVED",
        "INTAKE",
        "CONTEXT",
        "PLANNING",
        "AWAITING_APPROVAL",
        "APPROVED",
    ]


# ---------------------------------------------------------------- sending


async def test_new_run_sets_fields_and_says_it_started(rig: Rig) -> None:
    run = await rig.asana_run()
    assert await rig.send_all() == 1
    assert rig.status() == "Planning"
    assert rig.fake.field_option(TASK_GID, RUN_ID) == run.id
    assert rig.fake.comment_texts() == [
        f"Agent run {run.id} started on {REPO}. The agents are reading the task; "
        "a plan will be posted here for approval."
    ]
    assert [r["status"] for r in await rig.store.outbox()] == ["done"]


async def test_plan_ready_posts_the_plan_and_risk(rig: Rig) -> None:
    run = await to_awaiting(rig, await rig.asana_run())
    assert await rig.send_all() == 5
    assert rig.status() == "Plan ready"
    assert rig.fake.field_option(TASK_GID, RISK) == "Medium"  # matched case-insensitively
    comments = rig.fake.comment_texts()
    assert len(comments) == 2  # started + plan; INTAKE/CONTEXT/PLANNING only change the status field
    plan = comments[1]
    assert plan.startswith(f"Plan ready for {run.id} (version 1).")
    assert "/approve v1 to start" in plan
    assert "/revise <what to change>" in plan
    assert "/stop" in plan


async def test_human_decisions_and_pr_comments(rig: Rig) -> None:
    run = await to_awaiting(rig, await rig.asana_run())
    await rig.runs.decide(run.id, "revise", actor="asana:2001", plan_version=None, feedback="more tests")
    await rig.send_all()
    assert rig.status() == "Planning"
    assert "Revising the plan" in rig.fake.comment_texts()[-1]

    job = await rig.runs.claim_job("t", run_id=run.id)
    assert job is not None
    await rig.runs.apply(
        run.id,
        Change(
            plan=Plan.model_validate(make_plan_dict()),
            transitions=[(RunState.AWAITING_APPROVAL, "plan v2")],
            finish_job=job.id,
        ),
    )
    await rig.runs.decide(run.id, "approve", actor="asana:2001", plan_version=2)
    job = await rig.runs.claim_job("t", run_id=run.id)
    assert job is not None
    await rig.runs.apply(
        run.id,
        Change(
            run_fields={"pr_number": 42},
            transitions=[(s, "x") for s in (RunState.TESTING, RunState.CODING, RunState.REVIEWING)]
            + [(RunState.PR_OPEN, "approved")],
            finish_job=job.id,
        ),
    )
    await rig.runs.close_pr(run.id, merged=True, actor="github:alice")
    await rig.send_all()
    comments = rig.fake.comment_texts()
    plan_v2, approved, pr_ready, done = comments[-4:]
    assert "(version 2)" in plan_v2
    assert approved == f"Plan approved ({run.id}). The agents are writing tests and code now."
    assert pr_ready.startswith(
        "Draft PR ready for review: https://github.com/acme/sandbox/pull/42\nReview and merge it on GitHub."
    )
    assert done == f"PR merged. {run.id} is done."
    assert rig.status() == "Done"


@pytest.mark.parametrize(
    ("state", "status", "comment"),
    [
        (RunState.NEEDS_HUMAN, "Needs human", "R-0001 stopped and needs a person: budget exceeded"),
        (RunState.FAILED, "Needs human", "R-0001 failed: budget exceeded"),
    ],
)
async def test_stops_explain_why(rig: Rig, state: RunState, status: str, comment: str) -> None:
    run = await rig.asana_run()
    await rig.runs.transition(run.id, state, reason="budget exceeded")
    await rig.send_all()
    assert rig.status() == status
    assert rig.fake.comment_texts()[-1] == comment


async def test_manual_only_and_cancelled(rig: Rig) -> None:
    run = await rig.asana_run()
    job = await rig.runs.claim_job("t", run_id=run.id)
    assert job is not None
    await rig.runs.apply(
        run.id,
        Change(
            transitions=[(RunState.INTAKE, "x"), (RunState.MANUAL_ONLY, "touches payments")],
            finish_job=job.id,
        ),
    )
    await rig.send_all()
    assert rig.status() == "Needs human"
    assert (
        rig.fake.comment_texts()[-1]
        == f"This task should be done by a person, not the agents ({run.id}): touches payments"
    )

    other = await to_awaiting(rig, await rig.asana_run("5002"), risk=None)
    rig.fake.tasks["5002"] = {**rig.fake.tasks[TASK_GID], "gid": "5002"}
    await rig.runs.decide(other.id, "stop", actor="asana:2001", plan_version=None)
    await rig.send_all()
    assert rig.fake.comment_texts("5002")[-1] == f"{other.id} was cancelled: stopped at plan approval"


async def test_console_link(db: AsyncEngine, tmp_path: Path) -> None:
    rig = Rig(db, tmp_path, console_url="https://agents.example.test/")
    run = await rig.asana_run()
    await rig.send_all()
    # the Console routes with the URL fragment: a path like /runs/R-0001 is not a page it serves (review P2)
    assert rig.fake.comment_texts()[0].endswith(f"\n\nDetails: https://agents.example.test/#/runs/{run.id}")


async def test_long_reasons_are_clipped(rig: Rig) -> None:
    run = await rig.asana_run()
    await rig.runs.transition(run.id, RunState.NEEDS_HUMAN, reason="x" * 5_000)
    await rig.send_all()
    assert len(rig.fake.comment_texts()[-1]) < 1_100


def test_plan_comment_is_short() -> None:
    data = make_plan_dict()
    data["steps"] = [{"id": i, "description": f"step {i}"} for i in range(1, 16)]
    plan = Plan.model_validate(data)
    run = Run.model_validate(
        {
            "id": "R-0001",
            "number": 1,
            "repo": REPO,
            "task": TASK.model_dump(),
            "state": "AWAITING_APPROVAL",
            "reason": "",
            "created_by": "t",
            "created_at": "2026-12-08T00:00:00Z",
            "updated_at": "2026-12-08T00:00:00Z",
        }
    )
    comment = render_plan_comment(run, plan, 3)
    assert "10. step 10" in comment
    assert "11. step 11" not in comment
    assert "... and 5 more" in comment


# ---------------------------------------------------------------- order, retries, giving up


async def test_rows_of_a_run_are_sent_in_order_after_a_failure(rig: Rig) -> None:
    run = await rig.asana_run()
    await rig.runs.transition(run.id, RunState.NEEDS_HUMAN, reason="stuck")
    rig.fake.fail(f"/tasks/{TASK_GID}", 503)  # the first PUT fails
    assert await rig.sync.send_one()
    rows = await rig.store.outbox(run.id)
    assert [(r["to_state"], r["status"], r["attempts"]) for r in rows] == [
        ("RECEIVED", "pending", 1),
        ("NEEDS_HUMAN", "pending", 0),
    ]
    assert "503" in rows[0]["last_error"]
    assert not await rig.sync.send_one()  # the second row waits for the first (which is backing off)

    await rig.due_now()
    assert await rig.send_all() == 2
    assert rig.status() == "Needs human"  # not overwritten by the older "Planning"
    assert [c.split(" ")[0] for c in rig.fake.comment_texts()] == ["Agent", run.id]


async def test_other_runs_are_not_blocked(rig: Rig) -> None:
    await rig.asana_run()
    rig.fake.tasks["5002"] = {**rig.fake.tasks[TASK_GID], "gid": "5002"}
    await rig.asana_run("5002")
    rig.fake.fail(f"/tasks/{TASK_GID}", 503)
    await rig.send_all()
    assert [r["status"] for r in await rig.store.outbox()] == ["pending", "done"]


async def test_gives_up_after_max_attempts(rig: Rig) -> None:
    await rig.asana_run()
    rig.fake.fail(f"/tasks/{TASK_GID}", 503, times=MAX_OUTBOX_ATTEMPTS)
    for _ in range(MAX_OUTBOX_ATTEMPTS):
        await rig.due_now()
        assert await rig.sync.send_one()
    rows = await rig.store.outbox()
    assert rows[0]["status"] == "failed"
    assert rows[0]["attempts"] == MAX_OUTBOX_ATTEMPTS


async def test_missing_status_option_fails_at_once(rig: Rig) -> None:
    del rig.fake.status_options["Planning"]
    await rig.asana_run()
    assert await rig.sync.send_one()
    row = (await rig.store.outbox())[0]
    assert row["status"] == "failed"
    assert "has no option 'Planning'" in row["last_error"]
    assert "asana check" in row["last_error"]


def test_backoff_grows_and_is_capped() -> None:
    assert [backoff_seconds(n) for n in (1, 2, 3)] == [5, 10, 20]
    assert backoff_seconds(30) == 600


async def test_a_claimed_row_is_not_offered_twice(rig: Rig) -> None:
    await rig.asana_run()
    first = await rig.store.claim_outbox()
    assert first is not None
    assert await rig.store.claim_outbox() is None  # leased


# ---------------------------------------------------------------- inbox processing


async def test_inbox_event_starts_a_run(rig: Rig) -> None:
    await rig.store.add_events([task_event()], source="webhook")
    assert await rig.sync.process_one()
    assert not await rig.sync.process_one()
    assert await rig.store.event_outcomes() == [("done", "R-0001 started")]


async def test_inbox_retries_then_gives_up(rig: Rig) -> None:
    await rig.store.add_events([task_event()], source="webhook")
    rig.fake.fail(f"/tasks/{TASK_GID}", 500, times=MAX_EVENT_ATTEMPTS)
    for _ in range(MAX_EVENT_ATTEMPTS):
        await rig.due_now("asana_inbox")
        assert await rig.sync.process_one()
    [(status, outcome)] = await rig.store.event_outcomes()
    assert status == "failed"
    assert outcome.startswith("failed: AsanaError")
    assert await rig.runs.runs_for_task(TASK_GID) == []


async def test_inbox_retry_succeeds(rig: Rig) -> None:
    await rig.store.add_events([task_event()], source="webhook")
    rig.fake.fail("/users/me", 502)
    assert await rig.sync.process_one()
    await rig.due_now("asana_inbox")
    assert await rig.sync.process_one()
    assert await rig.store.event_outcomes() == [("done", "R-0001 started")]


# ---------------------------------------------------------------- poller


async def test_poller_starts_with_a_fresh_sync_token(db: AsyncEngine, tmp_path: Path) -> None:
    rig = Rig(db, tmp_path, poll=True)
    rig.fake.event_pages = [
        (412, {"errors": [{"message": "Sync token invalid"}], "sync": "s1"}),
        (200, {"data": [task_event()], "sync": "s2", "has_more": True}),
        (200, {"data": [task_event()], "sync": "s3", "has_more": False}),  # repeated: stored once
    ]
    assert not await rig.sync.poll_once()
    assert await rig.store.sync_token() == "s1"
    assert await rig.sync.poll_once()  # has_more
    assert not await rig.sync.poll_once()
    assert await rig.store.sync_token() == "s3"
    calls = rig.fake.calls("GET", "/events")
    assert [c.params.get("sync") for c in calls] == [None, "s1", "s2"]
    assert all(c.params["resource"] == PROJECT for c in calls)
    assert len(await rig.store.event_outcomes()) == 1


async def test_serve_runs_the_loops_until_stopped(db: AsyncEngine, tmp_path: Path) -> None:
    rig = Rig(db, tmp_path, poll=True, sync_interval_seconds=0.01, poll_interval_seconds=0.01)
    rig.fake.event_pages = [(200, {"data": [task_event()], "sync": "s1", "has_more": False})]
    stop = asyncio.Event()
    serving = asyncio.create_task(rig.sync.serve(stop))
    for _ in range(300):
        if rig.status() == "Planning":
            break
        await asyncio.sleep(0.01)
    stop.set()
    await asyncio.wait_for(serving, timeout=5)
    assert rig.status() == "Planning"  # polled -> run started -> outbox sent
    assert rig.fake.field_option(TASK_GID, RUN_ID) == "R-0001"
    assert STATUS_OPTIONS["Planning"] in [
        r.body["data"]["custom_fields"][STATUS] for r in rig.fake.calls("PUT", "/tasks")
    ]


async def test_a_failing_step_does_not_stop_serving(db: AsyncEngine, tmp_path: Path) -> None:
    rig = Rig(db, tmp_path, poll=True, sync_interval_seconds=0.01, poll_interval_seconds=0.01)
    rig.fake.fail("/events", 401, times=1_000)  # the poller keeps failing...
    await rig.asana_run()
    stop = asyncio.Event()
    serving = asyncio.create_task(rig.sync.serve(stop))
    for _ in range(300):
        if rig.status() == "Planning":  # ...while the outbox still works
            break
        await asyncio.sleep(0.01)
    stop.set()
    await asyncio.wait_for(serving, timeout=5)
    assert rig.status() == "Planning"
