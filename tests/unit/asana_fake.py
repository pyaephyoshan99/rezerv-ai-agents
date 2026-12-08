"""An in-memory Asana API for tests (``httpx.MockTransport``). No network, no real data.

It answers the calls ``AsanaClient`` makes, keeps tasks/stories/fields in memory, applies ``PUT /tasks``
field changes, records every request (to check headers), and can be told to fail a path a few times.
Presigned attachment downloads are served from ``https://files.asana-fake.test/``.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import httpx

from rezerv_agents.config import AsanaFields, AsanaSettings, Settings
from rezerv_agents.integrations.asana import AsanaClient, Sleep
from tests.conftest import FIXTURES

API = "https://app.asana.com/api/1.0"
FILES = "https://files.asana-fake.test"
TOKEN = "asana-test-token-0000"  # noqa: S105 - fake
BOT = "1000"
ALICE = "2001"
MALLORY = "2002"
PROJECT = "7001"
WORKSPACE = "9001"
TASK_GID = "5001"
STATUS, REPO_FIELD, RISK, RUN_ID, TASK_TYPE = "3001", "3002", "3003", "3004", "3005"
STATUS_OPTIONS = {
    "Ready for agent": "4101",
    "Planning": "4102",
    "Plan ready": "4103",
    "Testing & coding": "4104",
    "In review": "4105",
    "PR open": "4106",
    "Done": "4107",
    "Needs human": "4108",
    "Cancelled": "4109",
}
REPO_OPTIONS = {"Sandbox": "4201", "Website": "4202"}
RISK_OPTIONS = {"Low": "4301", "Medium": "4302", "High": "4303"}
TYPE_OPTIONS = {"Bug": "4401", "Feature": "4402", "Chore": "4403"}
FIELDS = AsanaFields(agent_status=STATUS, repo=REPO_FIELD, risk=RISK, run_id=RUN_ID)
PAYLOADS = FIXTURES / "asana"


def fixture(name: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((PAYLOADS / f"{name}.json").read_text())
    return data


def asana_settings(**overrides: Any) -> AsanaSettings:
    values: dict[str, Any] = {
        "workspace_gid": WORKSPACE,
        "project_gid": PROJECT,
        "fields": FIELDS,
        "allowed_users": (ALICE,),
        "repos": {"Sandbox": "acme/sandbox"},
    }
    values.update(overrides)
    return AsanaSettings(**values)


def with_asana(settings: Settings, **overrides: Any) -> Settings:
    return settings.model_copy(update={"asana": asana_settings(**overrides)})


def make_client(
    fake: FakeAsana, settings: AsanaSettings | None = None, sleep: Sleep | None = None
) -> AsanaClient:
    """A real ``AsanaClient`` talking to ``fake``; downloads use a separate client, as in production."""

    async def no_sleep(seconds: float) -> None:
        return None

    return AsanaClient(
        settings=settings or asana_settings(),
        token=TOKEN,
        client=httpx.AsyncClient(transport=fake.transport()),
        downloads=httpx.AsyncClient(transport=fake.transport()),
        sleep=sleep or no_sleep,
    )


def minimal_pdf(text: str) -> bytes:
    """A one-page PDF whose page shows ``text`` (enough for pypdf's text extraction)."""
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = b"%PDF-1.4\n"
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets)
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return out


def task_event(task: str = TASK_GID, user: str = ALICE, field_gid: str = STATUS) -> dict[str, Any]:
    event = fixture("event.task_custom_field_changed")
    event["resource"]["gid"] = task
    event["user"]["gid"] = user
    event["change"]["new_value"]["gid"] = field_gid
    return event


@dataclass
class Recorded:
    method: str
    url: str
    params: dict[str, str]
    body: Any
    headers: httpx.Headers


@dataclass
class FakeAsana:
    tasks: dict[str, dict[str, Any]] = field(default_factory=dict)
    stories: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    attachments: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    files: dict[str, bytes] = field(default_factory=dict)
    webhooks: list[dict[str, Any]] = field(default_factory=list)
    event_pages: list[tuple[int, dict[str, Any]]] = field(default_factory=list)  # (status, body) per call
    requests: list[Recorded] = field(default_factory=list)
    failures: dict[str, list[tuple[int, dict[str, str]]]] = field(
        default_factory=dict
    )  # path prefix -> fails
    status_options: dict[str, str] = field(default_factory=lambda: dict(STATUS_OPTIONS))
    on_webhook_create: Callable[[dict[str, Any]], Awaitable[None]] | None = None
    project_fields: tuple[str, ...] = (STATUS, REPO_FIELD, RISK, RUN_ID)
    page_size: int | None = None  # force small pages (pagination tests)
    _next_story: int = 6100

    def __post_init__(self) -> None:
        if not self.tasks:
            self.tasks[TASK_GID] = fixture("task")

    # ------------------------------------------------------------------ helpers for tests

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def client_kwargs(self) -> dict[str, Any]:
        return {"transport": self.transport()}

    def add_comment(self, task: str, text: str, author: str = ALICE, gid: str | None = None) -> str:
        self._next_story += 1
        story_gid = gid or str(self._next_story)
        self.stories.setdefault(task, []).append(
            {
                "gid": story_gid,
                "resource_type": "story",
                "resource_subtype": "comment_added",
                "text": text,
                "created_at": "2026-12-08T10:00:00.000Z",
                "created_by": {"gid": author, "name": _name(author)},
                "target": {"gid": task},
            }
        )
        return story_gid

    def comment_texts(self, task: str = TASK_GID, author: str = BOT) -> list[str]:
        return [
            s["text"]
            for s in self.stories.get(task, [])
            if s["resource_subtype"] == "comment_added" and s["created_by"]["gid"] == author
        ]

    def field_option(self, task: str, field_gid: str) -> str | None:
        for item in self.tasks[task]["custom_fields"]:
            if item["gid"] == field_gid:
                if item["resource_subtype"] == "text":
                    return item.get("text_value")
                enum = item.get("enum_value")
                return enum["name"] if enum else None
        return None

    def set_option(self, task: str, field_gid: str, name: str | None) -> None:
        options = {
            STATUS: self.status_options,
            REPO_FIELD: REPO_OPTIONS,
            RISK: RISK_OPTIONS,
            TASK_TYPE: TYPE_OPTIONS,
        }
        for item in self.tasks[task]["custom_fields"]:
            if item["gid"] == field_gid:
                item["enum_value"] = (
                    {"gid": options[field_gid][name], "name": name} if name is not None else None
                )
                return
        raise KeyError(field_gid)

    def fail(
        self, path_prefix: str, status: int, times: int = 1, headers: dict[str, str] | None = None
    ) -> None:
        self.failures.setdefault(path_prefix, []).extend([(status, headers or {})] * times)

    def calls(self, method: str, path_prefix: str) -> list[Recorded]:
        return [
            r
            for r in self.requests
            if r.method == method and urlsplit(r.url).path.startswith("/api/1.0" + path_prefix)
        ]

    # ------------------------------------------------------------------ the API

    async def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        url = urlsplit(str(request.url))
        params = dict(request.url.params)
        self.requests.append(Recorded(request.method, str(request.url), params, body, request.headers))
        if f"{url.scheme}://{url.netloc}" == FILES:
            content = self.files.get(url.path)
            return httpx.Response(200, content=content) if content is not None else httpx.Response(404)
        if request.headers.get("authorization") != f"Bearer {TOKEN}":
            return _error(401, "Not Authorized")
        path = url.path.removeprefix("/api/1.0")
        for prefix, queued in self.failures.items():
            if path.startswith(prefix) and queued:
                status, headers = queued.pop(0)
                return httpx.Response(status, json={"errors": [{"message": "injected"}]}, headers=headers)
        parts = [p for p in path.split("/") if p]
        method = request.method
        if parts == ["users", "me"]:
            return _data({"gid": BOT, "name": "Rezerv Agents (bot)", "email": "bot@example.test"})
        if parts[:1] == ["tasks"] and len(parts) == 2:
            task = self.tasks.get(parts[1])
            if task is None:
                return _error(404, "task not found")
            if method == "PUT":
                for field_gid, value in body["data"]["custom_fields"].items():
                    self._apply_field(task, field_gid, value)
            return _data(copy.deepcopy(task))
        if parts[:1] == ["tasks"] and parts[2:] == ["stories"]:
            if method == "POST":
                gid = self.add_comment(parts[1], body["data"]["text"], author=BOT)
                return _data({"gid": gid}, status=201)
            return self._page(self.stories.get(parts[1], []), params)
        if parts[:1] == ["stories"] and len(parts) == 2:
            for stories in self.stories.values():
                for story in stories:
                    if story["gid"] == parts[1]:
                        return _data(copy.deepcopy(story))
            return _error(404, "story not found")
        if parts[:1] == ["custom_fields"] and len(parts) == 2:
            return self._custom_field(parts[1])
        if parts[:1] == ["projects"] and len(parts) == 2:
            if parts[1] != PROJECT:
                return _error(404, "project not found")
            return _data(
                {
                    "gid": PROJECT,
                    "name": "Agent pilot (sandbox)",
                    "workspace": {"gid": WORKSPACE},
                    "custom_field_settings": [{"custom_field": {"gid": g}} for g in self.project_fields],
                }
            )
        if parts == ["attachments"]:
            return self._page(self.attachments.get(params.get("parent", ""), []), params)
        if parts[:1] == ["attachments"] and len(parts) == 2:
            for items in self.attachments.values():
                for item in items:
                    if item["gid"] == parts[1]:
                        return _data(copy.deepcopy(item))
            return _error(404, "attachment not found")
        if parts == ["webhooks"] and method == "POST":
            hook = {"gid": str(9500 + len(self.webhooks)), **body["data"], "active": True}
            if self.on_webhook_create is not None:
                await self.on_webhook_create(hook)
            self.webhooks.append(hook)
            return _data(
                {"gid": hook["gid"], "resource": {"gid": hook["resource"]}, "target": hook["target"]}, 201
            )
        if parts == ["webhooks"]:
            hooks = [
                {
                    "gid": h["gid"],
                    "resource": {"gid": h["resource"]},
                    "target": h["target"],
                    "active": h["active"],
                }
                for h in self.webhooks
                if params.get("resource") in (None, h["resource"])
            ]
            return self._page(hooks, params)
        if parts[:1] == ["webhooks"] and method == "DELETE":
            self.webhooks = [h for h in self.webhooks if h["gid"] != parts[1]]
            return _data({})
        if parts == ["events"]:
            if not self.event_pages:
                return httpx.Response(
                    200, json={"data": [], "sync": params.get("sync", "s0"), "has_more": False}
                )
            status, page = self.event_pages.pop(0)
            return httpx.Response(status, json=page)
        return _error(404, f"no fake route for {method} {path}")

    def _apply_field(self, task: dict[str, Any], field_gid: str, value: str | None) -> None:
        for item in task["custom_fields"]:
            if item["gid"] != field_gid:
                continue
            if item["resource_subtype"] == "text":
                item["text_value"] = value
                return
            options = {STATUS: self.status_options, RISK: RISK_OPTIONS, REPO_FIELD: REPO_OPTIONS}[field_gid]
            name = next((n for n, g in options.items() if g == value), None)
            if value is not None and name is None:
                raise ValueError(f"unknown option {value} for field {field_gid}")
            item["enum_value"] = {"gid": value, "name": name} if value else None
            return
        raise ValueError(f"field {field_gid} is not on the task")

    def _custom_field(self, gid: str) -> httpx.Response:
        enums = {
            STATUS: self.status_options,
            REPO_FIELD: REPO_OPTIONS,
            RISK: RISK_OPTIONS,
            TASK_TYPE: TYPE_OPTIONS,
        }
        if gid == RUN_ID:
            return _data({"gid": gid, "name": "Run ID", "resource_subtype": "text"})
        if gid not in enums:
            return _error(404, "custom field not found")
        return _data(
            {
                "gid": gid,
                "resource_subtype": "enum",
                "enum_options": [{"gid": g, "name": n, "enabled": True} for n, g in enums[gid].items()],
            }
        )

    def _page(self, items: list[dict[str, Any]], params: dict[str, str]) -> httpx.Response:
        limit = self.page_size or int(params.get("limit", "100"))
        start = int(params.get("offset", "0") or 0)
        page = items[start : start + limit]
        more = start + limit < len(items)
        next_page = {"offset": str(start + limit), "path": "", "uri": ""} if more else None
        return httpx.Response(200, json={"data": copy.deepcopy(page), "next_page": next_page})


def _name(user: str) -> str:
    return {BOT: "Rezerv Agents (bot)", ALICE: "Alice", MALLORY: "Mallory"}.get(user, f"user {user}")


def _data(data: dict[str, Any], status: int = 200) -> httpx.Response:
    return httpx.Response(status, json={"data": data})


def _error(status: int, message: str) -> httpx.Response:
    return httpx.Response(status, json={"errors": [{"message": message}]})
