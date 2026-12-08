"""Rule proposals (M8a): source, draft, decision, rules PR and a work lease; status and source constraints.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-08
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

_STATUSES = (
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
_SOURCES = ("remember", "console", "agent_fix")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def upgrade() -> None:
    op.add_column(
        "rule_proposals", sa.Column("source", sa.String(16), nullable=False, server_default="remember")
    )
    # Console "save as rule" rows (M7) are recognisable by their actor.
    op.execute("UPDATE rule_proposals SET source = 'console' WHERE proposed_by LIKE 'console:%'")
    op.alter_column("rule_proposals", "source", server_default=None)
    op.add_column("rule_proposals", sa.Column("draft_json", postgresql.JSONB, nullable=True))
    op.add_column("rule_proposals", sa.Column("rule_markdown", sa.Text, nullable=True))
    op.add_column(
        "rule_proposals", sa.Column("draft_attempts", sa.Integer, nullable=False, server_default="0")
    )
    op.add_column("rule_proposals", sa.Column("last_error", sa.Text, nullable=True))
    op.add_column("rule_proposals", sa.Column("lease_until", sa.DateTime(timezone=True), nullable=True))
    op.add_column("rule_proposals", sa.Column("decided_by", sa.String(200), nullable=True))
    op.add_column("rule_proposals", sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("rule_proposals", sa.Column("decision_note", sa.Text, nullable=True))
    op.add_column("rule_proposals", sa.Column("pr_url", sa.Text, nullable=True))
    op.add_column("rule_proposals", sa.Column("pr_branch", sa.Text, nullable=True))
    op.add_column("rule_proposals", sa.Column("pr_attempts", sa.Integer, nullable=False, server_default="0"))
    op.add_column(
        "rule_proposals",
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_check_constraint("rule_proposals_status_valid", "rule_proposals", _in("status", _STATUSES))
    op.create_check_constraint("rule_proposals_source_valid", "rule_proposals", _in("source", _SOURCES))
    op.create_index("rule_proposals_status", "rule_proposals", ["status", "id"])
    op.create_index("rule_proposals_repo_pr", "rule_proposals", ["repo", "pr_number"])


def downgrade() -> None:
    op.drop_index("rule_proposals_repo_pr", table_name="rule_proposals")
    op.drop_index("rule_proposals_status", table_name="rule_proposals")
    op.drop_constraint("rule_proposals_source_valid", "rule_proposals", type_="check")
    op.drop_constraint("rule_proposals_status_valid", "rule_proposals", type_="check")
    # Statuses added in M8a do not exist before it; keep the rows, as "proposed".
    op.execute("UPDATE rule_proposals SET status = 'proposed' WHERE status <> 'proposed'")
    for column in (
        "updated_at",
        "pr_attempts",
        "pr_branch",
        "pr_url",
        "decision_note",
        "decided_at",
        "decided_by",
        "lease_until",
        "last_error",
        "draft_attempts",
        "rule_markdown",
        "draft_json",
        "source",
    ):
        op.drop_column("rule_proposals", column)
