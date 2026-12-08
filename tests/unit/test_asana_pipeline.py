"""M6 "done when", end to end without network: an Asana webhook says "Ready for agent" -> a run starts ->
the plan summary is posted -> `/approve` in a comment continues the run -> the draft PR link is posted back.

Asana is ``FakeAsana`` (in memory), GitHub is the M5 rig (a local bare repo + ``FakeGitHubApi``), agents are
``FakeRuntime`` and build/test results are scripted.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any

from rezerv_agents.api.asana_webhooks import AsanaWebhooks
from rezerv_agents.db.asana_store import AsanaStore
from rezerv_agents.integrations.asana_sync import AsanaSync
from rezerv_agents.jobs import JobRunner
from rezerv_agents.runtime.fake import FakeRuntime
from rezerv_agents.statemachine import RunState
from tests.unit.asana_fake import (
    ALICE,
    RUN_ID,
    TASK_GID,
    FakeAsana,
    fixture,
    make_client,
    task_event,
    with_asana,
)
from tests.unit.test_github_pipeline import Rig, first_run_script, rig  # noqa: F401 - the fixture
from tests.unit.test_pipeline import BASELINE, FAIL_FIRST, GREEN, ScriptedChecks

SECRET = "0a1b2c3d4e5f60718293a4b5c6d7e8f9"  # noqa: S105 - fake


async def deliver(hooks: AsanaWebhooks, events: list[dict[str, Any]]) -> None:
    body = json.dumps({"events": events}).encode()
    signature = hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
    result = await hooks.handle(hook_secret=None, signature=signature, body=body)
    assert result.status == 200, result.outcome


async def test_asana_task_to_draft_pr(rig: Rig) -> None:  # noqa: F811 - pytest fixture
    settings = with_asana(rig.settings)
    asana = FakeAsana()
    store = AsanaStore(rig.store.engine)
    hooks = AsanaWebhooks(store=store)
    sync = AsanaSync(runs=rig.store, store=store, client=make_client(asana), settings=settings)
    runtime = FakeRuntime(first_run_script())
    checks = ScriptedChecks(tests=[BASELINE, FAIL_FIRST, GREEN])
    runner = JobRunner(rig.store, rig.services(runtime, checks))

    async def sync_all() -> None:
        while await sync.process_one() or await sync.send_one():
            pass

    # The webhook is registered (handshake), then "Ready for agent" is set on the task.
    await store.open_handshake(60)
    assert (await hooks.handle(hook_secret=SECRET, signature=None, body=b"")).status == 200
    await deliver(hooks, [task_event()])
    await sync_all()

    (run,) = await rig.store.runs_for_task(TASK_GID)
    assert run.state == RunState.RECEIVED
    assert asana.field_option(TASK_GID, "3001") == "Planning"
    assert asana.field_option(TASK_GID, RUN_ID) == run.id

    # The agents plan; the plan summary is posted and the status says so.
    run = await runner.run_until_idle(run.id)
    assert run.state == RunState.AWAITING_APPROVAL, run.reason
    planner_input = runtime.calls[0].task_input
    assert "<task>" in planner_input
    assert (
        "returns 400" in planner_input.split("<task>", 1)[1].split("</task>", 1)[0]
    )  # Asana text, delimited
    await sync_all()
    assert asana.field_option(TASK_GID, "3001") == "Plan ready"
    plan_comment = asana.comment_texts()[-1]
    assert plan_comment.startswith(f"Plan ready for {run.id} (version 1).")
    assert "/approve" in plan_comment

    # An allowlisted engineer approves in a comment.
    story = asana.add_comment(TASK_GID, "/approve", author=ALICE)
    event = fixture("event.comment_added")
    event["resource"]["gid"] = story
    await deliver(hooks, [event])
    await sync_all()
    assert (await rig.store.get_run(run.id)).state == RunState.APPROVED
    assert asana.field_option(TASK_GID, "3001") == "Testing & coding"

    # Tests, code, review, push, draft PR; the PR link goes back to Asana.
    run = await runner.run_until_idle(run.id)
    assert run.state == RunState.PR_OPEN, run.reason
    await sync_all()
    assert asana.field_option(TASK_GID, "3001") == "PR open"
    assert asana.comment_texts()[-1].startswith("Draft PR ready for review: ")
    assert "/acme/sandbox/pull/42" in asana.comment_texts()[-1]
    (pr,) = rig.github.prs
    assert f"https://app.asana.com/0/0/{TASK_GID}" in pr["body"]  # and the PR links back to the task

    # Merged on GitHub -> Done in Asana.
    await rig.store.close_pr(run.id, merged=True, actor="github:alice")
    await sync_all()
    assert asana.field_option(TASK_GID, "3001") == "Done"
    assert [o["status"] for o in await store.outbox(run.id)] == ["done"] * len(await store.outbox(run.id))
