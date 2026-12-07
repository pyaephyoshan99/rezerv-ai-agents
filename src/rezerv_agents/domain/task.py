"""The task a run works on. Its text is untrusted data (BUILD_SPEC.md section 14.5)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

TaskType = Literal["bug", "feature", "chore"]


class Task(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    title: str = Field(min_length=1, max_length=300)
    description: str
    task_type: TaskType = "feature"
    source: str = "cli"  # "cli" now; "asana:<gid>" from M6


def task_from_markdown(text: str, *, task_type: TaskType, fallback_title: str) -> Task:
    """First ``# heading`` (if any) becomes the title; the whole file is the description."""
    title = fallback_title
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("# "):
            title = stripped[2:].strip() or fallback_title
            break
        if stripped:
            break
    return Task(title=title[:300], description=text, task_type=task_type)
