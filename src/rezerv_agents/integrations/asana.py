"""Asana REST client (BUILD_SPEC.md section 8.1). Only the control service uses it; workers never do.

- Authenticates with a personal access token of a dedicated bot user (``ASANA_ACCESS_TOKEN``), sent only to
  ``api_url``. Attachment downloads use presigned URLs and go through a separate client **without** any
  credentials, so the token can never leak to a download host.
- Lists are paginated (``limit=100`` + ``next_page.offset``). ``429 Too Many Requests`` is retried after
  ``Retry-After`` (capped), a few times.
- Errors carry Asana's message, never the token.
- ``verify_signature`` checks a webhook delivery: ``X-Hook-Signature`` is the hex HMAC-SHA256 of the raw body,
  keyed with the secret Asana sent in the handshake.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

import httpx

from rezerv_agents.config import AsanaSettings
from rezerv_agents.logs import get_logger, redact

TOKEN_ENV = "ASANA_ACCESS_TOKEN"  # noqa: S105 - the variable's name, not a secret
PAGE_LIMIT = 100
MAX_RETRIES = 3
MAX_RETRY_AFTER_SECONDS = 60.0
MAX_PAGES = 50  # 5,000 items: far more than a task's comments or attachments
TASK_FIELDS = ",".join(
    [
        "name",
        "notes",
        "permalink_url",
        "completed",
        "memberships.project.gid",
        "tags.name",
        "custom_fields.gid",
        "custom_fields.text_value",
        "custom_fields.display_value",
        "custom_fields.enum_value.gid",
        "custom_fields.enum_value.name",
    ]
)

_log = get_logger(__name__)

Sleep = Callable[[float], Awaitable[None]]


class AsanaError(Exception):
    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class AsanaNotConfiguredError(AsanaError):
    pass


def load_token(settings: AsanaSettings, env: Mapping[str, str]) -> str:
    if not settings.enabled:
        raise AsanaNotConfiguredError("Asana is not configured: set asana.project_gid and asana.fields")
    token = env.get(TOKEN_ENV, "")
    if not token:
        raise AsanaNotConfiguredError(f"{TOKEN_ENV} is not set (the Asana bot user's personal access token)")
    return token


def verify_signature(secret: str | None, body: bytes, header: str | None) -> bool:
    if not secret or not header:
        return False
    expected = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header.strip())


@dataclass(frozen=True)
class FieldValue:
    option_gid: str | None = None
    option_name: str | None = None
    text: str | None = None


@dataclass(frozen=True)
class AsanaTask:
    gid: str
    name: str
    notes: str
    url: str
    completed: bool
    projects: tuple[str, ...]
    tags: tuple[str, ...]
    fields: dict[str, FieldValue] = field(default_factory=dict)

    def option(self, field_gid: str | None) -> str | None:
        """The selected option's name of an enum field, or None."""
        if field_gid is None:
            return None
        value = self.fields.get(field_gid)
        return value.option_name if value is not None else None


@dataclass(frozen=True)
class Comment:
    gid: str
    text: str
    author_gid: str | None
    author_name: str
    created_at: str


@dataclass(frozen=True)
class Story:
    gid: str
    subtype: str
    text: str
    author_gid: str | None
    author_name: str
    task_gid: str | None


@dataclass(frozen=True)
class Attachment:
    gid: str
    name: str
    host: str  # resource_subtype: asana (hosted by Asana), gdrive, dropbox, external, ...


@dataclass(frozen=True)
class Download:
    content: bytes
    truncated: bool


@dataclass(frozen=True)
class EventPage:
    events: list[dict[str, Any]]
    sync: str
    has_more: bool
    reset: bool  # the sync token was missing or expired: events before this point are not available


class AsanaClient:
    def __init__(
        self,
        *,
        settings: AsanaSettings,
        token: str,
        client: httpx.AsyncClient,
        downloads: httpx.AsyncClient | None = None,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self.settings = settings
        self._token = token
        self._client = client
        # No auth on this one: presigned download URLs must never receive the token.
        self._downloads = downloads or client
        self._sleep = sleep
        self._me: dict[str, str] | None = None
        self._options: dict[str, dict[str, str]] = {}

    # ------------------------------------------------------------------ users, tasks, fields

    async def me(self) -> dict[str, str]:
        if self._me is None:
            data = await self._data("GET", "/users/me", params={"opt_fields": "name,email"})
            self._me = {"gid": str(data["gid"]), "name": str(data.get("name", ""))}
        return self._me

    async def get_task(self, task_gid: str) -> AsanaTask:
        data = await self._data("GET", f"/tasks/{_gid(task_gid)}", params={"opt_fields": TASK_FIELDS})
        fields: dict[str, FieldValue] = {}
        for item in data.get("custom_fields") or []:
            enum = item.get("enum_value") or {}
            fields[str(item.get("gid"))] = FieldValue(
                option_gid=enum.get("gid"), option_name=enum.get("name"), text=item.get("text_value")
            )
        return AsanaTask(
            gid=str(data["gid"]),
            name=str(data.get("name") or ""),
            notes=str(data.get("notes") or ""),
            url=str(data.get("permalink_url") or ""),
            completed=bool(data.get("completed")),
            projects=tuple(
                str(m["project"]["gid"])
                for m in data.get("memberships") or []
                if (m.get("project") or {}).get("gid")
            ),
            tags=tuple(str(t.get("name") or "") for t in data.get("tags") or []),
            fields=fields,
        )

    async def enum_options(self, field_gid: str) -> dict[str, str]:
        """Option name -> option GID for an enum custom field (cached)."""
        if field_gid not in self._options:
            data = await self._data(
                "GET",
                f"/custom_fields/{_gid(field_gid)}",
                params={"opt_fields": "name,resource_subtype,enum_options.name,enum_options.enabled"},
            )
            self._options[field_gid] = {
                str(o["name"]): str(o["gid"])
                for o in data.get("enum_options") or []
                if o.get("enabled", True)
            }
        return self._options[field_gid]

    async def custom_field(self, field_gid: str) -> dict[str, Any]:
        return await self._data(
            "GET",
            f"/custom_fields/{_gid(field_gid)}",
            params={"opt_fields": "name,resource_subtype,enum_options.name,enum_options.enabled"},
        )

    async def set_fields(self, task_gid: str, values: Mapping[str, str | None]) -> None:
        """Set custom fields: enum fields take an option GID, text fields a string."""
        await self._data("PUT", f"/tasks/{_gid(task_gid)}", json={"data": {"custom_fields": dict(values)}})

    async def get_project(self, project_gid: str) -> dict[str, Any]:
        return await self._data(
            "GET",
            f"/projects/{_gid(project_gid)}",
            params={"opt_fields": "name,workspace.gid,custom_field_settings.custom_field.gid"},
        )

    # ------------------------------------------------------------------ comments

    async def comments(self, task_gid: str) -> list[Comment]:
        stories = await self._paged(
            f"/tasks/{_gid(task_gid)}/stories",
            {"opt_fields": "resource_subtype,text,created_by.gid,created_by.name,created_at"},
        )
        return [
            Comment(
                gid=str(s["gid"]),
                text=str(s.get("text") or ""),
                author_gid=(s.get("created_by") or {}).get("gid"),
                author_name=str((s.get("created_by") or {}).get("name") or ""),
                created_at=str(s.get("created_at") or ""),
            )
            for s in stories
            if s.get("resource_subtype") == "comment_added"
        ]

    async def get_story(self, story_gid: str) -> Story:
        data = await self._data(
            "GET",
            f"/stories/{_gid(story_gid)}",
            params={"opt_fields": "resource_subtype,text,created_by.gid,created_by.name,target.gid"},
        )
        author = data.get("created_by") or {}
        return Story(
            gid=str(data["gid"]),
            subtype=str(data.get("resource_subtype") or ""),
            text=str(data.get("text") or ""),
            author_gid=author.get("gid"),
            author_name=str(author.get("name") or ""),
            task_gid=(data.get("target") or {}).get("gid"),
        )

    async def add_comment(self, task_gid: str, text: str) -> None:
        await self._data("POST", f"/tasks/{_gid(task_gid)}/stories", json={"data": {"text": text[:60_000]}})

    # ------------------------------------------------------------------ attachments

    async def attachments(self, task_gid: str) -> list[Attachment]:
        items = await self._paged(
            "/attachments", {"parent": _gid(task_gid), "opt_fields": "name,resource_subtype"}
        )
        return [
            Attachment(
                gid=str(a["gid"]), name=str(a.get("name") or ""), host=str(a.get("resource_subtype") or "")
            )
            for a in items
        ]

    async def download(self, attachment_gid: str, *, max_bytes: int) -> Download | None:
        """An Asana-hosted attachment's bytes (at most ``max_bytes``), or None if it can't be downloaded."""
        data = await self._data(
            "GET",
            f"/attachments/{_gid(attachment_gid)}",
            params={"opt_fields": "name,download_url,resource_subtype,size"},
        )
        url = data.get("download_url")
        if (
            data.get("resource_subtype") != "asana"
            or not isinstance(url, str)
            or not url.startswith("https://")
        ):
            return None
        chunks: list[bytes] = []
        size = 0
        truncated = False
        try:
            async with self._downloads.stream("GET", url, follow_redirects=True) as response:
                if response.status_code >= 400:
                    return None
                async for chunk in response.aiter_bytes():
                    chunks.append(chunk)
                    size += len(chunk)
                    if size >= max_bytes:
                        truncated = True
                        break
        except httpx.HTTPError as exc:
            _log.warning(
                "attachment download failed",
                extra={"attachment": attachment_gid, "error": type(exc).__name__},
            )
            return None
        return Download(content=b"".join(chunks)[:max_bytes], truncated=truncated)

    # ------------------------------------------------------------------ webhooks and events

    async def create_webhook(
        self, *, resource: str, target: str, filters: list[dict[str, Any]]
    ) -> dict[str, Any]:
        return await self._data(
            "POST", "/webhooks", json={"data": {"resource": resource, "target": target, "filters": filters}}
        )

    async def list_webhooks(self, *, workspace: str, resource: str | None = None) -> list[dict[str, Any]]:
        params = {"workspace": workspace, "opt_fields": "resource.gid,target,active,last_failure_content"}
        if resource:
            params["resource"] = resource
        return await self._paged("/webhooks", params)

    async def delete_webhook(self, webhook_gid: str) -> None:
        await self._data("DELETE", f"/webhooks/{_gid(webhook_gid)}")

    async def events(self, resource: str, sync: str | None) -> EventPage:
        """One page of the Events API for ``resource``. A missing/expired sync token gives a fresh one."""
        params = {"resource": _gid(resource)}
        if sync:
            params["sync"] = sync
        response = await self._request("GET", "/events", params=params, allow={412})
        body = response.json()
        if response.status_code == 412:
            return EventPage(events=[], sync=str(body.get("sync") or ""), has_more=False, reset=True)
        return EventPage(
            events=[e for e in body.get("data") or [] if isinstance(e, dict)],
            sync=str(body.get("sync") or ""),
            has_more=bool(body.get("has_more")),
            reset=False,
        )

    # ------------------------------------------------------------------ plumbing

    async def _paged(self, path: str, params: dict[str, str]) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        offset: str | None = None
        for _ in range(MAX_PAGES):
            query = dict(params, limit=str(PAGE_LIMIT))
            if offset:
                query["offset"] = offset
            body = (await self._request("GET", path, params=query)).json()
            items += [item for item in body.get("data") or [] if isinstance(item, dict)]
            offset = (body.get("next_page") or {}).get("offset")
            if not offset:
                break
        return items

    async def _data(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        json: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        response = await self._request(method, path, params=params, json=json)
        if not response.content:
            return {}
        data = response.json().get("data")
        return data if isinstance(data, dict) else {}

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        json: dict[str, Any] | None = None,
        allow: frozenset[int] | set[int] = frozenset(),
    ) -> httpx.Response:
        url = self.settings.api_url.rstrip("/") + path
        headers = {"Authorization": f"Bearer {self._token}", "Accept": "application/json"}
        for attempt in range(MAX_RETRIES + 1):
            try:
                response = await self._client.request(method, url, params=params, json=json, headers=headers)
            except httpx.HTTPError as exc:
                raise AsanaError(f"Asana {method} {path} failed: {type(exc).__name__}") from exc
            if response.status_code == 429 and attempt < MAX_RETRIES:
                wait = _retry_after(response)
                _log.warning("asana rate limit", extra={"path": path, "retry_after": wait})
                await self._sleep(wait)
                continue
            if response.status_code >= 400 and response.status_code not in allow:
                raise AsanaError(
                    f"Asana {method} {path} returned {response.status_code}: {_message(response)}",
                    status=response.status_code,
                )
            return response
        raise AsanaError(f"Asana {method} {path}: still rate limited after {MAX_RETRIES} retries", status=429)


def _gid(value: str) -> str:
    """GIDs are numeric strings; refuse anything else so no path or query can be injected."""
    if not (value.isascii() and value.isdigit()):
        raise AsanaError(f"invalid Asana gid: {value[:40]!r}")
    return value


def _retry_after(response: httpx.Response) -> float:
    try:
        wait = float(response.headers.get("retry-after", "1"))
    except ValueError:
        wait = 1.0
    return min(max(wait, 0.0), MAX_RETRY_AFTER_SECONDS)


def _message(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return redact(response.text[:200])
    errors = body.get("errors") if isinstance(body, dict) else None
    if isinstance(errors, list) and errors:
        return redact("; ".join(str(e.get("message", "")) for e in errors if isinstance(e, dict))[:500])
    return redact(str(body)[:200])
