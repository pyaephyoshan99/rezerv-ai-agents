"""Agent Console API (M7): runs, run detail, approvals, decisions, "save as rule", the kill switch, and the
localhost-only guards (Host check, JSON + custom header on every change, security headers).

"Done when" (BUILD_SPEC.md M7):
- approving in the Console and in Asana have the same effect and audit trail (``test_parity_with_asana``);
- the kill switch stops an active run (``test_kill_switch_stops_an_active_run``).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from rezerv_agents.api.console import CONSOLE_HEADER, create_console_app
from rezerv_agents.config import GitHubSettings, RulesSettings, Settings
from rezerv_agents.db.asana_store import AsanaStore
from rezerv_agents.db.engine import make_sessionmaker
from rezerv_agents.db.models import LlmCallRow
from rezerv_agents.db.rule_store import RuleStore
from rezerv_agents.db.store import Change, NewStageResult, RunStore
from rezerv_agents.domain.plan import Plan
from rezerv_agents.domain.rule_proposal import RuleDraft
from rezerv_agents.domain.run import Run
from rezerv_agents.gateway.store import GatewayStore
from rezerv_agents.integrations.asana_events import AsanaEvents
from rezerv_agents.jobs import JobRunner
from rezerv_agents.pipeline import Services
from rezerv_agents.runtime.fake import FakeRuntime
from rezerv_agents.statemachine import RunState
from tests.conftest import make_plan_dict
from tests.unit.asana_fake import ALICE, FakeAsana, fixture, make_client, with_asana
from tests.unit.rules_fake import draft_dict
from tests.unit.test_pipeline import TASK

REPO = "acme/sandbox"
ACTOR = "console:alice"
HEADERS = {CONSOLE_HEADER: "1"}
TO_AWAITING = [RunState.INTAKE, RunState.CONTEXT, RunState.PLANNING, RunState.AWAITING_APPROVAL]


class Rig:
    def __init__(self, db: AsyncEngine, tmp_path: Path, static_dir: Path | None = None) -> None:
        self.engine = db
        self.store = RunStore(db)
        self.settings = with_asana(
            Settings(
                workspaces_dir=tmp_path / "w",
                github=GitHubSettings(app_id="1", repos=(REPO,), allowed_users=("alice",)),
            )
        )
        app = create_console_app(
            store=self.store,
            gateway=GatewayStore(db),
            settings=self.settings,
            actor=ACTOR,
            static_dir=static_dir,
        )
        self.http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8790"
        )

    async def get(self, path: str) -> Any:
        response = await self.http.get("/api/console" + path)
        assert response.status_code == 200, response.text
        return response.json()

    async def post(self, path: str, body: dict[str, Any] | None = None) -> httpx.Response:
        return await self.http.post("/api/console" + path, json=body or {}, headers=HEADERS)

    async def waiting_run(self, *, asana_task: str | None = None) -> Run:
        run = await self.store.create_run(task=TASK, repo=REPO, created_by="t", asana_task_gid=asana_task)
        job = await self.store.claim_job("t", run_id=run.id)
        assert job is not None
        return await self.store.apply(
            run.id,
            Change(
                plan=Plan.model_validate(make_plan_dict()),
                run_fields={"risk": "low"},
                results=[
                    NewStageResult(
                        stage="planning",
                        status="ok",
                        summary="planned",
                        started_at=run.created_at,
                        cost_usd=0.25,
                        output={"summary": "plan"},
                    )
                ],
                transitions=[(s, "test") for s in TO_AWAITING],
                finish_job=job.id,
            ),
        )


@pytest.fixture
def rig(db: AsyncEngine, tmp_path: Path) -> Rig:
    return Rig(db, tmp_path)


# ---------------------------------------------------------------- reading


async def test_runs_list_with_cost_and_filter(rig: Rig) -> None:
    waiting = await rig.waiting_run()
    other = await rig.store.create_run(task=TASK, repo=REPO, created_by="bob")
    runs = (await rig.get("/runs"))["runs"]
    assert [r["id"] for r in runs] == [other.id, waiting.id]  # newest first
    first = runs[1]
    assert first["state"] == "AWAITING_APPROVAL"
    assert first["status"] == "Plan ready"
    assert first["owner"] == "t"
    assert first["cost_usd"] == 0.25
    assert runs[0]["cost_usd"] == 0
    only = (await rig.get("/runs?state=AWAITING_APPROVAL"))["runs"]
    assert [r["id"] for r in only] == [waiting.id]
    bad = await rig.http.get("/api/console/runs?state=NOPE")
    assert bad.status_code == 422


async def test_run_detail(rig: Rig) -> None:
    run = await rig.waiting_run(asana_task="5001")
    async with make_sessionmaker(rig.engine)() as session, session.begin():
        session.add(
            LlmCallRow(
                run_id=run.id,
                token_hash="h" * 64,
                stage="planning",
                model="claude-opus-5-5",
                status_code=200,
                input_tokens=1200,
                output_tokens=300,
                cost_usd=0.25,
            )
        )
    detail = await rig.get(f"/runs/{run.id}")
    assert detail["run"]["asana_url"] == "https://app.asana.com/0/0/5001"
    assert detail["run"]["risk"] == "low"
    assert detail["task"]["title"] == TASK.title
    assert [e["to_state"] for e in detail["events"]] == ["RECEIVED", *[s.value for s in TO_AWAITING]]
    assert detail["stages"][0]["stage"] == "planning"
    assert detail["stages"][0]["output"] == {"summary": "plan"}
    assert detail["plans"][0]["version"] == 1
    assert detail["cost_by_stage"] == {"planning": 0.25}
    assert detail["calls"][0]["model"] == "claude-opus-5-5"
    assert "token_hash" not in detail["calls"][0]  # gateway token hashes are not exposed


async def test_pr_link_only_for_github_runs(rig: Rig) -> None:
    run = await rig.waiting_run()
    await rig.store.update_run(run.id, pr_number=42)
    detail = await rig.get(f"/runs/{run.id}")
    assert detail["run"]["pr_url"] == "https://github.com/acme/sandbox/pull/42"


async def test_unknown_run(rig: Rig) -> None:
    assert (await rig.http.get("/api/console/runs/R-9999")).status_code == 404
    assert (await rig.post("/runs/R-9999/approve", {"plan_version": 1})).status_code == 404
    assert (await rig.http.get("/api/console/nope")).status_code == 404


async def test_approvals_lists_waiting_runs_with_their_plan(rig: Rig) -> None:
    waiting = await rig.waiting_run()
    await rig.store.create_run(task=TASK, repo=REPO, created_by="t")
    approvals = (await rig.get("/approvals"))["approvals"]
    assert [a["run"]["id"] for a in approvals] == [waiting.id]
    assert approvals[0]["plan"]["plan"]["acceptance_criteria"][0]["id"] == "AC1"


async def test_approvals_show_the_changes_that_produced_a_revised_plan(rig: Rig) -> None:
    run = await rig.waiting_run()
    (first,) = (await rig.get("/approvals"))["approvals"]
    assert first["requested_changes"] is None  # v1 was not asked for
    await _revised_to_v2(rig, run)
    (item,) = (await rig.get("/approvals"))["approvals"]
    assert item["plan"]["version"] == 2
    assert item["requested_changes"] == "more"  # saved on v1, shown with v2


async def test_me(rig: Rig) -> None:
    assert (await rig.get("/me"))["actor"] == ACTOR


# ---------------------------------------------------------------- decisions


async def test_approve(rig: Rig) -> None:
    run = await rig.waiting_run()
    response = await rig.post(f"/runs/{run.id}/approve", {"plan_version": 1})
    assert response.status_code == 200, response.text
    assert response.json()["run"]["state"] == "APPROVED"
    events = await rig.store.events(run.id)
    assert (events[-1].actor, events[-1].reason) == (ACTOR, "plan v1 approved")
    assert (await rig.store.plans(run.id))[-1].approved_by == ACTOR
    again = await rig.post(f"/runs/{run.id}/approve", {"plan_version": 1})
    assert again.status_code == 409
    assert "not waiting for plan approval" in again.json()["detail"]


async def _revised_to_v2(rig: Rig, run: Run) -> None:
    await rig.store.decide(run.id, "revise", actor="other", plan_version=1, feedback="more")
    job = await rig.store.claim_job("t", run_id=run.id)
    assert job is not None
    await rig.store.apply(
        run.id,
        Change(
            plan=Plan.model_validate(make_plan_dict()),
            transitions=[(RunState.AWAITING_APPROVAL, "v2")],
            finish_job=job.id,
        ),
    )


async def test_approving_an_older_plan_is_refused(rig: Rig) -> None:
    run = await rig.waiting_run()
    await _revised_to_v2(rig, run)  # the page still shows v1
    response = await rig.post(f"/runs/{run.id}/approve", {"plan_version": 1})
    assert response.status_code == 409
    assert response.json()["detail"] == f"{run.id} now has plan v2, not v1: review v2 and decide again"
    assert (await rig.store.get_run(run.id)).state == RunState.AWAITING_APPROVAL
    assert all(p.approved_by is None for p in await rig.store.plans(run.id))
    assert (await rig.post(f"/runs/{run.id}/approve", {"plan_version": 2})).status_code == 200


async def test_approve_needs_the_plan_version(rig: Rig) -> None:
    run = await rig.waiting_run()
    assert (await rig.post(f"/runs/{run.id}/approve")).status_code == 422
    assert (await rig.store.get_run(run.id)).state == RunState.AWAITING_APPROVAL


async def test_revising_an_older_plan_saves_no_rule(rig: Rig) -> None:
    run = await rig.waiting_run()
    await _revised_to_v2(rig, run)
    response = await rig.post(
        f"/runs/{run.id}/revise", {"plan_version": 1, "feedback": "x", "rule": "a rule"}
    )
    assert response.status_code == 409
    assert await rig.store.rule_proposals() == []
    assert (await rig.store.get_run(run.id)).state == RunState.AWAITING_APPROVAL


async def test_revise_and_save_as_rule(rig: Rig) -> None:
    run = await rig.waiting_run()
    response = await rig.post(
        f"/runs/{run.id}/revise",
        {"plan_version": 1, "feedback": "Use DateTimeOffset.", "rule": "Bookings use DateTimeOffset."},
    )
    assert response.status_code == 200, response.text
    assert response.json()["run"]["state"] == "PLANNING"
    assert response.json()["rule_proposal_id"] == 1
    assert (await rig.store.plans(run.id))[-1].feedback == "Use DateTimeOffset."
    (proposal,) = await rig.store.rule_proposals(REPO)
    assert proposal["text"] == "Bookings use DateTimeOffset."
    assert proposal["status"] == "proposed"
    assert proposal["proposed_by"] == ACTOR
    assert proposal["source_run_id"] == run.id


async def test_revise_without_rule(rig: Rig) -> None:
    run = await rig.waiting_run()
    response = await rig.post(
        f"/runs/{run.id}/revise", {"plan_version": 1, "feedback": "more tests", "rule": "   "}
    )
    assert response.json()["rule_proposal_id"] is None
    assert await rig.store.rule_proposals() == []


@pytest.mark.parametrize(
    "body",
    [
        {"plan_version": 1},
        {"plan_version": 1, "feedback": ""},
        {"plan_version": 1, "feedback": "x" * 4_001},
        {"plan_version": 1, "feedback": "x", "rule": "y" * 4_001},
        {"plan_version": 1, "feedback": "x", "z": 1},
        {"feedback": "x"},
        {"plan_version": 0, "feedback": "x"},
    ],
)
async def test_revise_input_is_validated(rig: Rig, body: dict[str, Any]) -> None:
    run = await rig.waiting_run()
    assert (await rig.post(f"/runs/{run.id}/revise", body)).status_code == 422
    assert (await rig.store.get_run(run.id)).state == RunState.AWAITING_APPROVAL


async def test_stop(rig: Rig) -> None:
    run = await rig.waiting_run()
    response = await rig.post(f"/runs/{run.id}/stop")
    assert response.json()["run"]["state"] == "CANCELLED"
    assert (await rig.store.events(run.id))[-1].actor == ACTOR


async def test_failed_revise_saves_no_rule(rig: Rig) -> None:
    run = await rig.store.create_run(task=TASK, repo=REPO, created_by="t")
    response = await rig.post(
        f"/runs/{run.id}/revise", {"plan_version": 1, "feedback": "x", "rule": "a rule"}
    )
    assert response.status_code == 409
    assert await rig.store.rule_proposals() == []


# ---------------------------------------------------------------- done when: parity with Asana


def _trail(events: list[Any]) -> list[tuple[Any, ...]]:
    return [(e.from_state, e.to_state, e.reason) for e in events]


async def test_parity_with_asana(rig: Rig) -> None:
    fake = FakeAsana()
    fake.tasks["5002"] = {**fake.tasks["5001"], "gid": "5002"}
    asana = AsanaEvents(runs=rig.store, client=make_client(fake), settings=rig.settings)
    asana_store = AsanaStore(rig.engine)

    via_asana = await rig.waiting_run(asana_task="5001")
    story = fake.add_comment("5001", "/approve", author=ALICE)
    event = fixture("event.comment_added")
    event["resource"]["gid"] = story
    assert await asana.process(event) == f"{via_asana.id}: approve"

    via_console = await rig.waiting_run(asana_task="5002")
    assert (await rig.post(f"/runs/{via_console.id}/approve", {"plan_version": 1})).status_code == 200

    a, c = await rig.store.get_run(via_asana.id), await rig.store.get_run(via_console.id)
    assert a.state == c.state == RunState.APPROVED
    job_a, job_c = await rig.store.active_job(a.id), await rig.store.active_job(c.id)
    assert job_a is not None
    assert job_c is not None
    assert job_a.kind == job_c.kind == "test"  # the Tester is queued either way
    events_a, events_c = await rig.store.events(a.id), await rig.store.events(c.id)
    assert _trail(events_a) == _trail(events_c)  # same audit trail...
    assert (events_a[-1].actor, events_c[-1].actor) == (f"asana:{ALICE}", ACTOR)  # ...only the actor differs
    plans_a, plans_c = await rig.store.plans(a.id), await rig.store.plans(c.id)
    assert (plans_a[-1].approved_by, plans_c[-1].approved_by) == (f"asana:{ALICE}", ACTOR)
    outbox_a = [r["to_state"] for r in await asana_store.outbox(a.id)]
    outbox_c = [r["to_state"] for r in await asana_store.outbox(c.id)]
    assert outbox_a == outbox_c  # Asana hears about both approvals the same way
    assert outbox_c[-1] == "APPROVED"


# ---------------------------------------------------------------- kill switch


async def test_kill_switch(rig: Rig) -> None:
    assert (await rig.get("/kill-switch"))["on"] is False
    response = await rig.post("/kill-switch", {"on": True})
    assert response.json()["on"] is True
    assert response.json()["changed_by"] == ACTOR
    assert (await rig.store.kill_switch()).on
    assert (await rig.post("/kill-switch", {"on": "yes please"})).status_code == 422
    assert (await rig.post("/kill-switch", {"on": False})).json()["on"] is False


async def test_kill_switch_stops_an_active_run(rig: Rig) -> None:
    run = await rig.waiting_run()
    assert (
        await rig.post(f"/runs/{run.id}/approve", {"plan_version": 1})
    ).status_code == 200  # the Tester job is queued
    assert (await rig.post("/kill-switch", {"on": True})).status_code == 200
    services = Services(settings=rig.settings, runtime=FakeRuntime([]), checks_factory=lambda w, c, s: None)  # type: ignore[arg-type,return-value]
    stopped = await JobRunner(rig.store, services).run_until_idle(run.id)
    assert stopped.state == RunState.NEEDS_HUMAN
    assert stopped.reason == "kill switch is on: the stage was not started"
    assert (await rig.get(f"/runs/{run.id}"))["run"]["status"] == "Needs human"


# ---------------------------------------------------------------- localhost guards


@pytest.mark.parametrize(
    "host",
    [
        "127.0.0.1:8790",
        "localhost:8790",
        "LOCALHOST",
        "[::1]:8790",
        "[::1]",
        "127.0.0.1",
        "127.0.0.2:8790",  # review P3: the CLI allowed this host, then the Console refused its own requests
    ],
)
async def test_loopback_hosts_are_served(rig: Rig, host: str) -> None:
    response = await rig.http.get("/api/console/me", headers={"Host": host})
    assert response.status_code == 200


@pytest.mark.parametrize(
    "host",
    [
        "evil.example",
        "127.0.0.1.evil.example",
        "localhost.evil.example:8790",
        "10.0.0.5:8790",
        "",
        "127.0.0.1:port",
        "[::1",
        "[::1]x",
        "localhost:8790:1",
    ],
)
async def test_other_hosts_are_refused(rig: Rig, host: str) -> None:
    """A DNS-rebinding page reaches 127.0.0.1 with its own host name: refused, reads and writes."""
    get = await rig.http.get("/api/console/runs", headers={"Host": host})
    post = await rig.http.post(
        "/api/console/kill-switch", json={"on": True}, headers={**HEADERS, "Host": host}
    )
    assert (get.status_code, post.status_code) == (421, 421)
    assert not (await rig.store.kill_switch()).on


async def test_changes_need_the_console_header(rig: Rig) -> None:
    run = await rig.waiting_run()
    response = await rig.http.post(f"/api/console/runs/{run.id}/approve", json={})
    assert response.status_code == 403
    assert (await rig.store.get_run(run.id)).state == RunState.AWAITING_APPROVAL


@pytest.mark.parametrize(
    "content_type", ["text/plain", "application/x-www-form-urlencoded", "multipart/form-data", ""]
)
async def test_changes_must_be_json(rig: Rig, content_type: str) -> None:
    """Simple cross-site forms can't send JSON: anything else is refused before it is read."""
    response = await rig.http.post(
        "/api/console/kill-switch", content=b'{"on": true}', headers={**HEADERS, "Content-Type": content_type}
    )
    assert response.status_code == 415
    assert not (await rig.store.kill_switch()).on


async def test_no_cors_preflight(rig: Rig) -> None:
    response = await rig.http.options(
        "/api/console/kill-switch",
        headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "POST"},
    )
    assert response.status_code == 403
    assert "access-control-allow-origin" not in response.headers


async def test_security_headers(rig: Rig) -> None:
    for response in (await rig.http.get("/api/console/me"), await rig.http.get("/")):
        assert response.headers["x-frame-options"] == "DENY"
        assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
        assert "script-src 'self'" in response.headers["content-security-policy"]
        assert response.headers["x-content-type-options"] == "nosniff"
    refused = await rig.http.get("/api/console/me", headers={"Host": "evil.example"})
    assert refused.headers["x-frame-options"] == "DENY"


# ---------------------------------------------------------------- the UI files


async def test_serves_the_built_ui(db: AsyncEngine, tmp_path: Path) -> None:
    static = tmp_path / "dist"
    (static / "assets").mkdir(parents=True)
    (static / "index.html").write_text("<!doctype html><title>Console</title>")
    (static / "assets" / "app.js").write_text("console.log(1)")
    rig = Rig(db, tmp_path, static_dir=static)
    index = await rig.http.get("/")
    assert index.status_code == 200
    assert "<title>Console</title>" in index.text
    assert (await rig.http.get("/assets/app.js")).status_code == 200
    assert (await rig.http.get("/api/console/me")).status_code == 200  # the API still wins over the files


async def test_without_a_built_ui(rig: Rig) -> None:
    response = await rig.http.get("/")
    assert response.status_code == 200
    assert "npm run build" in response.text


@pytest.mark.parametrize("host", ["0.0.0.0", "10.0.0.5", "console.example"])  # noqa: S104 - values under test
def test_console_command_refuses_non_loopback(tmp_path: Path, host: str) -> None:
    from typer.testing import CliRunner

    from rezerv_agents.cli import AppContext, app
    from rezerv_agents.config import ConsoleSettings

    settings = Settings(workspaces_dir=tmp_path / "w", console=ConsoleSettings(host=host))
    result = CliRunner().invoke(app, ["console"], obj=AppContext(settings=settings))
    assert result.exit_code == 1
    assert "only listens on 127.0.0.1 / localhost" in result.output


# ---------------------------------------------------------------- rule proposals (M8a)


async def drafted_rule(rig: Rig, *, by: str = "github:bob") -> int:
    run = await rig.store.create_run(task=TASK, repo=REPO, created_by="t")
    pid = await rig.store.add_rule_proposal(
        repo=REPO, text="Use DateTimeOffset", proposed_by=by, source_run_id=run.id
    )
    rules = RuleStore(rig.engine)
    await rules.claim_for_drafting(lease_seconds=60)
    await rules.save_draft(
        pid,
        draft=RuleDraft.model_validate(draft_dict()),
        status="drafted",
        rule_markdown="## Store reservation times as DateTimeOffset\n- x\n- Status: active",
    )
    return pid


async def test_rules_list_and_detail(rig: Rig) -> None:
    pid = await drafted_rule(rig)
    (rule,) = (await rig.get("/rules"))["rules"]
    assert rule["id"] == pid
    assert (rule["status"], rule["source"], rule["proposed_by"]) == ("drafted", "remember", "github:bob")
    assert rule["draft"]["title"] == "Store reservation times as DateTimeOffset"
    assert rule["rule_markdown"].endswith("- Status: active")
    assert (rule["can_approve"], rule["approve_blocked"]) == (True, None)
    assert (await rig.get(f"/rules/{pid}"))["id"] == pid
    assert (await rig.get("/rules?status=proposed"))["rules"] == []
    assert (await rig.http.get("/api/console/rules?status=nonsense")).status_code == 422
    assert (await rig.http.get("/api/console/rules/999")).status_code == 404


async def test_approve_and_reject_rules(rig: Rig) -> None:
    first, second = await drafted_rule(rig), await drafted_rule(rig)
    approved = await rig.post(f"/rules/{first}/approve")
    assert approved.status_code == 200, approved.text
    assert (approved.json()["status"], approved.json()["decided_by"]) == ("approved", ACTOR)
    assert approved.json()["can_approve"] is False
    assert (await rig.post(f"/rules/{first}/approve")).status_code == 409  # only once
    rejected = await rig.post(f"/rules/{second}/reject", {"note": "too vague"})
    assert (rejected.json()["status"], rejected.json()["decision_note"]) == ("rejected", "too vague")
    assert (await rig.post(f"/rules/{second}/approve")).status_code == 409
    assert (await rig.post("/rules/999/reject")).status_code == 404


async def test_the_proposer_cannot_approve_their_own_rule(rig: Rig) -> None:
    pid = await drafted_rule(rig, by=ACTOR)  # saved as a rule from this Console
    rule = await rig.get(f"/rules/{pid}")
    assert rule["can_approve"] is False
    assert "another pilot member must approve" in rule["approve_blocked"]
    refused = await rig.post(f"/rules/{pid}/approve")
    assert refused.status_code == 403
    assert (await rig.get(f"/rules/{pid}"))["status"] == "drafted"
    assert (await rig.post(f"/rules/{pid}/reject")).status_code == 200  # rejecting your own is fine


async def test_single_member_pilot_may_approve_their_own_rule(db: AsyncEngine, tmp_path: Path) -> None:
    rig = Rig(db, tmp_path)
    rig.settings = rig.settings.model_copy(update={"rules": RulesSettings(single_member_pilot=True)})
    app = create_console_app(store=rig.store, gateway=GatewayStore(db), settings=rig.settings, actor=ACTOR)
    rig.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8790")
    pid = await drafted_rule(rig, by=ACTOR)
    assert (await rig.get(f"/rules/{pid}"))["can_approve"] is True
    assert (await rig.post(f"/rules/{pid}/approve")).json()["status"] == "approved"


async def test_rule_decisions_need_the_console_header_and_json(rig: Rig) -> None:
    pid = await drafted_rule(rig)
    no_header = await rig.http.post(f"/api/console/rules/{pid}/approve", json={})
    assert no_header.status_code == 403
    form = await rig.http.post(
        f"/api/console/rules/{pid}/approve", content="x", headers={**HEADERS, "Content-Type": "text/plain"}
    )
    assert form.status_code == 415
    assert (await rig.get(f"/rules/{pid}"))["status"] == "drafted"


async def test_save_as_rule_is_recorded_as_a_console_proposal(rig: Rig) -> None:
    run = await rig.waiting_run()
    response = await rig.post(
        f"/runs/{run.id}/revise", {"plan_version": 1, "feedback": "use UTC", "rule": "Always use UTC"}
    )
    pid = response.json()["rule_proposal_id"]
    rule = await rig.get(f"/rules/{pid}")
    assert (rule["source"], rule["status"], rule["proposed_by"]) == ("console", "proposed", ACTOR)
