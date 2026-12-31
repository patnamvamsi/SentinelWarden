"""0033_review_follow_ups: a review's follow-up actions and its repeat check (ADR-0035, WP-402).

Both belong to the case, not to one version of its review: a published
version never changes, and what is still to do has to.

Revision ID: 0033
Revises: 0032
Create Date: 2026-12-31
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0033"
down_revision = "0032"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "review_actions",
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("tenant_id", sa.Text, nullable=False),
        sa.Column("case_id", sa.Text, sa.ForeignKey("cases.id"), nullable=False),
        sa.Column("title", sa.Text, nullable=False),
        sa.Column("owner_id", sa.Text, sa.ForeignKey("users.id"), nullable=False),
        # A calendar date (YYYY-MM-DD): overdue from the next day, UTC.
        sa.Column("due_on", sa.Text, nullable=False),
        sa.Column("state", sa.Text, nullable=False),
        sa.Column("reason", sa.Text),
        sa.Column("created_ts", sa.BigInteger, nullable=False),
        sa.Column("updated_ts", sa.BigInteger, nullable=False),
        sa.CheckConstraint("state IN ('open', 'done', 'dropped')", name="ck_review_actions_state"),
        sa.CheckConstraint(
            "state <> 'dropped' OR (reason IS NOT NULL AND reason <> '')",
            name="ck_review_actions_dropped",
        ),
        sa.Index("ix_review_actions_case", "tenant_id", "case_id"),
        sa.Index("ix_review_actions_due", "tenant_id", "state", "due_on"),
    )
    op.create_table(
        "review_repeat_checks",
        sa.Column("tenant_id", sa.Text, primary_key=True),
        sa.Column("case_id", sa.Text, sa.ForeignKey("cases.id"), primary_key=True),
        sa.Column("resolved_ts", sa.BigInteger, primary_key=True),
        sa.Column("checked_ts", sa.BigInteger, nullable=False),
        # The first case of the same alert that opened in the window; NULL: none did.
        sa.Column("repeat_case_id", sa.Text, sa.ForeignKey("cases.id")),
    )


def downgrade() -> None:
    op.drop_table("review_repeat_checks")
    op.drop_table("review_actions")
