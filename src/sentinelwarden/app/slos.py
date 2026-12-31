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
from dataclasses import dataclass, replace
from types import TracebackType
from typing import Any, Final, Literal, Protocol, Self

import sqlalchemy as sa

from sentinelwarden.app.onboarding_audit import OnboardingAudit
from sentinelwarden.domain.errors import DomainValidationError, ExternalServiceError, NotFound
from sentinelwarden.domain.ids import IdPrefix
from sentinelwarden.domain.signal_detectors import SignalDetector, is_label_value
from sentinelwarden.domain.slo import (
    BURN_LEVELS,
    CONTAINERS_QUERY,
    HOUR_S,
    MINUTE_S,
    PROBES_QUERY,
    REQUESTS_QUERY,
    TOPICS_QUERY,
    WINDOW_S,
    Budget,
    BurnAlert,
    Hour,
    Proposal,
    Signal,
    bad_hours,
    bad_periods,
    bad_since_query,
    budget,
    burn_alerts,
    burn_id,
    classify,
    collector_query,
    freshness_limit,
    hourly_query,
    hours,
    lookback,
    parse_selector,
    parse_target,
    percent,
    progress,
    propose,
    propose_requests,
    request_hours,
    request_signals,
    value_query,
)
from sentinelwarden.ports.clock import Clock
from sentinelwarden.ports.idgen import IdGenerator
from sentinelwarden.ports.signals import MinuteReader

State = Literal["proposed", "enabled", "off"]
#: What a person adds by name: never proposed (ADR-0037 §1).
Addable = Literal["logs", "requests", "latency"]
MEASURE_EVERY_S: Final = 86_400
#: How long after an hour ends it is read, so its last scrapes are in.
SETTLE_S: Final = 120
#: A case opens after the failure it is about: this much later still matches it.
CASE_LAG_S: Final = 15 * 60
MAX_PERIODS: Final = 50
#: Counting every log line is expensive for Loki, so a log target looks back less far.
LOGS_HISTORY_S: Final = 7 * 86_400
_SLOS = (
    "SELECT id, service, measure, state, target_bp, proposed_bp, reason, good, bad, unknown, "
    "since_ts, measured_ts, decided_by, decided_ts, limit_s, good_query, total_query, known_min "
    "FROM slos WHERE tenant_id = :t"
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
    measure: str
    state: State
    target_bp: int | None
    proposed_bp: int | None
    #: Why no target is proposed; empty when one is.
    reason: str
    #: What the last daily measurement found, in minutes (or in requests); unknown is minutes.
    good: int
    bad: int
    unknown: int
    #: The first minute the signal was ever seen.
    since_ts: int
    measured_ts: int
    decided_by: str | None
    decided_ts: int | None
    limit_s: int | None
    good_query: str | None
    total_query: str | None
    known_min: int | None

    @property
    def signal(self) -> Signal:
        return Signal(self.measure, self.service, self.limit_s, self.good_query, self.total_query)

    @property
    def measurable(self) -> bool:
        """A freshness target without a limit can't be enabled; ``reason`` says why."""
        return self.signal.kind not in {"topic", "logs"} or self.limit_s is not None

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
        return (self.known_min or 0) / 1440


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
    #: For a request target: how many of how many failed.
    failed: int = 0
    requests: int = 0

    @property
    def minutes(self) -> int:
        return (self.end - self.start) // MINUTE_S


@dataclass(frozen=True, slots=True)
class _Found:
    """What one measurement of a signal gave."""

    signal: Signal
    result: Proposal
    since_ts: int
    known_min: int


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
        producers: Callable[[], Mapping[str, Collection[str]]] = dict,
    ) -> None:
        """``components``: what onboarding found. When it lists any, only those (and
        whatever is probed on purpose) are measured, not every container on the host.
        ``producers``: who publishes to each topic. A topic with exactly one is measured."""
        self._uow = uow
        self._audit = audit
        self._clock = clock
        self._ids = ids
        self._tenant = tenant_id
        self._reader = reader
        self._components = components
        self._producers = producers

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
        existing = {(s.service, s.measure): s for s in self._all()}
        signals = self._wanted(reader, existing)
        collectors: dict[str, list[float | None]] = {}
        found: list[_Found] = []
        unread: set[tuple[str, str]] = set()
        failed: ExternalServiceError | None = None
        for key, signal in sorted(signals.items()):
            keep = key in existing and existing[key].decided_by is not None
            try:
                one = self._measure(reader, signal, now, collectors, keep_limit=keep)
            except ExternalServiceError as exc:  # the others may still be readable
                failed = exc
                unread.add(key)
                continue
            if one is not None:
                found.append(one)
        if failed is not None and not found:
            raise failed
        measured = {(f.signal.service, f.signal.measure) for f in found} | unread
        with self._uow:
            conn = self._uow.connection
            for one in found:
                before = existing.get((one.signal.service, one.signal.measure))
                if before is None:
                    self._insert(one, now)
                else:
                    self._refresh(before.id, one, now)
            for key, slo in existing.items():
                if slo.state == "proposed" and slo.decided_by is None and key not in measured:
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
        return len(found)

    def _wanted(
        self, reader: MinuteReader, existing: Mapping[tuple[str, str], Slo]
    ) -> dict[tuple[str, str], Signal]:
        """What today's measurement covers: what was found, and what a person chose."""
        signals = {(g.service, g.measure): g for g in self._discover(reader)}
        for key, slo in existing.items():
            if slo.state == "enabled":
                signals.pop(key, None)  # its stored hours say more
            elif slo.state == "off" and slo.signal.kind == "logs":
                signals.pop(key, None)  # not worth the load on Loki
            elif slo.decided_by is not None:
                signals[key] = slo.signal  # what a person chose, not what would be proposed
        return signals

    def _discover(self, reader: MinuteReader) -> list[Signal]:
        """What can be measured without anyone asking for it."""

        def names(query: str, label: str = "service") -> set[str]:
            found = {s.get(label, "") for s in reader.instant("prometheus", query)}
            return {n for n in found if is_label_value(n)}

        known = set(self._components())
        probed = names(PROBES_QUERY)
        # A probe says more than a running container, so only one of the two is offered.
        running = names(CONTAINERS_QUERY) - probed
        producers = self._producers()
        owners = {
            topic: next(iter(producers[topic]))
            for topic in names(TOPICS_QUERY, "topic")
            if len(producers.get(topic, ())) == 1
        }
        requests = request_signals(reader.instant("prometheus", REQUESTS_QUERY))
        return [
            *(Signal("availability", s) for s in probed),
            *(Signal("running", s) for s in running if not known or s in known),
            *(Signal(f"topic:{t}", s) for t, s in owners.items() if is_label_value(s)),
            *(g for g in requests if not known or g.service in known),
        ]

    def _measure(
        self,
        reader: MinuteReader,
        signal: Signal,
        now: int,
        collectors: dict[str, list[float | None]],
        *,
        keep_limit: bool = False,
    ) -> _Found | None:
        """What the history holds for ``signal``; ``None`` when it holds nothing."""
        unit = HOUR_S if signal.counted else MINUTE_S
        end = now // unit * unit
        start = end - (LOGS_HISTORY_S if signal.kind == "logs" else WINDOW_S)
        values = reader.values(signal.engine, value_query(signal), start=start, end=end)
        # Before it first appeared there was nothing to be good or bad.
        first = next((i for i, v in enumerate(values) if v is not None), None)
        if first is None:
            return None
        if signal.counted:
            start += first // 60 * HOUR_S
            rows = self._request_hours(reader, signal, start, end, values[first // 60 * 60 :])
            result = propose_requests(rows)
            return _Found(signal, result, start, sum(h.known_min for h in rows))
        query = collector_query(signal)
        if query is not None and query not in collectors:
            collectors[query] = reader.values(signal.engine, query, start=start, end=end)
        collector = collectors[query][first:] if query is not None else None
        values = values[first:]
        start += first * MINUTE_S
        if signal.kind in {"topic", "logs"} and not (keep_limit and signal.limit_s):
            limit = freshness_limit(signal.kind, progress(signal, values, collector))
            if isinstance(limit, str):
                none = Proposal(0, 0, len(values), None, limit)
                return _Found(replace(signal, limit_s=None), none, start, 0)
            signal = replace(signal, limit_s=limit)
        result = propose(classify(signal, values, collector))
        since = start + lookback(signal) * MINUTE_S
        return _Found(signal, result, since, result.good + result.bad)

    @staticmethod
    def _request_hours(
        reader: MinuteReader,
        signal: Signal,
        start: int,
        end: int,
        seen: Sequence[float | None],
    ) -> list[Hour]:
        good, total = (
            reader.values("prometheus", hourly_query(q), start=start, end=end, step_s=HOUR_S)
            for q in (signal.good_query or "", signal.total_query or "")
        )
        return request_hours(start, good, total, seen)

    def _insert(self, one: _Found, now: int, *, by: str | None = None) -> str:
        slo_id = self._ids.new(IdPrefix.SLO)
        self._uow.connection.execute(
            sa.text(
                "INSERT INTO slos (id, tenant_id, service, measure, state, proposed_bp, reason, "
                "good, bad, unknown, known_min, since_ts, measured_ts, limit_s, good_query, "
                "total_query, decided_by, decided_ts) VALUES (:id, :t, :s, :m, 'proposed', :bp, "
                ":why, :g, :b, :u, :known, :since, :now, :limit, :gq, :tq, :by, :decided)"
            ),
            self._row(one, now)
            | {
                "id": slo_id,
                "s": one.signal.service,
                "m": one.signal.measure,
                "since": one.since_ts,
                "by": by,
                "decided": now if by is not None else None,
            },
        )
        return slo_id

    def _refresh(self, slo_id: str, one: _Found, now: int) -> None:
        self._uow.connection.execute(
            sa.text(
                "UPDATE slos SET proposed_bp = :bp, reason = :why, good = :g, bad = :b, "
                "unknown = :u, known_min = :known, limit_s = :limit, good_query = :gq, "
                "total_query = :tq, measured_ts = :now "
                "WHERE id = :id AND tenant_id = :t AND state <> 'enabled'"
            ),
            self._row(one, now) | {"id": slo_id},
        )

    def _row(self, one: _Found, now: int) -> dict[str, object]:
        return {
            "t": self._tenant,
            "bp": one.result.target_bp,
            "why": one.result.reason,
            "g": one.result.good,
            "b": one.result.bad,
            "u": one.result.unknown,
            "known": one.known_min,
            "limit": one.signal.limit_s,
            "gq": one.signal.good_query,
            "tq": one.signal.total_query,
            "now": now,
        }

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
                found = self._read_hours(reader, slo.signal, start, end)
            except ExternalServiceError as exc:  # the others may still be readable
                failed = exc
                continue
            stored += self._store(slo, found)
        if failed is not None and not stored:
            raise failed
        return stored

    def _read_hours(self, reader: MinuteReader, signal: Signal, start: int, end: int) -> list[Hour]:
        begin = start - lookback(signal) * MINUTE_S
        values = reader.values(signal.engine, value_query(signal), start=begin, end=end)
        if signal.counted:
            return self._request_hours(reader, signal, start, end, values)
        query = collector_query(signal)
        collector = (
            reader.values(signal.engine, query, start=begin, end=end) if query is not None else None
        )
        return hours(start, classify(signal, values, collector))

    def _store(self, slo: Slo, found: Sequence[Hour]) -> int:
        with self._uow:
            for hour in found:
                self._uow.connection.execute(
                    sa.text(
                        "INSERT INTO slo_hours (tenant_id, slo_id, hour_ts, good, unknown, "
                        "bad_minutes, bad) VALUES (:t, :id, :h, :g, :u, :b, :failed) "
                        "ON CONFLICT (tenant_id, slo_id, hour_ts) DO NOTHING"
                    ),
                    {
                        "t": self._tenant,
                        "id": slo.id,
                        "h": hour.start,
                        "g": hour.good,
                        "u": hour.unknown,
                        "b": json.dumps(list(hour.bad_minutes)),
                        "failed": hour.failed,
                    },
                )
            self._uow.commit()
        return len(found)

    # -- a person's decision -----------------------------------------------------------------

    def add(
        self, service: str, measure: Addable, *, good: str = "", total: str = "", actor: str
    ) -> Slo:
        """Measure something that is never proposed: log lines, or a person's own counters.

        It replaces an earlier one that isn't enabled, with its stored hours:
        those answered a different question.
        """
        if not is_label_value(service):
            raise DomainValidationError(f"not a service name: {service!r}")  # noqa: TRY003
        signal = Signal(measure, service)
        if signal.counted:
            signal = replace(
                signal, good_query=parse_selector(good), total_query=parse_selector(total)
            )
        elif good or total:
            raise DomainValidationError("counters are only for requests and latency")  # noqa: TRY003
        with self._uow:
            self._replaceable(signal)
        reader = self._read()
        if signal.good_query and not reader.instant("prometheus", signal.good_query):
            # Without this check a misspelled counter would read as every request failing.
            raise DomainValidationError(f"no such counter now: {signal.good_query}")  # noqa: TRY003
        found = self._measure(reader, signal, self._now(), {})
        if found is None:
            what = signal.total_query or f"log lines of {service}"
            raise DomainValidationError(f"nothing measured: {what}")  # noqa: TRY003
        with self._uow:
            conn = self._uow.connection
            before = self._replaceable(signal)
            if before is not None:
                given = {"id": before.id, "t": self._tenant}
                conn.execute(
                    sa.text("DELETE FROM slo_hours WHERE slo_id = :id AND tenant_id = :t"), given
                )
                conn.execute(
                    sa.text(
                        "DELETE FROM slos WHERE id = :id AND tenant_id = :t AND state <> 'enabled'"
                    ),
                    given,
                )
            slo_id = self._insert(found, self._now(), by=actor)
            self._audit.record(
                "slo_decided",
                actor=actor,
                detail={
                    "slo": slo_id,
                    "service": service,
                    "measure": measure,
                    "state": "proposed",
                    "good_query": signal.good_query,
                    "total_query": signal.total_query,
                    "replaced": before.id if before is not None else None,
                },
            )
            slo = self._one(slo_id)
            self._uow.commit()
        return slo

    def _replaceable(self, signal: Signal) -> Slo | None:
        row = self._uow.connection.execute(
            sa.text(f"{_SLOS} AND service = :s AND measure = :m"),
            {"t": self._tenant, "s": signal.service, "m": signal.measure},
        ).first()
        if row is not None and row.state == "enabled":
            raise DomainValidationError(  # noqa: TRY003
                f"{signal.service} already has a {signal.measure} target: turn it off first"
            )
        return _slo(row) if row is not None else None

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
            if state == "enabled" and not slo.measurable:
                raise DomainValidationError(f"it can't be measured: {slo.reason}")  # noqa: TRY003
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
        return burn_alerts(slo.signal, slo.target_bp, since=slo.since_ts, now=self._now())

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
        burning = det.id.rpartition(".")[0] + "."
        slo = next((s for s in self._all() if burn_id(s.signal) == burning), None)
        if slo is None or slo.target_bp is None:
            return None
        query = bad_since_query(slo.signal, slo.target_bp, now - int(case.resolved_ts))
        return None if bad_since(query) else str(case.id)

    # -- reading -----------------------------------------------------------------------------

    def views(self) -> list[SloView]:
        """Every SLO, by service; an enabled one with its budget."""
        slos = self._all()
        stored = self._hours([s.id for s in slos if s.state == "enabled"])
        return [self._view(s, stored.get(s.id, [])) for s in slos]

    def view(self, slo_id: str) -> tuple[SloView, list[BadPeriod], int]:
        """One SLO, its newest bad periods, and how much bad time matches no case (for a
        request target: the hours over its target, and how many failures)."""
        with self._uow:
            slo = self._one(slo_id)
        stored = self._hours([slo_id]).get(slo_id, [])
        if slo.signal.counted:
            over = bad_hours(slo.target_bp, stored) if slo.target_bp is not None else []
            periods = [
                replace(p, failed=h.bad, requests=h.good + h.bad)
                for h, p in zip(
                    over,
                    self._with_cases(slo.service, [(h.start, h.start + HOUR_S) for h in over]),
                    strict=True,
                )
            ]
            unmatched = sum(p.failed for p in periods if not p.cases)
        else:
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
                    "SELECT slo_id, hour_ts, good, unknown, bad_minutes, bad FROM slo_hours "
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
                Hour(
                    int(r.hour_ts),
                    int(r.good),
                    int(r.unknown),
                    tuple(json.loads(r.bad_minutes)),
                    int(r.bad) if r.bad is not None else None,
                )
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
