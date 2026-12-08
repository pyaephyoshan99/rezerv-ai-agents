"""An Asana task as the run's ``Task`` (BUILD_SPEC.md section 8.1): name, notes, comments and attachments.

Everything here is untrusted text. It becomes the task description, which agents only ever see inside a
delimited ``<task>`` block. Attachments: ``.txt``, ``.md`` and ``.log`` are read (capped), ``.pdf`` text is
extracted (capped, in a thread), images and anything else are listed by name only. The bot's own comments
and agent command comments are left out.
"""

from __future__ import annotations

import asyncio
import io
from pathlib import PurePosixPath

from rezerv_agents.config import AsanaSettings
from rezerv_agents.domain.task import Task, TaskType
from rezerv_agents.integrations.asana import AsanaClient, AsanaTask, Attachment
from rezerv_agents.logs import get_logger

TEXT_SUFFIXES = frozenset({".txt", ".md", ".log"})
PDF_SUFFIX = ".pdf"
COMMANDS = ("/approve", "/revise", "/stop", "/remember")
TASK_TYPES: tuple[TaskType, ...] = ("bug", "feature", "chore")
BUG_TAGS = frozenset({"bug", "incident"})

_log = get_logger(__name__)


def task_type(task: AsanaTask, settings: AsanaSettings) -> TaskType:
    """The optional "Task type" field if set, else ``bug`` for a bug/incident tag, else ``feature``."""
    fields = settings.fields
    chosen = (task.option(fields.task_type) or "").strip().lower() if fields is not None else ""
    for kind in TASK_TYPES:
        if chosen == kind:
            return kind
    if any(tag.strip().lower() in BUG_TAGS for tag in task.tags):
        return "bug"
    return "feature"


def is_command(text: str) -> bool:
    words = text.strip().split(maxsplit=1)
    return bool(words) and words[0].lower() in COMMANDS


def pdf_text(data: bytes, *, max_pages: int) -> str:
    from pypdf import PdfReader
    from pypdf.errors import PyPdfError

    try:
        reader = PdfReader(io.BytesIO(data))
        total = len(reader.pages)
        pages = [reader.pages[i].extract_text() or "" for i in range(min(total, max_pages))]
    except (PyPdfError, ValueError, KeyError, TypeError, AttributeError, OSError, RecursionError) as exc:
        return f"(could not read this PDF: {type(exc).__name__})"
    text = "\n".join(p.strip() for p in pages if p.strip())
    more = total - max_pages
    if more > 0:
        text += f"\n[... {more} more page(s) not read]"
    return text or "(no text found in this PDF; it may be scanned images)"


async def read_task(client: AsanaClient, task: AsanaTask, settings: AsanaSettings, *, bot_gid: str) -> Task:
    parts = [task.notes.strip() or "(no description)"]
    if task.url:
        parts.append(f"Asana task: {task.url}")

    comments = [
        c for c in await client.comments(task.gid) if c.author_gid != bot_gid and not is_command(c.text)
    ]
    if comments:
        parts.append(
            "## Comments\n\n" + "\n\n".join(f"{c.author_name} ({c.created_at}):\n{c.text}" for c in comments)
        )

    unread: list[str] = []
    for attachment in await client.attachments(task.gid):
        section = await _read_attachment(client, attachment, settings)
        if section is None:
            unread.append(attachment.name)
        else:
            parts.append(section)
    if unread:
        parts.append(
            "## Attachments not read (images or other files)\n\n" + "\n".join(f"- {n}" for n in unread)
        )

    description = "\n\n".join(parts)
    if len(description) > settings.max_task_chars:
        description = description[: settings.max_task_chars] + "\n\n[... task text truncated]"
    return Task(
        title=(" ".join(task.name.split()) or "Untitled task")[:300],
        description=description,
        task_type=task_type(task, settings),
        source=f"asana:{task.gid}",
    )


async def _read_attachment(
    client: AsanaClient, attachment: Attachment, settings: AsanaSettings
) -> str | None:
    suffix = PurePosixPath(attachment.name.lower()).suffix
    if attachment.host != "asana" or suffix not in TEXT_SUFFIXES | {PDF_SUFFIX}:
        return None
    limit = settings.max_pdf_bytes if suffix == PDF_SUFFIX else settings.max_attachment_bytes
    download = await client.download(attachment.gid, max_bytes=limit)
    if download is None:
        return None
    if suffix == PDF_SUFFIX:
        if download.truncated:
            return f"## Attachment: {attachment.name}\n\n(too large to read: over {limit} bytes)"
        text = await asyncio.to_thread(pdf_text, download.content, max_pages=settings.max_pdf_pages)
    else:
        text = download.content.decode("utf-8", errors="replace")
        if download.truncated:
            text += f"\n[... truncated at {limit} bytes]"
    return f"## Attachment: {attachment.name}\n\n{text.strip()}"
