"""Resilience drills: a person causes a failure, the product times it (ADR-0040, WP-441).

:meth:`Drills.start` only starts a clock and :meth:`Drills.stop` only stops it.
The instance never causes, stops or repairs a failure, and it treats the alerts
that follow like any others: the drill tests the real path. The score is read
from the case each time, so it follows the outcome a person records.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from types import TracebackType
from typing import Final, Literal, Protocol, Self

import sqlalchemy as sa

from sentinelwarden.app.onboarding_audit import OnboardingAudit
from sentinelwarden.app.review_facts import duration
from sentinelwarden.domain.drills import (
    DEFAULT_LIMIT_MIN,
    MAX_LIMIT_MIN,
    MIN_LIMIT_MIN,
    Drill,
    DrillCase,
    Score,
    State,
    score,
)
from sentinelwarden.domain.errors import (
    AuthorizationDenied,
    ConcurrencyConflict,
    DomainValidationError,
    NotFound,
)
from sentinelwarden.domain.ids import IdPrefix
from sentinelwarden.domain.rbac import Permission, RoleGrant, can, service_role_scope
from sentinelwarden.ports.clock import Clock
from sentinelwarden.ports.idgen import IdGenerator

#: How many drills the page lists.
LISTED: Final = 50
_ROWS = (
    "SELECT id, service, label, limit_s, state, started_ts, ended_ts, started_by "
    "FROM drills WHERE tenant_id = :t"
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


@dataclass(frozen=True, slots=True)
class DrillView:
    drill: Drill
    score: Score
    started_by: str
    #: Cases other services opened meanwhile: ``(case id, service)``.
    others: tuple[tuple[str, str], ...]


class Drills:
    def __init__(  # noqa: PLR0913 — the standard ports, the services and their labels
        self,
        *,
        uow: _UoW,
        audit: OnboardingAudit,
        clock: Clock,
        ids: IdGenerator,
        tenant_id: str,
        services: Callable[[], Sequence[str]],
        labels: Callable[[str | None], list[str]],
    ) -> None:
        """``services``: the catalog's. ``labels``: what triage can call a service's failure."""
        self._uow = uow
        self._audit = audit
        self._clock = clock
        self._ids = ids
        self._tenant = tenant_id
        self._services = services
        self._labels = labels

    # -- a person's clock ---------------------------------------------------------------------

    def start(
        self,
        service: str,
        label: str,
        *,
        actor: str,
        grants: Collection[RoleGrant],
        limit_min: int = DEFAULT_LIMIT_MIN,
    ) -> str:
        """Someone is about to cause this failure: start timing."""
        _allow(service, grants)
        if service not in self._services():
            raise DomainValidationError(f"{service!r} isn't a catalog service")  # noqa: TRY003
        if label not in self._labels(service):
            raise DomainValidationError(f"{label!r} isn't a label of {service}")  # noqa: TRY003
        if not MIN_LIMIT_MIN <= limit_min <= MAX_LIMIT_MIN:
            raise DomainValidationError(  # noqa: TRY003
                f"give it {MIN_LIMIT_MIN} to {MAX_LIMIT_MIN} minutes to be noticed"
            )
        drill_id = self._ids.new(IdPrefix.DRILL)
        with self._uow:
            conn = self._uow.connection
            open_case = conn.execute(
                sa.text(
                    "SELECT id FROM cases WHERE tenant_id = :t AND service = :s "
                    "AND status <> 'resolved' ORDER BY opened_ts LIMIT 1"
                ),
                {"t": self._tenant, "s": service},
            ).scalar()
            if open_case is not None:  # a new alert could join it, and no case would open
                raise DomainValidationError(  # noqa: TRY003
                    f"{service} still has an open case ({open_case}): resolve it first"
                )
            added = conn.execute(
                sa.text(
                    "INSERT INTO drills (id, tenant_id, service, label, limit_s, state, "
                    "started_ts, started_by) VALUES (:id, :t, :s, :l, :limit, 'running', :now, "
                    ":by) ON CONFLICT DO NOTHING"
                ),
                {
                    "id": drill_id,
                    "t": self._tenant,
                    "s": service,
                    "l": label,
                    "limit": limit_min * 60,
                    "now": self._now(),
                    "by": actor,
                },
            ).rowcount
            if added != 1:
                raise DomainValidationError(  # noqa: TRY003
                    f"a drill is already running on {service}: end that one first"
                )
            self._record("started", actor, drill_id, service, label)
            self._uow.commit()
        return drill_id

    def stop(self, drill_id: str, *, actor: str, grants: Collection[RoleGrant]) -> None:
        """The failure is over: whoever caused it has put things right."""
        self._end(drill_id, "ended", actor, grants)

    def cancel(self, drill_id: str, *, actor: str, grants: Collection[RoleGrant]) -> None:
        """Nothing was caused after all: it counts for nothing."""
        self._end(drill_id, "cancelled", actor, grants)

    def _end(
        self,
        drill_id: str,
        state: Literal["ended", "cancelled"],
        actor: str,
        grants: Collection[RoleGrant],
    ) -> None:
        with self._uow:
            conn = self._uow.connection
            row = conn.execute(
                sa.text(f"{_ROWS} AND id = :id"), {"t": self._tenant, "id": drill_id}
            ).first()
            if row is None:
                raise NotFound(f"drill not found: {drill_id!r}")  # noqa: TRY003
            drill = _drill(row)
            _allow(drill.service, grants)
            moved = conn.execute(
                sa.text(
                    "UPDATE drills SET state = :s, ended_ts = :now, ended_by = :by "
                    "WHERE id = :id AND tenant_id = :t AND state = 'running'"
                ),
                {"s": state, "now": self._now(), "by": actor, "id": drill_id, "t": self._tenant},
            ).rowcount
            if moved != 1:
                raise ConcurrencyConflict("this drill has already ended")  # noqa: TRY003
            self._record(state, actor, drill_id, drill.service, drill.label)
            self._uow.commit()

    # -- reading ------------------------------------------------------------------------------

    def recent(self) -> list[DrillView]:
        """The running drills first, then the newest."""
        with self._uow:
            rows = self._uow.connection.execute(
                sa.text(
                    f"{_ROWS} ORDER BY CASE WHEN state = 'running' THEN 0 ELSE 1 END, "
                    f"started_ts DESC, id DESC LIMIT {LISTED}"
                ),
                {"t": self._tenant},
            ).all()
            return [self._view(_drill(r), str(r.started_by)) for r in rows]

    def never(self) -> list[str]:
        """The catalog services no drill has ever ended on."""
        with self._uow:
            done = self._uow.connection.execute(
                sa.text(
                    "SELECT DISTINCT service FROM drills WHERE tenant_id = :t AND state = 'ended'"
                ),
                {"t": self._tenant},
            ).scalars()
            tried = {str(s) for s in done}
        return sorted(s for s in self._services() if s not in tried)

    def covers_case(self, case_id: str) -> bool:
        """Whether a case opened during a drill on its service, so its outcome form can say so."""
        with self._uow:
            conn = self._uow.connection
            case = conn.execute(
                sa.text("SELECT service, opened_ts FROM cases WHERE tenant_id = :t AND id = :id"),
                {"t": self._tenant, "id": case_id},
            ).first()
            if case is None or case.service is None:
                return False
            rows = conn.execute(
                sa.text(f"{_ROWS} AND service = :s AND started_ts <= :at"),
                {"t": self._tenant, "s": case.service, "at": case.opened_ts},
            ).all()
        return any(_drill(r).covers(case.service, case.opened_ts) for r in rows)

    def options(self, grants: Collection[RoleGrant]) -> list[tuple[str, list[str]]]:
        """The services this person may start a drill on, each with its labels."""
        return [
            (s, self._labels(s))
            for s in sorted(self._services())
            if can(grants, Permission.RECORD_OUTCOME, service_role_scope(s))
        ]

    def _view(self, drill: Drill, started_by: str) -> DrillView:
        rows = self._uow.connection.execute(
            sa.text(
                "SELECT c.id, c.service, c.opened_ts, c.status, c.classification, "
                "c.decision_json, (SELECT f.payload FROM feedback f WHERE f.tenant_id = :t "
                "AND f.case_id = c.id AND f.kind = 'outcome' ORDER BY f.ts DESC, f.id DESC "
                "LIMIT 1) AS outcome FROM cases c WHERE c.tenant_id = :t "
                "AND c.opened_ts >= :start AND c.opened_ts <= :end ORDER BY c.opened_ts, c.id"
            ),
            {"t": self._tenant, "start": drill.started_ts, "end": drill.until_ts},
        ).all()
        mine = [_case(r) for r in rows if r.service == drill.service]
        others = [
            (str(r.id), str(r.service)) for r in rows if r.service not in (None, drill.service)
        ]
        return DrillView(
            drill=drill,
            score=score(drill, mine, now=self._now(), spell=duration),
            started_by=started_by,
            others=() if drill.state == "cancelled" else tuple(others),
        )

    def _record(
        self, what: Literal["started", "ended", "cancelled"], actor: str, drill: str, service: str,
        label: str,
    ) -> None:  # fmt: skip
        self._audit.record(
            "drill",
            actor=actor,
            detail={"drill": drill, "what": what, "service": service, "label": label},
        )

    def _now(self) -> int:
        return int(self._clock.now().timestamp())


def _allow(service: str, grants: Collection[RoleGrant]) -> None:
    if not can(grants, Permission.RECORD_OUTCOME, service_role_scope(service)):
        raise AuthorizationDenied(  # noqa: TRY003
            f"your role doesn't allow running drills on {service!r}", code="rbac"
        )


def _drill(row: sa.Row[tuple[object, ...]]) -> Drill:
    state: State = row.state
    return Drill(
        id=str(row.id),
        service=str(row.service),
        label=str(row.label),
        limit_s=int(row.limit_s),
        state=state,
        started_ts=int(row.started_ts),
        ended_ts=row.ended_ts,
    )


def _case(row: sa.Row[tuple[object, ...]]) -> DrillCase:
    decision = json.loads(row.decision_json) if row.decision_json else {}
    outcome = json.loads(row.outcome) if row.outcome else {}
    cause = outcome.get("cause")
    return DrillCase(
        id=str(row.id),
        opened_ts=int(row.opened_ts),
        label=row.classification or decision.get("classification"),
        triaged=bool(decision),
        resolved=row.status == "resolved",
        recorded=outcome.get("source") == "case",
        cause=cause if cause in ("right", "wrong") else None,
        marked_drill=bool(outcome.get("drill")),
    )


__all__ = ["DrillView", "Drills"]
