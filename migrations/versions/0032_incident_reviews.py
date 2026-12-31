"""0032_incident_reviews: post-incident reviews, and the ``review`` event kind (ADR-0035, WP-401).

One row per version of a case's review: the facts as they were when drafted
(they outlive the events they came from), the person's text, and who
published it. A published row never changes: a trigger on both engines
refuses the UPDATE. Only the retention sweep deletes.

The event constraint is recreated for ``review`` as 0022 did for ``trace``.
The downgrade drops the reviews and their ``review`` events, which the
constraint before this revision doesn't admit.

Revision ID: 0032
Revises: 0031
Create Date: 2026-12-31
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from sentinelwarden.domain.events import EventKind

revision = "0032"
down_revision = "0031"
branch_labels = None
depends_on = None

_NAME = "ck_events_kind"
_APPEND_ONLY_MSG = "INV-03: events are append-only"
_PUBLISHED_MSG = "ADR-0035: a published review never changes"


def _replace(kinds: tuple[str, ...]) -> None:
    with op.batch_alter_table("events", recreate="auto") as batch:
        batch.drop_constraint(_NAME, type_="check")
        batch.create_check_constraint(_NAME, f"kind IN ({', '.join(repr(k) for k in kinds)})")
    if op.get_bind().dialect.name == "sqlite":  # the rebuild dropped 0002's guard
        op.execute("DROP TRIGGER IF EXISTS trg_events_append_only")
        op.execute(
            "CREATE TRIGGER trg_events_append_only BEFORE UPDATE ON events "
            f"BEGIN SELECT RAISE(ABORT, '{_APPEND_ONLY_MSG}'); END;"
        )


def upgrade() -> None:
    _replace(tuple(k.value for k in EventKind))
    op.create_table(
        "incident_reviews",
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("tenant_id", sa.Text, nullable=False),
        sa.Column("case_id", sa.Text, sa.ForeignKey("cases.id"), nullable=False),
        sa.Column("version", sa.Integer, nullable=False),
        sa.Column("state", sa.Text, nullable=False),
        # The resolution this version covers: a later one makes it out of date.
        sa.Column("resolved_ts", sa.BigInteger, nullable=False),
        sa.Column("facts_json", sa.Text, nullable=False),
        sa.Column("text_json", sa.Text, nullable=False),
        # Bumped by every save: an edit of an older one is refused.
        sa.Column("revision", sa.Integer, nullable=False, server_default=sa.text("0")),
        sa.Column("drafted_ts", sa.BigInteger, nullable=False),
        sa.Column("edited_by", sa.Text),
        sa.Column("edited_ts", sa.BigInteger),
        sa.Column("published_by", sa.Text),
        sa.Column("published_ts", sa.BigInteger),
        sa.CheckConstraint("state IN ('draft', 'published')", name="ck_incident_reviews_state"),
        sa.CheckConstraint(
            "state = 'draft' OR (published_by IS NOT NULL AND published_ts IS NOT NULL)",
            name="ck_incident_reviews_published",
        ),
        sa.UniqueConstraint("tenant_id", "case_id", "version", name="uq_incident_reviews_version"),
    )
    if op.get_bind().dialect.name == "sqlite":
        op.execute(
            "CREATE TRIGGER trg_incident_reviews_published BEFORE UPDATE ON incident_reviews "
            f"WHEN old.state = 'published' BEGIN SELECT RAISE(ABORT, '{_PUBLISHED_MSG}'); END;"
        )
        return
    op.execute(
        "CREATE FUNCTION fn_incident_reviews_published() RETURNS trigger AS $fn$ "
        f"BEGIN RAISE EXCEPTION '{_PUBLISHED_MSG}'; END; $fn$ LANGUAGE plpgsql"
    )
    op.execute(
        "CREATE TRIGGER trg_incident_reviews_published BEFORE UPDATE ON incident_reviews "
        "FOR EACH ROW WHEN (OLD.state = 'published') "
        "EXECUTE FUNCTION fn_incident_reviews_published()"
    )


def downgrade() -> None:
    op.drop_table("incident_reviews")
    if op.get_bind().dialect.name != "sqlite":
        op.execute("DROP FUNCTION IF EXISTS fn_incident_reviews_published()")
    op.execute("DELETE FROM events WHERE kind = 'review'")
    _replace(tuple(k.value for k in EventKind if k is not EventKind.REVIEW))
