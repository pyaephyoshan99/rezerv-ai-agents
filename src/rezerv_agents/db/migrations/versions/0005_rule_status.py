"""Rule proposals: status ``new`` becomes ``proposed`` (BUILD_SPEC.md section 9.4).

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-08
"""

from __future__ import annotations

from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("UPDATE rule_proposals SET status = 'proposed' WHERE status = 'new'")


def downgrade() -> None:
    op.execute("UPDATE rule_proposals SET status = 'new' WHERE status = 'proposed'")
