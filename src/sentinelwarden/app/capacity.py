"""Capacity forecasts, kept by the instance (ADR-0038, WP-421 and WP-422).

**Measured.** Every hour the instance reads how much of its limit each disk,
connection pool, container, Redis and Kafka backlog uses. Once a day has ended
its highest value is stored, and the forecast is made again from the stored
days. Where there is none, the reason is stored instead.

**Warned.** A person turns the warning on for each resource. One that comes due
enters the webhook inbox as an alert, like a detector's, and opens a case. It
is sent once, and once more when it ends.

A kind that can't be read changes nothing: neither a warning nor its end.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from types import TracebackType
from typing import Any, Final, Literal, Protocol, Self

import sqlalchemy as sa

from sentinelwarden.app.onboarding_audit import OnboardingAudit
from sentinelwarden.domain.capacity import (
    DAY_S,
    FILL_HISTORY_H,
    HOUR_S,
    KINDS,
    NO_LIMIT_QUERY,
    NO_LIMIT_REASON,
    PEAK_DAYS,
    SHARE_QUERY,
    Forecast,
    Key,
    Kind,
    Series,
    daily_query,
    day_name,
    filling,
    fold,
    forecast,
    one_mount_each,
    runs_out,
    several,
    soonest,
    still_filling,
    still_runs_out,
    title,
    warning,
)
from sentinelwarden.domain.detector_eval import alert
from sentinelwarden.domain.errors import DomainValidationError, ExternalServiceError, NotFound
from sentinelwarden.domain.ids import IdPrefix
from sentinelwarden.domain.signal_detectors import SignalDetector
from sentinelwarden.ports.clock import Clock
from sentinelwarden.ports.idgen import IdGenerator
from sentinelwarden.ports.signals import SeriesReader

State = Literal["proposed", "on", "off"]
#: How long after midnight (UTC) the last day is read, so its last scrapes are in.
SETTLE_S: Final = 300
#: Something no one decided about is forgotten once it hasn't been seen for this long.
FORGET_S: Final = 7 * DAY_S
#: One more day than a level is remembered for: a warning asks about yesterday too.
_READ_DAYS: Final = PEAK_DAYS + 1
_ROWS = (
    "SELECT id, kind, host, name, state, share, seen_ts, forecast_day, reason, growth, early_ts, "
    "mid_ts, late_ts, slow_fired_ts, fast_fired_ts, decided_by, decided_ts "
    "FROM capacity WHERE tenant_id = :t"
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
class Resource:
    id: str
    kind: Kind
    #: Empty while only one exporter of its kind reports.
    host: str
    name: str
    state: State
    #: The share of the limit used when last seen; ``None``: it has no limit.
    share: float | None
    seen_ts: int
    #: The last ended day the forecast was made from (days since 1970).
    forecast_day: int | None
    #: Why there is no forecast; empty when there is one.
    reason: str
    #: The share it grows by per day.
    growth: float | None
    early_ts: int | None
    mid_ts: int | None
    late_ts: int | None
    slow_fired_ts: int | None
    fast_fired_ts: int | None
    decided_by: str | None
    decided_ts: int | None

    @property
    def title(self) -> str:
        return title(self.kind, self.host, self.name)

    @property
    def fired_ts(self) -> int | None:
        return self.fast_fired_ts or self.slow_fired_ts


Deliver = Callable[[Sequence[Mapping[str, object]]], int]


class CapacityService:
    def __init__(  # noqa: PLR0913 — the standard ports, the reader and the inbox
        self,
        *,
        uow: _UoW,
        audit: OnboardingAudit,
        clock: Clock,
        ids: IdGenerator,
        tenant_id: str,
        reader: Callable[[], SeriesReader] | None = None,
        components: Callable[[], Collection[str]] = tuple,
        deliver: Deliver | None = None,
    ) -> None:
        """``components``: what onboarding found. When it lists any, only their
        containers are measured. ``deliver`` sends alerts to the webhook inbox."""
        self._uow = uow
        self._audit = audit
        self._clock = clock
        self._ids = ids
        self._tenant = tenant_id
        self._reader = reader
        self._components = components
        self._deliver = deliver

    # -- the worker's job --------------------------------------------------------------------

    def run_once(self) -> int:
        """Measure every kind, forecast what has a new day, and send what came due."""
        if self._reader is None:
            raise DomainValidationError(  # noqa: TRY003
                "nothing to measure with: configure tools.prometheus"
            )
        reader = self._reader()
        failed: ExternalServiceError | None = None
        measured = 0
        for kind in KINDS:
            try:
                measured += self._measure(reader, kind)
            except ExternalServiceError as exc:  # the others may still be readable
                failed = exc
        for row in self.resources():  # turned off while firing, and no longer measured
            if row.state != "on" and row.fired_ts is not None:
                self._warn(row, {}, 0, ())
        self._forget()
        if failed is not None and not measured:
            raise failed
        return measured

    def _measure(self, reader: SeriesReader, kind: Kind) -> int:
        now = self._now() // 60 * 60
        known = set(self._components()) if kind == "memory" else set()

        def wanted(found: Mapping[Key, Any]) -> list[Key]:
            return [k for k in found if not known or k[1] in known]

        series = self._read(reader, SHARE_QUERY[kind], now - HOUR_S * FILL_HISTORY_H, now)
        current = [(labels, v) for labels, v in series if v[-1] is not None]
        if kind == "disk":
            current = list(one_mount_each(current))
        hosts = several(current)
        present = wanted(fold(kind, current, hosts=hosts))
        hourly = fold(kind, series, hosts=hosts)
        rows = self._seen({k: hourly[k][-1] for k in present}, kind, "")
        if kind in NO_LIMIT_QUERY:
            unlimited = self._read(reader, NO_LIMIT_QUERY[kind], now - HOUR_S, now)
            unlimited = [(labels, v) for labels, v in unlimited if v[-1] is not None]
            found = fold(kind, unlimited, hosts=hosts or several(unlimited))
            free = [k for k in wanted(found) if k not in rows]
            self._seen(dict.fromkeys(free), kind, NO_LIMIT_REASON[kind])
        last = (now - SETTLE_S) // DAY_S - 1  # the last day that ended
        if any(r.forecast_day != last for r in rows.values()):
            start, end = (last - _READ_DAYS + 1) * DAY_S, (last + 1) * DAY_S
            daily = reader.series(daily_query(kind), start=start, end=end, step_s=DAY_S)
            self._store_days(rows, fold(kind, daily, hosts=hosts), last)
        stored = self._days([r.id for r in rows.values()], last)
        for k, row in rows.items():
            days = stored.get(row.id, {})
            if row.forecast_day != last:
                self._store_forecast(row, forecast(days, last), last)
            self._warn(row, days, last, hourly[k])
        return len(rows)

    @staticmethod
    def _read(reader: SeriesReader, query: str, start: int, end: int) -> Series:
        return reader.series(query, start=start, end=end, step_s=HOUR_S)

    # -- warnings ----------------------------------------------------------------------------

    def _warn(
        self, row: Resource, days: Mapping[int, float], last: int, hourly: Sequence[float | None]
    ) -> None:
        now = self._now()
        fast, slow = row.fast_fired_ts, row.slow_fired_ts
        alerts: list[Mapping[str, object]] = []
        if row.state != "on":  # turned off while firing: it ends
            fill = out = False
        else:
            fill = still_filling(hourly) if fast is not None else filling(hourly) is not None
            out = still_runs_out(days, last) if slow is not None else runs_out(days, last)
            # The faster warning says it all; the slower one waits while it lasts.
            out = out and (slow is not None or not fill)
        if fill != (fast is not None):
            hours = filling(hourly)
            summary = "it is filling up" + (f", full in about {hours:.0f} h" if hours else "")
            det = self._warning(row, "filling_up", summary, {"hours_left": round(hours or 0, 1)})
            alerts.append(
                alert(det, "fire" if fill else "resolve", fired=fast if fast else now, now=now)
            )
            fast = now if fill else None
        if out != (slow is not None):
            found = forecast(days, last)
            measured: dict[str, object] = {"days_measured": len(days)}
            summary = "it is running out"
            if isinstance(found, Forecast):
                early, late = (day_name((last + 1 + d) * DAY_S) for d in (found.early, found.late))
                summary += f", full between {early} and {late}"
                measured |= {
                    "full_from": early,
                    "full_by": late,
                    "growth_points_per_day": round(found.growth * 100, 2),
                }
            det = self._warning(row, "running_out", summary, measured)
            alerts.append(
                alert(det, "fire" if out else "resolve", fired=slow if slow else now, now=now)
            )
            slow = now if out else None
        if not alerts or self._deliver is None:
            return
        self._deliver(alerts)
        with self._uow:
            self._uow.connection.execute(
                sa.text(
                    "UPDATE capacity SET fast_fired_ts = :f, slow_fired_ts = :s "
                    "WHERE id = :id AND tenant_id = :t"
                ),
                {"f": fast, "s": slow, "id": row.id, "t": self._tenant},
            )
            self._uow.commit()

    @staticmethod
    def _warning(
        row: Resource,
        cls: Literal["running_out", "filling_up"],
        summary: str,
        measured: Mapping[str, object],
    ) -> SignalDetector:
        used = round((row.share or 0) * 100, 1)
        return warning(
            cls,
            resource_id=row.id,
            kind=row.kind,
            host=row.host,
            name=row.name,
            summary=f"{summary} ({used:.0f}% used)",
            measured={**measured, "used_percent": used},
        )

    # -- a person's decision -----------------------------------------------------------------

    def turn_on(self, resource_id: str, *, actor: str) -> None:
        """Open a case when this resource is about to run out."""
        self._decide(resource_id, "on", actor)

    def turn_off(self, resource_id: str, *, actor: str) -> None:
        """Stop warning. A warning that is firing ends at the next measurement."""
        self._decide(resource_id, "off", actor)

    def _decide(self, resource_id: str, state: State, actor: str) -> None:
        with self._uow:
            row = self._one(resource_id)
            if state == row.state or (state == "off" and row.state != "on"):
                raise DomainValidationError(f"its warning is already {state}")  # noqa: TRY003
            if state == "on" and row.share is None:
                raise DomainValidationError(f"it can't run out: {row.reason}")  # noqa: TRY003
            self._uow.connection.execute(
                sa.text(
                    "UPDATE capacity SET state = :s, decided_by = :by, decided_ts = :now "
                    "WHERE id = :id AND tenant_id = :t"
                ),
                {
                    "s": state,
                    "by": actor,
                    "now": self._now(),
                    "id": resource_id,
                    "t": self._tenant,
                },
            )
            self._audit.record(
                "capacity_decided",
                actor=actor,
                detail={
                    "resource": resource_id,
                    "kind": row.kind,
                    "host": row.host,
                    "name": row.name,
                    "state": state,
                    "before": row.state,
                },
            )
            self._uow.commit()

    # -- reading -----------------------------------------------------------------------------

    def resources(self) -> list[Resource]:
        """Everything measured: the earliest date first, then the fullest."""
        with self._uow:
            rows = self._uow.connection.execute(
                sa.text(f"{_ROWS} ORDER BY kind, host, name"), {"t": self._tenant}
            ).all()
        found = [_resource(r) for r in rows]
        return [found[i] for i in soonest((r.mid_ts, r.share) for r in found)]

    def find(self, kind: str, name: str | None = None, host: str | None = None) -> Resource:
        """One resource, for the command line."""
        found = [
            r
            for r in self.resources()
            if r.kind == kind and name in (None, r.name) and host in (None, r.host)
        ]
        if not found:
            raise NotFound(f"nothing measured: {' '.join(filter(None, (kind, name, host)))}")  # noqa: TRY003
        if len(found) > 1:
            names = ", ".join(r.title for r in found[:5])
            raise DomainValidationError(f"more than one: {names}")  # noqa: TRY003
        return found[0]

    # -- storing -----------------------------------------------------------------------------

    def _seen(
        self, found: Mapping[Key, float | None], kind: Kind, reason: str
    ) -> dict[Key, Resource]:
        """Note what is there now, and add what is new. No share: it has no limit."""
        if not found:
            return {}
        with self._uow:
            conn = self._uow.connection
            for (host, name), share in found.items():
                conn.execute(
                    sa.text(
                        "INSERT INTO capacity (id, tenant_id, kind, host, name, state, seen_ts, "
                        "reason) VALUES (:id, :t, :k, :h, :n, 'proposed', :now, :why) "
                        "ON CONFLICT (tenant_id, kind, host, name) DO NOTHING"
                    ),
                    {
                        "id": self._ids.new(IdPrefix.CAPACITY),
                        "t": self._tenant,
                        "k": kind,
                        "h": host,
                        "n": name,
                        "now": self._now(),
                        "why": reason,
                    },
                )
                given = {
                    "share": share,
                    "now": self._now(),
                    "t": self._tenant,
                    "k": kind,
                    "h": host,
                    "n": name,
                }
                conn.execute(
                    sa.text(
                        "UPDATE capacity SET share = :share, seen_ts = :now "
                        "WHERE tenant_id = :t AND kind = :k AND host = :h AND name = :n"
                    ),
                    given,
                )
                if share is None:  # its limit was taken away: the old date means nothing
                    conn.execute(
                        sa.text(
                            "UPDATE capacity SET reason = :why, forecast_day = NULL, "
                            "growth = NULL, early_ts = NULL, mid_ts = NULL, late_ts = NULL "
                            "WHERE tenant_id = :t AND kind = :k AND host = :h AND name = :n"
                        ),
                        {key: given[key] for key in ("t", "k", "h", "n")} | {"why": reason},
                    )
            rows = conn.execute(
                sa.text(f"{_ROWS} AND kind = :k"), {"t": self._tenant, "k": kind}
            ).all()
            self._uow.commit()
        return {(r.host, r.name): r for r in map(_resource, rows) if (r.host, r.name) in found}

    def _store_days(
        self, rows: Mapping[Key, Resource], daily: Mapping[Key, Sequence[float | None]], last: int
    ) -> None:
        with self._uow:
            for k, row in rows.items():
                values = daily.get(k, ())
                for day, peak in zip(range(last - len(values) + 1, last + 1), values, strict=True):
                    if peak is None:
                        continue
                    self._uow.connection.execute(
                        sa.text(
                            "INSERT INTO capacity_days (tenant_id, capacity_id, day, peak) "
                            "VALUES (:t, :id, :d, :p) "
                            "ON CONFLICT (tenant_id, capacity_id, day) DO NOTHING"
                        ),
                        {"t": self._tenant, "id": row.id, "d": day, "p": peak},
                    )
            self._uow.commit()

    def _days(self, ids: Collection[str], last: int) -> dict[str, dict[int, float]]:
        out: dict[str, dict[int, float]] = {}
        if not ids:
            return out
        with self._uow:
            rows = self._uow.connection.execute(
                sa.text(
                    "SELECT capacity_id, day, peak FROM capacity_days WHERE tenant_id = :t "
                    "AND day > :since AND day <= :last AND capacity_id IN :ids"
                ).bindparams(sa.bindparam("ids", expanding=True)),
                {"t": self._tenant, "since": last - _READ_DAYS, "last": last, "ids": list(ids)},
            ).all()
        for r in rows:
            out.setdefault(str(r.capacity_id), {})[int(r.day)] = float(r.peak)
        return out

    def _store_forecast(self, row: Resource, found: Forecast | str, last: int) -> None:
        def at(days: float) -> int:
            return int((last + 1 + days) * DAY_S)

        given: dict[str, object] = {"id": row.id, "t": self._tenant, "day": last}
        if isinstance(found, str):
            given |= dict.fromkeys(("g", "early", "mid", "late")) | {"why": found}
        else:
            given |= {"why": "", "g": found.growth}
            given |= {"early": at(found.early), "mid": at(found.mid), "late": at(found.late)}
        with self._uow:
            self._uow.connection.execute(
                sa.text(
                    "UPDATE capacity SET forecast_day = :day, reason = :why, growth = :g, "
                    "early_ts = :early, mid_ts = :mid, late_ts = :late "
                    "WHERE id = :id AND tenant_id = :t"
                ),
                given,
            )
            self._uow.commit()

    def _forget(self) -> None:
        """Drop what hasn't been seen for a week and no one decided about."""
        given = {"t": self._tenant, "before": self._now() - FORGET_S}
        with self._uow:
            self._uow.connection.execute(
                sa.text(
                    "DELETE FROM capacity_days WHERE tenant_id = :t AND capacity_id IN "
                    "(SELECT id FROM capacity WHERE tenant_id = :t AND state = 'proposed' "
                    "AND seen_ts < :before)"
                ),
                given,
            )
            self._uow.connection.execute(
                sa.text(
                    "DELETE FROM capacity WHERE tenant_id = :t AND state = 'proposed' "
                    "AND seen_ts < :before"
                ),
                given,
            )
            self._uow.commit()

    def _one(self, resource_id: str) -> Resource:
        row = self._uow.connection.execute(
            sa.text(f"{_ROWS} AND id = :id"), {"t": self._tenant, "id": resource_id}
        ).first()
        if row is None:
            raise NotFound(f"no such resource: {resource_id}")  # noqa: TRY003
        return _resource(row)

    def _now(self) -> int:
        return int(self._clock.now().timestamp())


def _resource(row: sa.Row[Any]) -> Resource:
    return Resource(**dict(row._mapping))


__all__ = ["CapacityService", "Resource"]
