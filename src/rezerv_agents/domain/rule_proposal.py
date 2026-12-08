"""Rule proposals (BUILD_SPEC.md section 9.4): what people asked the agents to remember, and their drafts.

Lifecycle (``status``):

    proposed ──draft──> drafted | duplicate | not_a_rule | draft_failed
    drafted | duplicate ──approve──> approved ──rules PR──> pr_open ──> merged | closed
                                              └─(gives up)─> pr_failed
    any status before pr_open ──reject──> rejected

``proposed`` rows are drafted by the Rule Drafter (Haiku) in ``serve``. A person approves or rejects a draft
in the Console; approval opens a PR to the target repo adding the rule with ``Status: active``. Humans merge
it.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

RuleSource = Literal["remember", "console", "agent_fix"]
RuleStatus = Literal[
    "proposed",
    "drafted",
    "duplicate",
    "not_a_rule",
    "draft_failed",
    "approved",
    "pr_open",
    "pr_failed",
    "merged",
    "closed",
    "rejected",
]
RULE_STATUSES: tuple[RuleStatus, ...] = (
    "proposed",
    "drafted",
    "duplicate",
    "not_a_rule",
    "draft_failed",
    "approved",
    "pr_open",
    "pr_failed",
    "merged",
    "closed",
    "rejected",
)
RULE_SOURCES: tuple[RuleSource, ...] = ("remember", "console", "agent_fix")
APPROVABLE: frozenset[RuleStatus] = frozenset({"drafted", "duplicate"})
REJECTABLE: frozenset[RuleStatus] = frozenset(
    {"proposed", "drafted", "duplicate", "not_a_rule", "draft_failed", "approved", "pr_failed"}
)

MAX_TITLE_CHARS = 120
MAX_BULLET_CHARS = 300
MAX_BULLETS = 6
MAX_GLOBS = 10


class RuleDraft(BaseModel):
    """The Rule Drafter's structured output, cleaned by ``agents.rule_drafter.sanitize_draft`` before use."""

    model_config = ConfigDict(extra="forbid")

    is_rule: bool = Field(
        description="False if the text is a one-off fix or request, not a lasting team convention."
    )
    title: str = Field(default="", max_length=200, description="Imperative rule title, one line.")
    bullets: list[str] = Field(
        default_factory=list, max_length=10, description="What to do / not do. One line each."
    )
    why: str = Field(default="", max_length=400, description="One line: the reason for the rule.")
    area: str = Field(default="general", max_length=100, description="'general' or one of the listed areas.")
    applies_to: list[str] = Field(
        default_factory=list, max_length=20, description="Repository path globs the rule is about."
    )
    duplicate_of: str | None = Field(
        default=None, max_length=200, description="Exact title of an existing rule that already says this."
    )
    reason: str = Field(default="", max_length=600, description="Short explanation of these choices.")


class RuleProposal(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: int
    repo: str
    area: str | None
    text: str
    source: RuleSource
    source_run_id: str | None
    proposed_by: str
    status: RuleStatus
    draft: RuleDraft | None
    rule_markdown: str | None
    draft_attempts: int
    last_error: str | None
    decided_by: str | None
    decided_at: datetime | None
    decision_note: str | None
    eval_result: dict[str, Any] | None
    pr_number: int | None
    pr_url: str | None
    pr_branch: str | None
    pr_attempts: int
    created_at: datetime
    updated_at: datetime
