"""Reliability targets: measured, set by a person, and their budgets kept (ADR-0037, WP-411).

**Measured.** Once a day the instance reads what each service achieved over
as much of the last 28 days as Prometheus still has, and proposes a target
the history met. A proposal changes nothing by itself.

**Set.** An administrator enables an SLO with a target. Changing the target
later recalculates the budget from the stored hours.

**Kept.** Each past hour of an enabled SLO is stored once, so the budget
outlives Prometheus's own history. After downtime the missing hours are read
for as long as Prometheus still has them; those it has forgotten are stored
as unknown. An hour that can't be read (Prometheus unreachable) isn't stored,
and is tried again on the next run.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from types import TracebackType
from typing import Any, Final, Literal, Protocol, Self, cast

import sqlalchemy as sa

from sentinelwarden.app.onboarding_audit import OnboardingAudit
from sentinelwarden.domain.errors import DomainValidationError, ExternalServiceError, NotFound
from sentinelwarden.domain.ids import IdPrefix
from sentinelwarden.domain.signal_detectors import SignalDetector, is_label_value
from sentinelwarden.domain.slo import (
    BURN_LEVELS,
    CONTAINERS_SEEN,
    HOUR_S,
    MEASURES,
    MINUTE_S,
    SERVICES_QUERY,
    WINDOW_S,
    Budget,
    BurnAlert,
    Hour,
    Measure,
    bad_periods,
    bad_since_query,
    budget,
    burn_alerts,
    burn_id,
    classify,
    hours,
    parse_target,
    percent,
    propose,
    value_query,
)
from sentinelwarden.ports.clock import Clock
from sentinelwarden.ports.idgen import IdGenerator
from sentinelwarden.ports.signals import MinuteReader

State = Literal["proposed", "enabled", "off"]
MEASURE_EVERY_S: Final = 86_400
#: How long after an hour ends it is read, so its last scrapes are in.
SETTLE_S: Final = 120
#: A case opens after the failure it is about: this much later still matches it.
CASE_LAG_S: Final = 15 * 60
MAX_PERIODS: Final = 50
_SLOS = (
    "SELECT id, service, measure, state, target_bp, proposed_bp, reason, good, bad, unknown, "
    "since_ts, measured_ts, decided_by, decided_ts FROM slos WHERE tenant_id = :t"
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
class Slo:
    id: str
    service: str
    measure: Measure
    state: State
    target_bp: int | None
    proposed_bp: int | None
    #: Why no target is proposed; empty when one is.
    reason: str
    #: What the last daily measurement found, in minutes.
    good: int
    bad: int
    unknown: int
    #: The first minute the signal was ever seen.
    since_ts: int
    measured_ts: int
    decided_by: str | None
    decided_ts: int | None

    @property
    def target(self) -> str | None:
        return percent(self.target_bp) if self.target_bp is not None else None

    @property
    def proposed(self) -> str | None:
        return percent(self.proposed_bp) if self.proposed_bp is not None else None

    @property
    def achieved(self) -> str | None:
        known = self.good + self.bad
        return percent(self.good * 10_000 // known) if known else None

    @property
    def measured_days(self) -> float:
        return (self.good + self.bad) / 1440


@dataclass(frozen=True, slots=True)
class SloView:
    slo: Slo
    #: ``None`` until an hour has been stored.
    budget: Budget | None
    #: The end of the last stored hour.
    as_of: int | None


@dataclass(frozen=True, slots=True)
class OpenCase:
    id: str
    severity: str | None


@dataclass(frozen=True, slots=True)
class BadPeriod:
    start: int
    end: int
    #: Cases open on the service at the time: not a claim that they caused it.
    cases: tuple[OpenCase, ...]

    @property
    def minutes(self) -> int:
        return (self.end - self.start) // MINUTE_S


class SloService:
    def __init__(  # noqa: PLR0913 — the standard ports, plus the two readers
        self,
        *,
        uow: _UoW,
        audit: OnboardingAudit,
        clock: Clock,
        ids: IdGenerator,
        tenant_id: str,
        reader: Callable[[], MinuteReader] | None = None,
        components: Callable[[], Collection[str]] = tuple,
    ) -> None:
        """``components``: what onboarding found. When it lists any, only those (and
        whatever is probed on purpose) are measured, not every container on the host."""
        self._uow = uow
        self._audit = audit
        self._clock = clock
        self._ids = ids
        self._tenant = tenant_id
        self._reader = reader
        self._components = components

    # -- measuring ---------------------------------------------------------------------------

    def run_once(self) -> int:
        """The worker's job: store the hours that ended, and measure once a day."""
        stored = self.collect()
        with self._uow:
            last = self._uow.connection.execute(
                sa.text("SELECT MAX(measured_ts) FROM slos WHERE tenant_id = :t"),
                {"t": self._tenant},
            ).scalar()
        if last is None or self._now() - int(last) >= MEASURE_EVERY_S:
            return stored + self.measure()
        return stored

    def measure(self) -> int:
        """Read what every service achieved, and refresh the proposals. Decisions are kept."""
        reader = self._read()
        now = self._now()
        end = now // MINUTE_S * MINUTE_S
        start = end - WINDOW_S
        found: dict[Measure, set[str]] = {
            m: {s for s in reader.services(SERVICES_QUERY[m]) if is_label_value(s)}
            for m in MEASURES
        }
        known = set(self._components())
        if known:
            found["running"] &= known
        existing = {(s.service, s.measure): s for s in self._all()}
        enabled = {k for k, s in existing.items() if s.state == "enabled"}
        # A probe says more than a running container, so only one of the two is offered.
        found["running"] -= found["availability"]
        collector = reader.minutes(CONTAINERS_SEEN, start=start, end=end)
        rows: list[dict[str, object]] = []
        for measure in MEASURES:
            for service in sorted(found[measure]):
                if (service, measure) in enabled:
                    continue  # its stored hours say more
                values = reader.minutes(value_query(measure, service), start=start, end=end)
                first = next((i for i, v in enumerate(values) if v is not None), None)
                if first is None:
                    continue
                # Before it first appeared there was nothing to be up.
                result = propose(classify(measure, values[first:], collector[first:]))
                rows.append(
                    {
                        "s": service,
                        "m": measure,
                        "bp": result.target_bp,
                        "why": result.reason,
                        "g": result.good,
                        "b": result.bad,
                        "u": result.unknown,
                        "since": start + first * MINUTE_S,
                    }
                )
        with self._uow:
            conn = self._uow.connection
            for row in rows:
                before = existing.get((str(row["s"]), cast(Measure, row["m"])))
                given = row | {"t": self._tenant, "now": now}
                if before is None:
                    conn.execute(
                        sa.text(
                            "INSERT INTO slos (id, tenant_id, service, measure, state, "
                            "proposed_bp, reason, good, bad, unknown, since_ts, measured_ts) "
                            "VALUES (:id, :t, :s, :m, 'proposed', :bp, :why, :g, :b, :u, "
                            ":since, :now)"
                        ),
                        given | {"id": self._ids.new(IdPrefix.SLO)},
                    )
                else:
                    conn.execute(
                        sa.text(
                            "UPDATE slos SET proposed_bp = :bp, reason = :why, good = :g, "
                            "bad = :b, unknown = :u, measured_ts = :now "
                            "WHERE id = :id AND tenant_id = :t AND state <> 'enabled'"
                        ),
                        given | {"id": before.id},
                    )
            measured = {(r["s"], r["m"]) for r in rows}
            for key, slo in existing.items():
                if slo.state == "proposed" and key not in measured:
                    conn.execute(
                        sa.text(
                            "DELETE FROM slos WHERE id = :id AND tenant_id = :t "
                            "AND state = 'proposed'"
                        ),
                        {"id": slo.id, "t": self._tenant},
                    )
            # The day starts again, also when every SLO is enabled.
            conn.execute(
                sa.text("UPDATE slos SET measured_ts = :now WHERE tenant_id = :t"),
                {"now": now, "t": self._tenant},
            )
            self._uow.commit()
        return len(rows)

    def collect(self) -> int:
        """Store every whole hour that ended and isn't stored yet, for each enabled SLO."""
        end = (self._now() - SETTLE_S) // HOUR_S * HOUR_S
        due: list[tuple[Slo, int]] = []
        with self._uow:
            last = {
                str(r.slo_id): int(r.last)
                for r in self._uow.connection.execute(
                    sa.text(
                        "SELECT slo_id, MAX(hour_ts) AS last FROM slo_hours "
                        "WHERE tenant_id = :t GROUP BY slo_id"
                    ),
                    {"t": self._tenant},
                )
            }
        for slo in self._all():
            if slo.state != "enabled":
                continue
            first = -(-slo.since_ts // HOUR_S) * HOUR_S  # the first whole hour it was seen
            start = max(last.get(slo.id, first - HOUR_S) + HOUR_S, end - WINDOW_S)
            if start < end:
                due.append((slo, start))
        if not due:
            return 0
        reader = self._read()
        stored = 0
        failed: ExternalServiceError | None = None
        for slo, start in due:
            try:
                values = reader.minutes(value_query(slo.measure, slo.service), start=start, end=end)
                collector = (
                    reader.minutes(CONTAINERS_SEEN, start=start, end=end)
                    if slo.measure == "running"
                    else values
                )
            except ExternalServiceError as exc:  # the others may still be readable
                failed = exc
                continue
            stored += self._store(slo, hours(start, classify(slo.measure, values, collector)))
        if failed is not None and not stored:
            raise failed
        return stored

    def _store(self, slo: Slo, found: Sequence[Hour]) -> int:
        with self._uow:
            for hour in found:
                self._uow.connection.execute(
                    sa.text(
                        "INSERT INTO slo_hours (tenant_id, slo_id, hour_ts, good, unknown, "
                        "bad_minutes) VALUES (:t, :id, :h, :g, :u, :b) "
                        "ON CONFLICT (tenant_id, slo_id, hour_ts) DO NOTHING"
                    ),
                    {
                        "t": self._tenant,
                        "id": slo.id,
                        "h": hour.start,
                        "g": hour.good,
                        "u": hour.unknown,
                        "b": json.dumps(list(hour.bad_minutes)),
                    },
                )
            self._uow.commit()
        return len(found)

    # -- a person's decision -----------------------------------------------------------------

    def enable(self, slo_id: str, target: str, *, actor: str) -> None:
        """Enable it with ``target`` (a percentage), or change the target it has."""
        self._decide(slo_id, "enabled", parse_target(target), actor)

    def turn_off(self, slo_id: str, *, actor: str) -> None:
        """Stop counting. Its stored hours and its target stay."""
        self._decide(slo_id, "off", None, actor)

    def _decide(self, slo_id: str, state: State, target_bp: int | None, actor: str) -> None:
        with self._uow:
            slo = self._one(slo_id)
            if state == "off" and slo.state != "enabled":
                raise DomainValidationError("it isn't enabled")  # noqa: TRY003
            self._uow.connection.execute(
                sa.text(
                    "UPDATE slos SET state = :s, target_bp = COALESCE(:bp, target_bp), "
                    "decided_by = :by, decided_ts = :now WHERE id = :id AND tenant_id = :t"
                ),
                {
                    "s": state,
                    "bp": target_bp,
                    "by": actor,
                    "now": self._now(),
                    "id": slo_id,
                    "t": self._tenant,
                },
            )
            self._audit.record(
                "slo_decided",
                actor=actor,
                detail={
                    "slo": slo_id,
                    "service": slo.service,
                    "measure": slo.measure,
                    "state": state,
                    "target_bp": target_bp if target_bp is not None else slo.target_bp,
                    "before_bp": slo.target_bp if slo.state == "enabled" else None,
                },
            )
            self._uow.commit()

    # -- burn alerts -------------------------------------------------------------------------

    def burns(self) -> list[SignalDetector]:
        """The alerts of every enabled target (ADR-0037 §5)."""
        return [
            a.detector
            for slo in self._all()
            for a in self.burn_alerts(slo)
            if a.detector is not None
        ]

    def burn_alerts(self, slo: Slo) -> list[BurnAlert]:
        if slo.state != "enabled" or slo.target_bp is None:
            return []
        return burn_alerts(
            slo.measure, slo.service, slo.target_bp, since=slo.since_ts, now=self._now()
        )

    def hold(self, det: SignalDetector, bad_since: Callable[[str], bool]) -> str | None:
        """The case a burn alert waits behind, so one outage doesn't open two.

        An unresolved P1 or P2 case on the service holds it. Once that case has
        resolved, its bad minutes are still inside the alert's windows, so the
        alert also waits until the service has been bad again since then.
        ``bad_since``: whether a query returns anything now.
        """
        now = self._now()
        with self._uow:
            case = self._uow.connection.execute(
                sa.text(
                    "SELECT id, resolved_ts FROM cases WHERE tenant_id = :t AND service = :s "
                    "AND severity IN ('P1', 'P2') AND (resolved_ts IS NULL OR resolved_ts > :w) "
                    "ORDER BY CASE WHEN resolved_ts IS NULL THEN 0 ELSE 1 END, "
                    "resolved_ts DESC, opened_ts LIMIT 1"
                ),
                {"t": self._tenant, "s": det.service, "w": now - BURN_LEVELS[-1].long_s},
            ).first()
        if case is None:
            return None
        if case.resolved_ts is None:
            return str(case.id)
        slo = next(
            (s for s in self._all() if det.id.startswith(burn_id(s.measure, s.service))), None
        )
        if slo is None:
            return None
        query = bad_since_query(slo.measure, slo.service, now - int(case.resolved_ts))
        return None if bad_since(query) else str(case.id)

    # -- reading -----------------------------------------------------------------------------

    def views(self) -> list[SloView]:
        """Every SLO, by service; an enabled one with its budget."""
        slos = self._all()
        stored = self._hours([s.id for s in slos if s.state == "enabled"])
        return [self._view(s, stored.get(s.id, [])) for s in slos]

    def view(self, slo_id: str) -> tuple[SloView, list[BadPeriod], int]:
        """One SLO, its newest bad periods, and how many bad minutes match no case."""
        with self._uow:
            slo = self._one(slo_id)
        stored = self._hours([slo_id]).get(slo_id, [])
        periods = self._with_cases(slo.service, bad_periods(stored))
        unmatched = sum(p.minutes for p in periods if not p.cases)
        return self._view(slo, stored), periods[::-1][:MAX_PERIODS], unmatched

    def find(self, service: str, measure: str | None = None) -> Slo:
        """The SLO of ``service``, for the command line."""
        found = [s for s in self._all() if s.service == service and measure in (None, s.measure)]
        if not found:
            raise NotFound(f"no SLO measured for {service!r}")  # noqa: TRY003
        if len(found) > 1:
            names = ", ".join(s.measure for s in found)
            raise DomainValidationError(  # noqa: TRY003
                f"{service} has more than one: add --measure ({names})"
            )
        return found[0]

    def _view(self, slo: Slo, stored: Sequence[Hour]) -> SloView:
        if not stored or slo.target_bp is None:
            return SloView(slo, None, None)
        return SloView(slo, budget(slo.target_bp, stored), stored[-1].start + HOUR_S)

    def _with_cases(self, service: str, periods: Sequence[tuple[int, int]]) -> list[BadPeriod]:
        if not periods:
            return []
        with self._uow:
            rows = self._uow.connection.execute(
                sa.text(
                    "SELECT id, severity, opened_ts, resolved_ts FROM cases "
                    "WHERE tenant_id = :t AND service = :s AND opened_ts <= :end "
                    "AND (resolved_ts IS NULL OR resolved_ts >= :start) ORDER BY opened_ts, id"
                ),
                {
                    "t": self._tenant,
                    "s": service,
                    "start": periods[0][0],
                    "end": periods[-1][1] + CASE_LAG_S,
                },
            ).all()
        return [
            BadPeriod(
                start,
                end,
                tuple(
                    OpenCase(str(r.id), r.severity)
                    for r in rows
                    if r.opened_ts <= end + CASE_LAG_S
                    and (r.resolved_ts is None or r.resolved_ts >= start)
                ),
            )
            for start, end in periods
        ]

    def _hours(self, slo_ids: Collection[str]) -> Mapping[str, list[Hour]]:
        """The stored hours of the last 28 days, oldest first."""
        out: dict[str, list[Hour]] = {}
        if not slo_ids:
            return out
        with self._uow:
            rows = self._uow.connection.execute(
                sa.text(
                    "SELECT slo_id, hour_ts, good, unknown, bad_minutes FROM slo_hours "
                    "WHERE tenant_id = :t AND hour_ts >= :since AND slo_id IN :ids "
                    "ORDER BY hour_ts"
                ).bindparams(sa.bindparam("ids", expanding=True)),
                {
                    "t": self._tenant,
                    "since": self._now() // HOUR_S * HOUR_S - WINDOW_S,
                    "ids": list(slo_ids),
                },
            ).all()
        for r in rows:
            out.setdefault(str(r.slo_id), []).append(
                Hour(int(r.hour_ts), int(r.good), int(r.unknown), tuple(json.loads(r.bad_minutes)))
            )
        return out

    def _all(self) -> list[Slo]:
        with self._uow:
            rows = self._uow.connection.execute(
                sa.text(f"{_SLOS} ORDER BY service, measure"), {"t": self._tenant}
            ).all()
        return [_slo(r) for r in rows]

    def _one(self, slo_id: str) -> Slo:
        row = self._uow.connection.execute(
            sa.text(f"{_SLOS} AND id = :id"), {"t": self._tenant, "id": slo_id}
        ).first()
        if row is None:
            raise NotFound(f"no such SLO: {slo_id}")  # noqa: TRY003
        return _slo(row)

    def _read(self) -> MinuteReader:
        if self._reader is None:
            raise DomainValidationError(  # noqa: TRY003
                "nothing to measure with: configure tools.prometheus"
            )
        return self._reader()

    def _now(self) -> int:
        return int(self._clock.now().timestamp())


def _slo(row: sa.Row[Any]) -> Slo:
    return Slo(**dict(row._mapping))


__all__ = ["BadPeriod", "OpenCase", "Slo", "SloService", "SloView"]
