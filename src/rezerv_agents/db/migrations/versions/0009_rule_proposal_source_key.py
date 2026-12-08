"""H1 hardening: rule_proposals.source_key, so a retried command saves one proposal
(docs/reviews/2026-12-08.md, P2).

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-08
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("rule_proposals", sa.Column("source_key", sa.String(200), nullable=True))
    op.create_index("rule_proposals_source_key", "rule_proposals", ["source_key"], unique=True)


def downgrade() -> None:
    op.drop_index("rule_proposals_source_key", table_name="rule_proposals")
    op.drop_column("rule_proposals", "source_key")
