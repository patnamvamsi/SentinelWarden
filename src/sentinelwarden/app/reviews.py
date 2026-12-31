"""Post-incident reviews: draft, edit, publish, export (ADR-0035, WP-401).

``draft_due`` is the worker job: it drafts a review for each case resolved in
the last ``DRAFT_WINDOW`` that has none for that resolution, except false
alarms and severities the config leaves out. It runs after the fact, in its
own transactions, so it can't delay or fail a resolution. A person can draft
one for any resolved case.

A version keeps the facts as they were when drafted, so it outlives the
events behind them. It covers one resolution (``resolved_ts``): when the case
reopens, the version is out of date, and resolving again drafts the next one,
with the person's text carried over. A published version never changes (a
database trigger refuses it); revising it makes the next version.

Every string, drafted or typed, goes through the secret and card detectors
before it is stored. Each draft, save, publish and revision is a ``review``
event on the case's trace. Nothing here proposes, sends or feeds triage.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from types import TracebackType
from typing import Any, Final, Literal, Protocol, Self

import sqlalchemy as sa

from sentinelwarden.app.case_record import CaseRecords
from sentinelwarden.app.review_facts import (
    ReviewText,
    State,
    build_facts,
    markdown,
    title,
)
from sentinelwarden.domain.audit_report import Redact, plain, redact_strings
from sentinelwarden.domain.errors import (
    AuthorizationDenied,
    ConcurrencyConflict,
    DomainValidationError,
    NotFound,
)
from sentinelwarden.domain.events import EventKind
from sentinelwarden.domain.ids import IdPrefix
from sentinelwarden.domain.model.event import Event
from sentinelwarden.domain.rbac import Permission, RoleGrant, can, service_role_scope
from sentinelwarden.domain.severity import Severity
from sentinelwarden.ports.clock import Clock
from sentinelwarden.ports.events import EventRepository, EventSink
from sentinelwarden.ports.idgen import IdGenerator

_LOG = logging.getLogger(__name__)

#: How far back the job drafts by itself: an upgrade or a long stop doesn't
#: fill the list with old cases.
DRAFT_WINDOW: Final = timedelta(days=7)
#: Drafts written per run of the job.
DRAFT_BATCH: Final = 20
_SYSTEM = "system"
_COLUMNS = (
    "r.id, r.case_id, r.version, r.state, r.resolved_ts, r.facts_json, r.text_json, "
    "r.revision, r.drafted_ts, r.edited_ts, r.published_ts, c.status AS case_status, "
    "c.resolved_ts AS case_resolved_ts, c.service AS case_service, c.trace_id"
)


class _UoW(Protocol):
    @property
    def connection(self) -> sa.Connection: ...

    def commit(self) -> None: ...

    def __enter__(self) -> Self: ...

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None: ...


class _Events(EventRepository, EventSink, Protocol):
    """The event log, read and written in the same unit of work."""


def allow_review(
    grants: Collection[RoleGrant], permission: Permission, service: str | None
) -> None:
    if not can(grants, permission, service_role_scope(service)):
        raise AuthorizationDenied(  # noqa: TRY003
            f"your role doesn't allow this for reviews of {service or 'unresolved'!r}",
            code="rbac",
        )


def review_event(  # noqa: PLR0913 — the event's fields
    ids: IdGenerator,
    clock: Clock,
    *,
    tenant_id: str,
    trace_id: str,
    actor: str,
    payload: Mapping[str, object],
) -> Event:
    """A ``review`` event on the case's trace; ``payload.action`` says what happened."""
    event_id = ids.new(IdPrefix.EVENT)
    return Event(
        id=event_id,
        tenant_id=tenant_id,
        trace_id=trace_id,
        span_id=f"review_{event_id}",
        parent_span_id=None,
        kind=EventKind.REVIEW,
        actor=actor[:64],
        payload={"v": 1, **payload},
        ts=clock.now(),
    )


@dataclass(frozen=True, slots=True)
class ReviewView:
    id: str
    case_id: str
    version: int
    state: State
    facts: Mapping[str, Any]
    text: ReviewText
    #: What a save must name: another person's save in between is refused.
    revision: int
    drafted_ts: int
    edited_ts: int | None
    published_ts: int | None
    #: The case reopened (or was resolved again) after this version was drafted.
    outdated: bool
    #: The newest version of the case's review: the only one a person can change.
    latest: bool
    scope: str | None
    trace_id: str

    @property
    def title(self) -> str:
        return title(self.facts)

    def markdown(self, more: Sequence[tuple[str, Sequence[str]]] = ()) -> str:
        """``more``: sections kept outside the version (its follow-up)."""
        return markdown(
            self.facts,
            self.text,
            version=self.version,
            state=self.state,
            outdated=self.outdated,
            more=more,
        )


class ReviewService:
    def __init__(  # noqa: PLR0913 — the ports, and which severities are drafted
        self,
        *,
        uow: _UoW,
        events: _Events,
        redact: Redact,
        clock: Clock,
        ids: IdGenerator,
        tenant_id: str,
        severities: Collection[Severity] = tuple(Severity),
    ) -> None:
        self._uow = uow
        self._events = events
        self._records = CaseRecords(uow=uow, events=events, tenant_id=tenant_id)
        self._redact = redact
        self._clock = clock
        self._ids = ids
        self._tenant = tenant_id
        self._severities = frozenset(severities)

    # -- drafting -------------------------------------------------------------------------

    def draft_due(self) -> int:
        """Draft what's due, oldest first; how many. One bad case doesn't stop the rest."""
        drafted = 0
        for case_id in self._due():
            if drafted >= DRAFT_BATCH:
                break
            try:
                with self._uow:
                    self._draft(case_id, actor=_SYSTEM)
                    self._uow.commit()
            except Exception:  # noqa: BLE001 — logged; the next run tries it again
                _LOG.exception("review not drafted for case %s", case_id)
                continue
            drafted += 1
        return drafted

    def _due(self) -> list[str]:
        since = int((self._clock.now() - DRAFT_WINDOW).timestamp())
        with self._uow:
            rows = self._uow.connection.execute(
                sa.text(
                    "SELECT c.id, c.severity, (SELECT f.payload FROM feedback f WHERE "
                    "f.tenant_id = c.tenant_id AND f.case_id = c.id AND f.kind = 'outcome' "
                    "ORDER BY f.ts DESC, f.id DESC LIMIT 1) AS outcome FROM cases c "
                    "WHERE c.tenant_id = :t AND c.status = 'resolved' AND c.resolved_ts >= :since "
                    "AND NOT EXISTS (SELECT 1 FROM incident_reviews r WHERE "
                    "r.tenant_id = c.tenant_id AND r.case_id = c.id "
                    "AND r.resolved_ts = c.resolved_ts) ORDER BY c.resolved_ts, c.id"
                ),
                {"t": self._tenant, "since": since},
            ).all()
        due = []
        for case_id, severity, payload in rows:
            outcome = json.loads(str(payload)) if payload else {}
            if outcome.get("false_alarm"):
                continue
            was = outcome.get("severity") or severity
            # A severity nobody recorded is drafted: it may be one of those asked for.
            if was is None or Severity(str(was)) in self._severities:
                due.append(str(case_id))
        return due

    def draft(self, case_id: str, *, actor: str, grants: Collection[RoleGrant]) -> str:
        """A person asks for a review of a resolved case; the review's id."""
        with self._uow:
            case = self._case(case_id)
            allow_review(grants, Permission.EDIT_REVIEW, case.service)
            if case.status != "resolved":
                raise DomainValidationError(  # noqa: TRY003
                    "a review is drafted once the case is resolved"
                )
            review_id = self._draft(case_id, actor=actor)
            self._uow.commit()
        return review_id

    def _draft(self, case_id: str, *, actor: str) -> str:
        """The current resolution's review: the one there is, or the next version."""
        now = self._case(case_id)
        last = self._latest(case_id)
        if last is not None and last.resolved_ts == now.resolved_ts:
            return str(last.id)
        found = self._records.collect(case_id)
        if found.case is None:
            raise NotFound(f"case not found: {case_id!r}")  # noqa: TRY003
        related = [
            str(r)
            for r in self._uow.connection.execute(
                sa.text(
                    "SELECT o.id FROM cases o JOIN cases c ON c.group_id = o.group_id "
                    "WHERE c.id = :c AND c.tenant_id = :t AND o.tenant_id = :t AND o.id <> :c "
                    "ORDER BY o.opened_ts, o.id"
                ),
                {"c": case_id, "t": self._tenant},
            ).scalars()
        ]
        facts = build_facts(
            case=found.case,
            decision=found.decision,
            rca=found.rca,
            proposals=found.proposals,
            outcomes=found.outcomes,
            events=found.events,
            related=related,
        )
        return self._insert(
            case_id=case_id,
            version=1 if last is None else int(last.version) + 1,
            resolved_ts=int(now.resolved_ts),
            facts_json=self._clean(facts),
            text_json=self._clean(ReviewText().as_dict()) if last is None else str(last.text_json),
            trace_id=str(now.trace_id),
            actor=actor,
            action="drafted",
        )

    def _insert(  # noqa: PLR0913 — one row's columns
        self,
        *,
        case_id: str,
        version: int,
        resolved_ts: int,
        facts_json: str,
        text_json: str,
        trace_id: str,
        actor: str,
        action: Literal["drafted", "revised"],
    ) -> str:
        """Insert a draft; the row another process just wrote for this version, if one did."""
        review_id = self._ids.new(IdPrefix.REVIEW)
        added = self._uow.connection.execute(
            sa.text(
                "INSERT INTO incident_reviews (id, tenant_id, case_id, version, state, "
                "resolved_ts, facts_json, text_json, revision, drafted_ts) VALUES (:id, :t, :c, "
                ":v, 'draft', :r, :f, :x, 0, :now) "
                "ON CONFLICT (tenant_id, case_id, version) DO NOTHING"
            ),
            {
                "id": review_id,
                "t": self._tenant,
                "c": case_id,
                "v": version,
                "r": resolved_ts,
                "f": facts_json,
                "x": text_json,
                "now": self._now(),
            },
        )
        if not added.rowcount:
            other = self._latest(case_id)
            if other is None:
                raise ConcurrencyConflict("the review changed: reload the page")  # noqa: TRY003
            return str(other.id)
        self._emit(trace_id, actor, action, review_id, case_id, version)
        return review_id

    # -- a person's changes -----------------------------------------------------------------

    def save(
        self,
        review_id: str,
        text: ReviewText,
        *,
        revision: int,
        actor: str,
        grants: Collection[RoleGrant],
    ) -> None:
        with self._uow:
            view = self._open(review_id, Permission.EDIT_REVIEW, grants)
            self._write(view, text, revision, actor, publish=False)
            self._emit(view.trace_id, actor, "edited", view.id, view.case_id, view.version)
            self._uow.commit()

    def publish(
        self,
        review_id: str,
        text: ReviewText,
        *,
        revision: int,
        actor: str,
        grants: Collection[RoleGrant],
    ) -> None:
        """Save ``text`` and publish it: both questions need an answer."""
        with self._uow:
            view = self._open(review_id, Permission.PUBLISH_REVIEW, grants)
            missing = text.unanswered()
            if missing:
                raise DomainValidationError(  # noqa: TRY003
                    f'answer before publishing: {" and ".join(missing)}. "None" is an answer.'
                )
            if view.outdated:
                raise ConcurrencyConflict(  # noqa: TRY003
                    "the case was reopened after this review was drafted, so it is out of date"
                )
            self._write(view, text, revision, actor, publish=True)
            self._emit(view.trace_id, actor, "published", view.id, view.case_id, view.version)
            self._uow.commit()

    def revise(self, review_id: str, *, actor: str, grants: Collection[RoleGrant]) -> str:
        """A new draft from a published version, with its facts and text; the draft's id."""
        with self._uow:
            row = self._row(review_id)
            view = self._view(row)
            allow_review(grants, Permission.EDIT_REVIEW, row.case_service)
            if view.state != "published" or not view.latest:
                raise ConcurrencyConflict(  # noqa: TRY003
                    "only the newest version can be revised, once it is published"
                )
            new_id = self._insert(
                case_id=view.case_id,
                version=view.version + 1,
                resolved_ts=int(row.resolved_ts),
                facts_json=str(row.facts_json),
                text_json=str(row.text_json),
                trace_id=view.trace_id,
                actor=actor,
                action="revised",
            )
            self._uow.commit()
        return new_id

    def _open(
        self, review_id: str, permission: Permission, grants: Collection[RoleGrant]
    ) -> ReviewView:
        row = self._row(review_id)
        allow_review(grants, permission, row.case_service)
        view = self._view(row)
        if view.state == "published":
            raise ConcurrencyConflict(  # noqa: TRY003
                "a published review never changes: revise it to make the next version"
            )
        if not view.latest:
            raise ConcurrencyConflict("a newer version of this review exists")  # noqa: TRY003
        return view

    def _write(
        self, view: ReviewView, text: ReviewText, revision: int, actor: str, *, publish: bool
    ) -> None:
        now = self._now()
        saved = self._uow.connection.execute(
            sa.text(
                "UPDATE incident_reviews SET text_json = :x, revision = revision + 1, "
                "edited_by = :by, edited_ts = :now, state = :state, published_by = :pby, "
                "published_ts = :pts WHERE id = :id AND tenant_id = :t AND state = 'draft' "
                "AND revision = :rev"
            ),
            {
                "x": self._clean(text.as_dict()),
                "by": actor,
                "now": now,
                "state": "published" if publish else "draft",
                "pby": actor if publish else None,
                "pts": now if publish else None,
                "id": view.id,
                "t": self._tenant,
                "rev": revision,
            },
        )
        if saved.rowcount != 1:
            raise ConcurrencyConflict(  # noqa: TRY003
                "someone else saved this review since you opened it: reload it, "
                "then add your changes"
            )

    # -- reading ----------------------------------------------------------------------------

    def view(self, review_id: str) -> ReviewView:
        with self._uow:
            return self._view(self._row(review_id))

    def find(self, ref: str, version: int | None = None) -> ReviewView:
        """A review by its id, or a case's newest version (or ``version``)."""
        with self._uow:
            row = self._uow.connection.execute(
                sa.text(
                    f"SELECT {_COLUMNS} FROM incident_reviews r JOIN cases c "  # noqa: S608  # nosec B608 — constant
                    "ON c.id = r.case_id AND c.tenant_id = r.tenant_id WHERE r.tenant_id = :t "
                    "AND (r.id = :ref OR (r.case_id = :ref AND (:any = 1 OR r.version = :v))) "
                    "ORDER BY r.version DESC LIMIT 1"
                ),
                {"t": self._tenant, "ref": ref, "any": int(version is None), "v": version or 0},
            ).first()
            if row is None:
                raise NotFound(f"no review for {ref!r}")  # noqa: TRY003
            return self._view(row)

    def for_case(self, case_id: str) -> ReviewView | None:
        """The newest version of the case's review, if it has one."""
        try:
            return self.find(case_id)
        except NotFound:
            return None

    def versions(self, case_id: str) -> list[tuple[int, str, str]]:
        """Every version of a case's review, newest first: number, id and state."""
        with self._uow:
            rows = self._uow.connection.execute(
                sa.text(
                    "SELECT version, id, state FROM incident_reviews "
                    "WHERE tenant_id = :t AND case_id = :c ORDER BY version DESC"
                ),
                {"t": self._tenant, "c": case_id},
            ).all()
        return [(int(v), str(i), str(s)) for v, i, s in rows]

    def recent(self, *, state: str | None = None, limit: int = 200) -> list[ReviewView]:
        """Each case's newest version, newest first."""
        with self._uow:
            rows = self._uow.connection.execute(
                sa.text(
                    f"SELECT {_COLUMNS} FROM incident_reviews r JOIN cases c "  # noqa: S608  # nosec B608 — constant
                    "ON c.id = r.case_id AND c.tenant_id = r.tenant_id WHERE r.tenant_id = :t "
                    "AND (:state = '' OR r.state = :state) AND NOT EXISTS (SELECT 1 FROM "
                    "incident_reviews n WHERE n.tenant_id = r.tenant_id "
                    "AND n.case_id = r.case_id AND n.version > r.version) "
                    "ORDER BY r.drafted_ts DESC, r.id DESC LIMIT :n"
                ),
                {"t": self._tenant, "state": state or "", "n": limit},
            ).all()
            return [self._view(r) for r in rows]

    def counts(self) -> dict[str, int]:
        """Cases with a review, how many were ever published, and how many never were."""
        with self._uow:
            row = self._uow.connection.execute(
                sa.text(
                    "SELECT COUNT(DISTINCT case_id), COUNT(DISTINCT CASE WHEN state = 'published' "
                    "THEN case_id END) FROM incident_reviews WHERE tenant_id = :t"
                ),
                {"t": self._tenant},
            ).one()
        cases, published = int(row[0]), int(row[1])
        return {"cases": cases, "published": published, "never_published": cases - published}

    # -- rows ---------------------------------------------------------------------------------

    def _case(self, case_id: str) -> Any:  # noqa: ANN401 — a database row
        row = self._uow.connection.execute(
            sa.text(
                "SELECT status, service, resolved_ts, trace_id FROM cases "
                "WHERE id = :c AND tenant_id = :t"
            ),
            {"c": case_id, "t": self._tenant},
        ).first()
        if row is None:
            raise NotFound(f"case not found: {case_id!r}")  # noqa: TRY003
        return row

    def _latest(self, case_id: str) -> Any:  # noqa: ANN401 — a database row, or None
        return self._uow.connection.execute(
            sa.text(
                "SELECT id, version, resolved_ts, text_json FROM incident_reviews "
                "WHERE tenant_id = :t AND case_id = :c ORDER BY version DESC LIMIT 1"
            ),
            {"t": self._tenant, "c": case_id},
        ).first()

    def _row(self, review_id: str) -> Any:  # noqa: ANN401 — a database row
        row = self._uow.connection.execute(
            sa.text(
                f"SELECT {_COLUMNS} FROM incident_reviews r JOIN cases c "  # noqa: S608  # nosec B608 — constant
                "ON c.id = r.case_id AND c.tenant_id = r.tenant_id "
                "WHERE r.id = :id AND r.tenant_id = :t"
            ),
            {"id": review_id, "t": self._tenant},
        ).first()
        if row is None:
            raise NotFound(f"review not found: {review_id!r}")  # noqa: TRY003
        return row

    def _view(self, row: Any) -> ReviewView:  # noqa: ANN401 — a database row
        last = self._latest(str(row.case_id))
        text = json.loads(str(row.text_json))
        return ReviewView(
            id=str(row.id),
            case_id=str(row.case_id),
            version=int(row.version),
            state="published" if row.state == "published" else "draft",
            facts=json.loads(str(row.facts_json)),
            text=ReviewText(text.get("answers", {}), text.get("notes", {})),
            revision=int(row.revision),
            drafted_ts=int(row.drafted_ts),
            edited_ts=row.edited_ts,
            published_ts=row.published_ts,
            outdated=row.case_status != "resolved" or row.case_resolved_ts != row.resolved_ts,
            latest=last is not None and str(last.id) == str(row.id),
            scope=service_role_scope(row.case_service),
            trace_id=str(row.trace_id),
        )

    # -- helpers ------------------------------------------------------------------------------

    def _clean(self, value: Mapping[str, Any]) -> str:
        return json.dumps(redact_strings(plain(value), self._redact, {}), sort_keys=True)

    def _now(self) -> int:
        return int(self._clock.now().timestamp())

    def _emit(  # noqa: PLR0913, PLR0917 — the event's fields
        self,
        trace_id: str,
        actor: str,
        action: Literal["drafted", "edited", "published", "revised"],
        review_id: str,
        case_id: str,
        version: int,
    ) -> None:
        self._events.append(
            review_event(
                self._ids,
                self._clock,
                tenant_id=self._tenant,
                trace_id=trace_id,
                actor=actor,
                payload={
                    "action": action,
                    "review_id": review_id,
                    "case_id": case_id,
                    "version": version,
                },
            )
        )


__all__ = [
    "DRAFT_BATCH",
    "DRAFT_WINDOW",
    "ReviewService",
    "ReviewView",
    "allow_review",
    "review_event",
]
