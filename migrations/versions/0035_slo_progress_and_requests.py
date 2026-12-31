"""0035_slo_progress_and_requests: freshness and request targets (ADR-0037, WP-413).

A freshness target keeps the limit it was measured with. A request target
keeps the two counters it compares, and its hours count requests: ``bad`` is
how many failed (NULL for a target counted in minutes, whose bad minutes are
listed).

Revision ID: 0035
Revises: 0034
Create Date: 2026-12-31
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0035"
down_revision = "0034"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("slos", sa.Column("limit_s", sa.Integer))
    op.add_column("slos", sa.Column("good_query", sa.Text))
    op.add_column("slos", sa.Column("total_query", sa.Text))
    # How much of the history was known, in minutes: good and bad may be requests.
    op.add_column("slos", sa.Column("known_min", sa.Integer))
    op.execute("UPDATE slos SET known_min = good + bad")
    op.add_column("slo_hours", sa.Column("bad", sa.BigInteger))
    if op.get_bind().dialect.name == "postgresql":  # SQLite's integers are already 64-bit
        for table, column in (("slos", "good"), ("slos", "bad"), ("slo_hours", "good")):
            op.alter_column(table, column, type_=sa.BigInteger)


def downgrade() -> None:
    # Hours that count requests, and targets that need the new columns, mean nothing before.
    kinds = "measure NOT IN ('availability', 'running')"
    op.execute(f"DELETE FROM slo_hours WHERE slo_id IN (SELECT id FROM slos WHERE {kinds})")  # noqa: S608 — constant
    op.execute(f"DELETE FROM slos WHERE {kinds}")  # noqa: S608 — constant
    if op.get_bind().dialect.name == "postgresql":
        for table, column in (("slos", "good"), ("slos", "bad"), ("slo_hours", "good")):
            op.alter_column(table, column, type_=sa.Integer)
    op.drop_column("slo_hours", "bad")
    for column in ("known_min", "total_query", "good_query", "limit_s"):
        op.drop_column("slos", column)
