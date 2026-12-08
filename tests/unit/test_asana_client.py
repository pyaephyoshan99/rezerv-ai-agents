"""Asana REST client and task reader against an in-memory Asana (no network): auth, pagination, rate limits,
GID validation, downloads that never carry the token, the Events API, signatures, and reading a task into the
run's ``Task`` (comments, attachments, PDFs, caps, task type)."""

from __future__ import annotations

import hashlib
import hmac

import httpx
import pytest

from rezerv_agents.config import AsanaFields, AsanaSettings
from rezerv_agents.integrations.asana import (
    TOKEN_ENV,
    AsanaClient,
    AsanaError,
    AsanaNotConfiguredError,
    load_token,
    verify_signature,
)
from rezerv_agents.integrations.asana_task import is_command, pdf_text, read_task, task_type
from tests.unit.asana_fake import (
    ALICE,
    BOT,
    FILES,
    PROJECT,
    RUN_ID,
    STATUS,
    STATUS_OPTIONS,
    TASK_GID,
    TASK_TYPE,
    TOKEN,
    FakeAsana,
    asana_settings,
    make_client,
    minimal_pdf,
)


def attachment(gid: str, name: str, host: str = "asana", url: str | None = None) -> dict[str, object]:
    return {
        "gid": gid,
        "name": name,
        "resource_subtype": host,
        "download_url": url if url is not None else f"{FILES}/{gid}",
    }


# ---------------------------------------------------------------- token and signatures


def test_load_token_needs_config_and_env() -> None:
    with pytest.raises(AsanaNotConfiguredError, match="project_gid"):
        load_token(AsanaSettings(), {TOKEN_ENV: TOKEN})
    with pytest.raises(AsanaNotConfiguredError, match=TOKEN_ENV):
        load_token(asana_settings(), {})
    assert load_token(asana_settings(), {TOKEN_ENV: TOKEN}) == TOKEN


def test_verify_signature() -> None:
    body = b'{"events":[]}'
    good = hmac.new(b"s3cret-value", body, hashlib.sha256).hexdigest()
    assert verify_signature("s3cret-value", body, good)
    assert not verify_signature("s3cret-value", body + b" ", good)
    assert not verify_signature("other-secret", body, good)
    assert not verify_signature("s3cret-value", body, "sha256=" + good)  # Asana sends bare hex
    assert not verify_signature("s3cret-value", body, None)
    assert not verify_signature(None, body, good)
    assert not verify_signature("", body, good)


def test_settings_enabled_and_allowlist() -> None:
    assert not AsanaSettings().enabled
    settings = asana_settings()
    assert settings.enabled
    assert settings.is_allowed(ALICE)
    assert not settings.is_allowed("2999")
    assert not settings.is_allowed(None)
    assert not settings.is_allowed("")


# ---------------------------------------------------------------- requests


async def test_requests_carry_the_token_and_read_a_task() -> None:
    fake = FakeAsana()
    task = await make_client(fake).get_task(TASK_GID)
    assert task.name == "Bookings crossing midnight fail"
    assert task.projects == (PROJECT,)
    assert task.tags == ("Bug",)
    assert task.option(STATUS) == "Ready for agent"
    assert task.option(RUN_ID) is None
    assert task.option(None) is None
    assert all(r.headers["authorization"] == f"Bearer {TOKEN}" for r in fake.requests)


@pytest.mark.parametrize("bad", ["abc", "12/../34", "1?x=2", "", "\u00b2", "\uff11\uff12"])
async def test_gids_must_be_ascii_digits(bad: str) -> None:
    fake = FakeAsana()
    with pytest.raises(AsanaError, match="invalid Asana gid"):
        await make_client(fake).get_task(bad)
    assert fake.requests == []


async def test_lists_are_paginated() -> None:
    fake = FakeAsana(page_size=2)
    for i in range(5):
        fake.add_comment(TASK_GID, f"comment {i}")
    comments = await make_client(fake).comments(TASK_GID)
    assert [c.text for c in comments] == [f"comment {i}" for i in range(5)]
    offsets = [r.params.get("offset") for r in fake.calls("GET", f"/tasks/{TASK_GID}/stories")]
    assert offsets == [None, "2", "4"]


async def test_rate_limit_is_retried_after_retry_after_capped() -> None:
    fake = FakeAsana()
    fake.fail("/users/me", 429, times=2, headers={"Retry-After": "3600"})
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    me = await make_client(fake, sleep=sleep).me()
    assert me["gid"] == BOT
    assert waits == [60.0, 60.0]  # capped


async def test_rate_limit_gives_up() -> None:
    fake = FakeAsana()
    fake.fail("/users/me", 429, times=10)
    with pytest.raises(AsanaError, match="returned 429") as info:
        await make_client(fake).me()
    assert info.value.status == 429


async def test_errors_carry_status_and_message_but_never_the_token() -> None:
    fake = FakeAsana()
    with pytest.raises(AsanaError) as info:
        await make_client(fake).get_task("9999")
    assert info.value.status == 404
    assert "task not found" in str(info.value)
    assert TOKEN not in str(info.value)


async def test_network_errors_become_asana_errors() -> None:
    def broken(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom")

    client = AsanaClient(
        settings=asana_settings(),
        token=TOKEN,
        client=httpx.AsyncClient(transport=httpx.MockTransport(broken)),
    )
    with pytest.raises(AsanaError, match="ConnectError") as info:
        await client.me()
    assert TOKEN not in str(info.value)


async def test_set_fields_and_comment_requests() -> None:
    fake = FakeAsana()
    client = make_client(fake)
    await client.set_fields(TASK_GID, {STATUS: STATUS_OPTIONS["Planning"], RUN_ID: "R-0001"})
    await client.add_comment(TASK_GID, "hello")
    put = fake.calls("PUT", f"/tasks/{TASK_GID}")[0]
    assert put.body == {"data": {"custom_fields": {STATUS: STATUS_OPTIONS["Planning"], RUN_ID: "R-0001"}}}
    assert fake.field_option(TASK_GID, STATUS) == "Planning"
    assert fake.field_option(TASK_GID, RUN_ID) == "R-0001"
    assert fake.comment_texts() == ["hello"]


async def test_enum_options_are_cached() -> None:
    fake = FakeAsana()
    client = make_client(fake)
    assert (await client.enum_options(STATUS))["Plan ready"] == STATUS_OPTIONS["Plan ready"]
    await client.enum_options(STATUS)
    assert len(fake.calls("GET", f"/custom_fields/{STATUS}")) == 1


# ---------------------------------------------------------------- downloads


async def test_downloads_never_send_the_token() -> None:
    fake = FakeAsana()
    fake.attachments[TASK_GID] = [attachment("8101", "log.txt")]
    fake.files["/8101"] = b"error at line 1"
    download = await make_client(fake).download("8101", max_bytes=1_000)
    assert download is not None
    assert download.content == b"error at line 1"
    assert not download.truncated
    file_requests = [r for r in fake.requests if r.url.startswith(FILES)]
    assert len(file_requests) == 1
    assert "authorization" not in file_requests[0].headers


async def test_download_is_capped() -> None:
    fake = FakeAsana()
    fake.attachments[TASK_GID] = [attachment("8101", "big.log")]
    fake.files["/8101"] = b"x" * 5_000
    download = await make_client(fake).download("8101", max_bytes=100)
    assert download is not None
    assert len(download.content) == 100
    assert download.truncated


@pytest.mark.parametrize(
    ("host", "url"),
    [("gdrive", None), ("external", None), ("asana", "http://files.asana-fake.test/8101"), ("asana", "")],
)
async def test_only_asana_hosted_https_files_are_downloaded(host: str, url: str | None) -> None:
    fake = FakeAsana()
    fake.attachments[TASK_GID] = [attachment("8101", "notes.txt", host=host, url=url)]
    fake.files["/8101"] = b"data"
    assert await make_client(fake).download("8101", max_bytes=100) is None
    assert not [r for r in fake.requests if "files.asana-fake.test" in r.url]


async def test_failed_download_is_none() -> None:
    fake = FakeAsana()
    fake.attachments[TASK_GID] = [attachment("8101", "gone.txt")]  # no file content: 404
    assert await make_client(fake).download("8101", max_bytes=100) is None


# ---------------------------------------------------------------- events API


async def test_events_page_and_expired_sync_token() -> None:
    fake = FakeAsana()
    fake.event_pages = [
        (412, {"errors": [{"message": "Sync token invalid or too old"}], "sync": "fresh-1"}),
        (200, {"data": [{"action": "changed"}, "junk"], "sync": "next-2", "has_more": True}),
    ]
    client = make_client(fake)
    first = await client.events(PROJECT, None)
    assert first.reset
    assert first.sync == "fresh-1"
    assert first.events == []
    second = await client.events(PROJECT, "fresh-1")
    assert not second.reset
    assert second.events == [{"action": "changed"}]
    assert second.sync == "next-2"
    assert second.has_more
    assert fake.calls("GET", "/events")[1].params == {"resource": PROJECT, "sync": "fresh-1"}


# ---------------------------------------------------------------- reading a task


async def test_read_task_with_comments_and_attachments() -> None:
    fake = FakeAsana()
    fake.add_comment(TASK_GID, "It also happens for 22:30-00:30.", author=ALICE)
    fake.add_comment(TASK_GID, "/approve", author=ALICE)  # commands are not task text
    fake.add_comment(TASK_GID, "Plan ready for R-0001", author=BOT)  # nor the bot's own comments
    fake.attachments[TASK_GID] = [
        attachment("8101", "server.log"),
        attachment("8102", "Report.PDF"),
        attachment("8103", "screenshot.png"),
        attachment("8104", "spec.docx"),
        attachment("8105", "design.txt", host="gdrive"),
    ]
    fake.files["/8101"] = b"ERROR BookingValidator: end must be after start"
    fake.files["/8102"] = minimal_pdf("Stack trace at BookingService line 42")
    client = make_client(fake)
    settings = asana_settings()
    task = await read_task(client, await client.get_task(TASK_GID), settings, bot_gid=BOT)

    assert task.title == "Bookings crossing midnight fail"
    assert task.source == f"asana:{TASK_GID}"
    assert task.task_type == "bug"  # the Bug tag
    text = task.description
    assert "returns 400" in text
    assert "https://monitoring.example/issues/123" in text  # monitoring link kept for bugs
    assert "It also happens for 22:30-00:30." in text
    assert "/approve" not in text
    assert "Plan ready" not in text
    assert "## Attachment: server.log\n\nERROR BookingValidator" in text
    assert "## Attachment: Report.PDF\n\nStack trace at BookingService line 42" in text
    for name in ("screenshot.png", "spec.docx", "design.txt"):  # listed by name only
        assert f"- {name}" in text


async def test_read_task_caps() -> None:
    fake = FakeAsana()
    fake.tasks[TASK_GID]["notes"] = "n" * 500
    fake.attachments[TASK_GID] = [attachment("8101", "big.log"), attachment("8102", "huge.pdf")]
    fake.files["/8101"] = b"L" * 1_000
    fake.files["/8102"] = minimal_pdf("x") + b"%" * 2_000
    client = make_client(fake)
    settings = asana_settings(max_attachment_bytes=100, max_pdf_bytes=200, max_task_chars=1_500)
    task = await read_task(client, await client.get_task(TASK_GID), settings, bot_gid=BOT)
    assert "L" * 100 + "\n[... truncated at 100 bytes]" in task.description
    assert "huge.pdf\n\n(too large to read: over 200 bytes)" in task.description

    small = asana_settings(max_task_chars=200)
    task = await read_task(client, await client.get_task(TASK_GID), small, bot_gid=BOT)
    assert task.description.endswith("[... task text truncated]")
    assert len(task.description) < 250


def test_pdf_text_handles_broken_and_long_pdfs() -> None:
    assert pdf_text(b"not a pdf", max_pages=3).startswith("(could not read this PDF")
    assert pdf_text(minimal_pdf("only page"), max_pages=1) == "only page"


async def test_task_type_from_field_then_tags() -> None:
    fake = FakeAsana()
    client = make_client(fake)
    task = await client.get_task(TASK_GID)
    assert task_type(task, asana_settings()) == "bug"  # tag
    fake.tasks[TASK_GID]["tags"] = []
    assert task_type(await client.get_task(TASK_GID), asana_settings()) == "feature"  # default
    fake.tasks[TASK_GID]["custom_fields"].append(
        {"gid": TASK_TYPE, "resource_subtype": "enum", "enum_value": {"gid": "4403", "name": "Chore"}}
    )
    fields = AsanaFields(agent_status=STATUS, repo="3002", risk="3003", run_id=RUN_ID, task_type=TASK_TYPE)
    assert task_type(await client.get_task(TASK_GID), asana_settings(fields=fields)) == "chore"


def test_is_command() -> None:
    assert is_command("/approve")
    assert is_command("  /REVISE do X")
    assert is_command("/remember always do Y")
    assert not is_command("please /approve")
    assert not is_command("")
    assert not is_command("/approved")
