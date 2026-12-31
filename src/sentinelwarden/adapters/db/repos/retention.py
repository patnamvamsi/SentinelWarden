"""The retention sweep's delete path (03 §2.4, 02 §7; BL-028).

``events`` is append-only (``trg_events_append_only`` aborts any UPDATE),
and this is the **only** code that deletes from it. Audit tables
(proposals, approvals, policy_grants, outbox, feedback, shadow_records,
users, role_assignments) are never swept.

- ``events`` older than ``events_days`` (by ``ts_ms``);
- ``alerts`` older than ``alerts_days`` (by ``received_ts``) and the raw
  payload blobs they point at, plus processed ``webhook_inbox`` rows;
- sent ``comms`` and ``comms_drafts`` older than ``comms_days``;
- ``incident_reviews`` drafted before ``reviews_days``, when it is set
  (ADR-0035), with their repeat checks and closed follow-up actions;
- ``slo_hours`` older than ``slo_days`` (ADR-0037);
- ``capacity_days`` older than ``capacity_days`` days (ADR-0038).

Each call runs in the caller's unit of work and returns row counts only.
"""

from __future__ import annotations

import sqlalchemy as sa

from sentinelwarden.adapters.db.tables import (
    alerts,
    blobs,
    capacity_days,
    comms,
    comms_drafts,
    events,
    incident_reviews,
    review_actions,
    review_repeat_checks,
    slo_hours,
    sync_journal_seen,
    webhook_inbox,
)
from sentinelwarden.adapters.db.uow import SqlUnitOfWork


class SqlRetention:
    def __init__(self, uow: SqlUnitOfWork) -> None:
        self._uow = uow

    def purge(  # noqa: PLR0913 — one cutoff per kind of record
        self,
        tenant_id: str,
        *,
        events_before_ms: int,
        alerts_before_ts: int,
        comms_before_ts: int,
        reviews_before_ts: int | None = None,
        slo_hours_before_ts: int | None = None,
        capacity_before_ts: int | None = None,
    ) -> dict[str, int]:
        conn = self._uow.connection
        old_alerts = sa.select(alerts.c.payload_ref).where(
            alerts.c.tenant_id == tenant_id, alerts.c.received_ts < alerts_before_ts
        )
        counts = {
            "events": conn.execute(
                sa.delete(events).where(
                    events.c.tenant_id == tenant_id, events.c.ts_ms < events_before_ms
                )
            ).rowcount,
            "blobs": conn.execute(
                sa.delete(blobs).where(
                    blobs.c.tenant_id == tenant_id, blobs.c.key.in_(old_alerts.scalar_subquery())
                )
            ).rowcount,
            "alerts": conn.execute(
                sa.delete(alerts).where(
                    alerts.c.tenant_id == tenant_id, alerts.c.received_ts < alerts_before_ts
                )
            ).rowcount,
            "webhook_inbox": conn.execute(
                sa.delete(webhook_inbox).where(
                    webhook_inbox.c.tenant_id == tenant_id,
                    webhook_inbox.c.processed_ts.is_not(None),
                    webhook_inbox.c.processed_ts < alerts_before_ts,
                )
            ).rowcount,
            "comms": conn.execute(
                sa.delete(comms).where(
                    comms.c.tenant_id == tenant_id,
                    comms.c.sent_at_ts.is_not(None),
                    comms.c.sent_at_ts < comms_before_ts,
                )
            ).rowcount,
            # BL-013's journal dedup ages out with the event log.
            "sync_journal_seen": conn.execute(
                sa.delete(sync_journal_seen).where(
                    sync_journal_seen.c.tenant_id == tenant_id,
                    sync_journal_seen.c.processed_ts < events_before_ms // 1000,
                )
            ).rowcount,
            "comms_drafts": conn.execute(
                sa.delete(comms_drafts).where(
                    comms_drafts.c.tenant_id == tenant_id,
                    comms_drafts.c.created_ts < comms_before_ts,
                )
            ).rowcount,
        }
        if reviews_before_ts is not None:
            counts["incident_reviews"] = conn.execute(
                sa.delete(incident_reviews).where(
                    incident_reviews.c.tenant_id == tenant_id,
                    incident_reviews.c.drafted_ts < reviews_before_ts,
                )
            ).rowcount
            counts["review_repeat_checks"] = conn.execute(
                sa.delete(review_repeat_checks).where(
                    review_repeat_checks.c.tenant_id == tenant_id,
                    review_repeat_checks.c.checked_ts < reviews_before_ts,
                )
            ).rowcount
            # An open action is still to do, however old: it stays.
            counts["review_actions"] = conn.execute(
                sa.delete(review_actions).where(
                    review_actions.c.tenant_id == tenant_id,
                    review_actions.c.state != "open",
                    review_actions.c.updated_ts < reviews_before_ts,
                )
            ).rowcount
        if slo_hours_before_ts is not None:
            counts["slo_hours"] = conn.execute(
                sa.delete(slo_hours).where(
                    slo_hours.c.tenant_id == tenant_id, slo_hours.c.hour_ts < slo_hours_before_ts
                )
            ).rowcount
        if capacity_before_ts is not None:
            counts["capacity_days"] = conn.execute(
                sa.delete(capacity_days).where(
                    capacity_days.c.tenant_id == tenant_id,
                    capacity_days.c.day < capacity_before_ts // 86_400,
                )
            ).rowcount
        return {k: int(v or 0) for k, v in counts.items()}


__all__ = ["SqlRetention"]
