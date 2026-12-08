"""SQLAlchemy models for the tables in BUILD_SPEC.md section 10.

M4a tables:
- ``runs``, ``stage_results``, ``plans``, ``settings``;
- ``run_events``: append-only, enforced by a trigger;
- ``jobs``: the Postgres-backed job queue.

M4b tables (the LLM gateway):
- ``run_tokens``: per-job gateway tokens (only their SHA-256 is stored);
- ``llm_calls``: every model call with tokens and cost. Budgets are sums over it (no separate counter that
  could drift); the limits live in config.

M5 tables (GitHub):
- ``webhook_deliveries``: each GitHub delivery ID is processed once (GitHub redelivers);
- ``rule_proposals``: ``/remember`` and Console "save as rule" requests, status ``proposed``.
  Reviewing them is M8 (section 9.4).

M6 tables (Asana):
- ``asana_inbox``: Asana events (webhook or Events API), stored first and processed afterwards, because Asana
  wants a webhook answer within seconds. Events have no ID, so ``dedupe_key`` is the SHA-256 of the event;
- ``asana_outbox``: one row per state change of an Asana run, written in the same transaction as the change.
  A sender sets the task's fields and posts comments in order, retrying when Asana is unavailable.
M9a: ``folder_summaries``: short model-written summaries of code folders, per repo, folder and content hash
(``knowledge/summaries.py``); a row is never updated, a changed folder gets a new row.
M8a: ``rule_proposals`` gains its source, the Rule Drafter's draft, the decision, the rules PR, and a lease
(migration 0006). Statuses are listed in ``domain/rule_proposal.py``.

Schema changes go through Alembic migrations in ``db/migrations``.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, ClassVar

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from rezerv_agents.domain.rule_proposal import RULE_SOURCES, RULE_STATUSES
from rezerv_agents.statemachine import RunState

STATES_SQL = ", ".join(f"'{s.value}'" for s in RunState)
JOB_STATUSES = ("queued", "running", "done", "failed")


class Base(DeclarativeBase):
    type_annotation_map: ClassVar[dict[Any, Any]] = {dict[str, Any]: JSONB}


def _now() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class RunRow(Base):
    __tablename__ = "runs"
    __table_args__ = (
        CheckConstraint(f"state IN ({STATES_SQL})", name="runs_state_valid"),
        Index("runs_repo_pr", "repo", "pr_number"),
        Index("runs_asana_task", "asana_task_gid"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)  # R-0005
    number: Mapped[int] = mapped_column(Integer, unique=True, nullable=False)
    asana_task_gid: Mapped[str | None] = mapped_column(String(64))
    repo: Mapped[str] = mapped_column(Text, nullable=False)
    task_type: Mapped[str] = mapped_column(String(16), nullable=False)
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    task_json: Mapped[dict[str, Any]] = mapped_column(nullable=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    branch: Mapped[str | None] = mapped_column(String(200))
    base_sha: Mapped[str | None] = mapped_column(String(64))
    workspace: Mapped[str | None] = mapped_column(Text)
    pr_number: Mapped[int | None] = mapped_column(Integer)
    risk: Mapped[str | None] = mapped_column(String(16))
    created_by: Mapped[str] = mapped_column(String(200), nullable=False)
    created_at: Mapped[datetime] = _now()
    updated_at: Mapped[datetime] = _now()


class RunEventRow(Base):
    """Append-only audit log of state transitions (UPDATE/DELETE are rejected by a trigger)."""

    __tablename__ = "run_events"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("runs.id"), nullable=False, index=True)
    from_state: Mapped[str | None] = mapped_column(String(32))  # None for creation
    to_state: Mapped[str] = mapped_column(String(32), nullable=False)
    actor: Mapped[str] = mapped_column(String(200), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = _now()


class StageResultRow(Base):
    __tablename__ = "stage_results"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("runs.id"), nullable=False, index=True)
    stage: Mapped[str] = mapped_column(String(32), nullable=False)
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[str] = mapped_column(String(16), nullable=False)  # ok | failed
    summary: Mapped[str] = mapped_column(Text, nullable=False, default="")
    output_json: Mapped[dict[str, Any] | None] = mapped_column()
    ground_truth_json: Mapped[dict[str, Any] | None] = mapped_column()
    cost_usd: Mapped[float] = mapped_column(Numeric(12, 6, asdecimal=False), nullable=False, default=0)
    turns: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    usage_json: Mapped[dict[str, Any] | None] = mapped_column()
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime] = _now()


class PlanRow(Base):
    __tablename__ = "plans"
    __table_args__ = (UniqueConstraint("run_id", "version", name="plans_run_version_unique"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("runs.id"), nullable=False, index=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    plan_json: Mapped[dict[str, Any]] = mapped_column(nullable=False)
    feedback: Mapped[str | None] = mapped_column(Text)  # engineer feedback given on this version (revise)
    approved_by: Mapped[str | None] = mapped_column(String(200))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _now()


class SettingRow(Base):
    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[dict[str, Any]] = mapped_column(nullable=False)
    updated_at: Mapped[datetime] = _now()


class JobRow(Base):
    """One stage of one run. At most one queued or running job per run (partial unique index)."""

    __tablename__ = "jobs"
    __table_args__ = (
        CheckConstraint(
            "status IN (" + ", ".join(f"'{s}'" for s in JOB_STATUSES) + ")", name="jobs_status_valid"
        ),
        Index("jobs_queue", "status", "run_after", "id"),
        Index(
            "jobs_one_active_per_run",
            "run_id",
            unique=True,
            postgresql_where=text("status IN ('queued', 'running')"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("runs.id"), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="queued")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    run_after: Mapped[datetime] = _now()
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    locked_by: Mapped[str | None] = mapped_column(String(200))
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _now()
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class RunTokenRow(Base):
    """A gateway token for one job of one run. Valid until revoked (job end) or the run stops."""

    __tablename__ = "run_tokens"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)  # sha256 hex; never the token
    run_id: Mapped[str] = mapped_column(ForeignKey("runs.id"), nullable=False, index=True)
    job_id: Mapped[int | None] = mapped_column(ForeignKey("jobs.id"))
    stage: Mapped[str] = mapped_column(String(32), nullable=False)
    run_limit_usd: Mapped[float] = mapped_column(Numeric(12, 6, asdecimal=False), nullable=False)
    refusal: Mapped[str | None] = mapped_column(Text)  # why the gateway last refused this token
    created_at: Mapped[datetime] = _now()
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class LlmCallRow(Base):
    __tablename__ = "llm_calls"
    __table_args__ = (Index("llm_calls_created_at", "created_at"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("runs.id"), nullable=False, index=True)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    stage: Mapped[str] = mapped_column(String(32), nullable=False)
    model: Mapped[str] = mapped_column(String(100), nullable=False)
    status_code: Mapped[int] = mapped_column(Integer, nullable=False)
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cache_read_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cache_write_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cache_write_1h_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cost_usd: Mapped[float] = mapped_column(Numeric(12, 6, asdecimal=False), nullable=False, default=0)
    duration_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = _now()


class GatewayReservationRow(Base):
    """The worst-case cost of one model call in flight. Counted against every budget until the call is
    recorded in ``llm_calls`` (which deletes the row) or the reservation expires (the gateway died
    mid-call)."""

    __tablename__ = "gateway_reservations"
    __table_args__ = (Index("gateway_reservations_expires_at", "expires_at"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("runs.id"), nullable=False, index=True)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    amount_usd: Mapped[float] = mapped_column(Numeric(12, 6, asdecimal=False), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class WebhookDeliveryRow(Base):
    """A webhook delivery already handled (``X-GitHub-Delivery``). Redeliveries are ignored."""

    __tablename__ = "webhook_deliveries"

    delivery_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    source: Mapped[str] = mapped_column(String(16), nullable=False)  # github (asana from M6)
    event: Mapped[str] = mapped_column(String(64), nullable=False)
    outcome: Mapped[str] = mapped_column(Text, nullable=False, default="")
    received_at: Mapped[datetime] = _now()


class RuleProposalRow(Base):
    """A team rule someone asked the agents to remember (section 9.4), its draft, decision and rules PR (M8).

    ``lease_until`` marks a row a ``serve`` process is drafting or opening a PR for, so two processes never do
    the same work; a crashed process's lease simply expires.
    """

    __tablename__ = "rule_proposals"
    __table_args__ = (
        CheckConstraint(
            "status IN (" + ", ".join(f"'{s}'" for s in RULE_STATUSES) + ")",
            name="rule_proposals_status_valid",
        ),
        CheckConstraint(
            "source IN (" + ", ".join(f"'{s}'" for s in RULE_SOURCES) + ")",
            name="rule_proposals_source_valid",
        ),
        Index("rule_proposals_status", "status", "id"),
        Index("rule_proposals_repo_pr", "repo", "pr_number"),
        Index("rule_proposals_source_key", "source_key", unique=True),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    repo: Mapped[str] = mapped_column(Text, nullable=False)
    area: Mapped[str | None] = mapped_column(String(100))
    text: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="remember")
    source_run_id: Mapped[str | None] = mapped_column(ForeignKey("runs.id"))
    # The command that created it (``github-comment:<id>``, ``asana-story:<gid>``): a retried command
    # finds its proposal instead of saving a second one. None for proposals from the Console.
    source_key: Mapped[str | None] = mapped_column(String(200))
    proposed_by: Mapped[str] = mapped_column(String(200), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="proposed")
    draft_json: Mapped[dict[str, Any] | None] = mapped_column()
    rule_markdown: Mapped[str | None] = mapped_column(Text)
    draft_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(Text)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decided_by: Mapped[str | None] = mapped_column(String(200))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decision_note: Mapped[str | None] = mapped_column(Text)
    eval_result_json: Mapped[dict[str, Any] | None] = mapped_column()
    pr_number: Mapped[int | None] = mapped_column(Integer)
    pr_url: Mapped[str | None] = mapped_column(Text)
    pr_branch: Mapped[str | None] = mapped_column(Text)
    pr_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = _now()
    updated_at: Mapped[datetime] = _now()


class FolderSummaryRow(Base):
    """A folder summary for one version of a folder's files (M9)."""

    __tablename__ = "folder_summaries"
    __table_args__ = (UniqueConstraint("repo", "folder", "content_hash", name="folder_summaries_unique"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    repo: Mapped[str] = mapped_column(Text, nullable=False)
    folder: Mapped[str] = mapped_column(Text, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    model: Mapped[str] = mapped_column(String(100), nullable=False)
    created_at: Mapped[datetime] = _now()


QUEUE_STATUSES = ("pending", "done", "failed")


class AsanaInboxRow(Base):
    """An Asana event waiting to be processed (or processed: ``status`` done/failed, with ``outcome``)."""

    __tablename__ = "asana_inbox"
    __table_args__ = (
        CheckConstraint(
            "status IN (" + ", ".join(f"'{s}'" for s in QUEUE_STATUSES) + ")", name="asana_inbox_status_valid"
        ),
        Index("asana_inbox_queue", "status", "run_after", "id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    dedupe_key: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False)  # webhook | poll
    event: Mapped[dict[str, Any]] = mapped_column(nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    outcome: Mapped[str] = mapped_column(Text, nullable=False, default="")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(Text)
    run_after: Mapped[datetime] = _now()
    received_at: Mapped[datetime] = _now()
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AsanaOutboxRow(Base):
    """A run state change to show on its Asana task. Sent in ``id`` order per run."""

    __tablename__ = "asana_outbox"
    __table_args__ = (
        CheckConstraint(
            "status IN (" + ", ".join(f"'{s}'" for s in QUEUE_STATUSES) + ")",
            name="asana_outbox_status_valid",
        ),
        Index("asana_outbox_queue", "status", "run_after", "id"),
        Index("asana_outbox_run", "run_id", "id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("runs.id"), nullable=False)
    task_gid: Mapped[str] = mapped_column(String(64), nullable=False)
    to_state: Mapped[str] = mapped_column(String(32), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    actor: Mapped[str] = mapped_column(String(200), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(Text)
    run_after: Mapped[datetime] = _now()
    created_at: Mapped[datetime] = _now()
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
