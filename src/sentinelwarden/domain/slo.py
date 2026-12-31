"""Reliability targets and error budgets (ADR-0037, WP-411). Pure.

A service's time is cut into minutes. Each is good, bad or **unknown**:

- *availability*: the HTTP probe succeeded. A failed probe is an explicit 0,
  so a missing sample means the prober was down: unknown.
- *running*: the container was seen recently. A container that stops leaves
  no sample at all, so a missing one is bad while the collector still reports
  other containers, and unknown when it reports none.
- *freshness* (``topic:<name>``, ``logs``): the last progress is no older than
  a limit measured from the normal quiet runs.

A request target (``requests``, ``latency``) counts requests instead of
minutes: its budget is a share of those seen.

The budget is what the target allows to be bad over 28 days. Unknown time is
never counted as good: it is reported beside the budget, with what would be
left had all of it been bad.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Final, Literal, cast

from sentinelwarden.domain.errors import DomainValidationError
from sentinelwarden.domain.signal_detectors import (
    MIN_IDLE_S,
    MIN_SILENCE_S,
    STEP_S,
    Engine,
    SignalDetector,
    is_label_value,
    quiet_limit,
)

Kind = Literal["availability", "running", "topic", "logs", "requests", "latency"]

MINUTE_S: Final = 60
HOUR_S: Final = 3600
WINDOW_DAYS: Final = 28
WINDOW_S: Final = WINDOW_DAYS * 86_400
WINDOW_MIN: Final = WINDOW_S // MINUTE_S
#: Targets are held in basis points (99.5% is 9950): no float is ever compared.
LADDER_BP: Final[tuple[int, ...]] = (9990, 9950, 9900, 9800, 9500, 9000)
MIN_TARGET_BP: Final = 5000
#: 20 minutes in 28 days: a tighter one can't be told apart in one-minute steps.
MAX_TARGET_BP: Final = 9995
#: Fewer known minutes than this propose no target. Under 7 days, because the
#: bundled Prometheus keeps exactly 7 and any gap would rule it out.
MIN_HISTORY_MIN: Final = 5 * 24 * 60
#: A container not seen for longer than this isn't running (as the detector has it).
SEEN_S: Final = 120
#: Fewer requests than this in the long window never alert, and propose no target (prov.).
MIN_REQUESTS: Final = 100
MIN_HISTORY_REQUESTS: Final = 1000
MAX_SELECTOR: Final = 500

#: Per minute: True good, False bad, None unknown.
Minutes = Sequence[bool | None]


@dataclass(frozen=True, slots=True)
class Signal:
    """What one target measures. ``measure`` is its kind, or ``topic:<name>``."""

    measure: str
    service: str
    #: Freshness: how long without progress is still good.
    limit_s: int | None = None
    #: Requests: the counter of the good ones, and of all of them.
    good_query: str | None = None
    total_query: str | None = None

    @property
    def kind(self) -> Kind:
        return cast(Kind, self.measure.partition(":")[0])

    @property
    def topic(self) -> str:
        return self.measure.partition(":")[2]

    @property
    def counted(self) -> bool:
        """Counts requests, not minutes."""
        return self.kind in {"requests", "latency"}

    @property
    def engine(self) -> Engine:
        return "loki" if self.kind == "logs" else "prometheus"


def value_query(signal: Signal) -> str:
    """The query whose value says how the service was at one instant (or in one minute)."""
    name = signal.topic if signal.kind == "topic" else signal.service
    if not is_label_value(name):
        raise DomainValidationError(f"not a label value: {name!r}")  # noqa: TRY003
    match signal.kind:
        case "availability":  # with several probes, all of them have to succeed
            return f'min(probe_success{{service="{name}"}})'
        case "running":
            return f'time() - max(container_last_seen{{service="{name}"}})'
        case "topic":
            return f"sum({_offsets(name)})"
        case "logs":
            return f'sum(count_over_time({{service="{name}"}}[1m]))'
        case _:
            return f"count({signal.total_query})"


def hourly_query(counter: str) -> str:
    """How many one counter counted in an hour; a restart of the service isn't a fall."""
    return f"sum(increase({counter}[1h]))"


def _offsets(topic: str) -> str:
    return f'kafka_topic_partition_current_offset{{topic="{topic}"}}'


#: Whether the container collector reported anything at all.
CONTAINERS_SEEN: Final = "count(container_last_seen)"
#: Whether any log line of any service arrived in the minute.
LINES_SEEN: Final = 'sum(count_over_time({service=~".+"}[1m]))'


def collector_query(signal: Signal) -> str | None:
    """What tells "nothing there" from "not measured", when the value alone can't."""
    return {"running": CONTAINERS_SEEN, "logs": LINES_SEEN}.get(signal.kind)


#: What has each signal, seen at any time in the last week.
PROBES_QUERY: Final = 'count by (service) (last_over_time(probe_success{service!=""}[7d]))'
CONTAINERS_QUERY: Final = (
    'count by (service) (last_over_time(container_last_seen{service!=""}[7d]))'
)
TOPICS_QUERY: Final = "count by (topic) (last_over_time(kafka_topic_partition_current_offset[7d]))"
#: Request counters the common libraries export, and the labels that hold the HTTP status.
_COUNTERS: Final[Mapping[str, tuple[str, ...]]] = {
    "http_requests_total": ("code", "status", "status_code"),
    "http_server_request_duration_seconds_count": ("http_response_status_code",),
    "http_request_duration_seconds_count": ("status_code", "code", "status"),
}
_STATUS: Final = ("code", "http_response_status_code", "status", "status_code")
REQUESTS_QUERY: Final = (
    f"count by (service, __name__, {', '.join(_STATUS)}) "
    f'({{__name__=~"{"|".join(_COUNTERS)}",service!=""}})'
)


def request_signals(series: Iterable[Mapping[str, str]]) -> list[Signal]:
    """The request targets the well-known counters allow: good is any answer but a 5xx."""
    seen: dict[str, set[tuple[str, str]]] = {}
    for labels in series:
        service, name = labels.get("service", ""), labels.get("__name__", "")
        if is_label_value(service):
            held = {(name, key) for key in _STATUS if labels.get(key)}
            seen.setdefault(service, set()).update(held)
    out = []
    for service, held in sorted(seen.items()):
        for name, keys in _COUNTERS.items():
            key = next((k for k in keys if (name, k) in held), None)
            if key is not None:
                total = f'{name}{{service="{service}"}}'
                good = f'{name}{{service="{service}",{key}!~"5.."}}'
                out.append(Signal("requests", service, None, good, total))
                break
    return out


_MATCHER = r'[a-zA-Z_]\w*\s*(?:=|!=|=~|!~)\s*"(?:[^"\\\n]|\\.)*"'
_SELECTOR: Final = re.compile(rf"[a-zA-Z_:][\w:]*\{{\s*{_MATCHER}(?:\s*,\s*{_MATCHER})*\s*,?\s*\}}")


def parse_selector(text: str) -> str:
    """One counter with its labels, and nothing else: the product adds the arithmetic."""
    found = text.strip()
    if len(found) > MAX_SELECTOR or not _SELECTOR.fullmatch(found):
        raise DomainValidationError(  # noqa: TRY003
            'write one counter with its labels, such as http_requests_total{service="api"}'
        )
    return found


@dataclass(frozen=True, slots=True)
class BurnLevel:
    """One row of the multiwindow alert (ADR-0037 §5): both windows burn over ``rate``."""

    name: str
    long_s: int
    short_s: int
    #: 1 uses the budget up in exactly 28 days.
    rate: float
    severity: str
    #: The long window is read in steps of this, to keep the query small.
    step_s: int = MINUTE_S


#: The SRE Workbook's budget shares (2% in 1 h, 5% in 6 h), over 28 days instead of 30.
BURN_LEVELS: Final[tuple[BurnLevel, ...]] = (
    BurnLevel("fast", HOUR_S, 5 * MINUTE_S, 0.02 * WINDOW_S / HOUR_S, "high"),
    BurnLevel("medium", 6 * HOUR_S, 30 * MINUTE_S, 0.05 * WINDOW_S / (6 * HOUR_S), "high"),
    BurnLevel("slow", 3 * 86_400, 6 * HOUR_S, 1.0, "warning", 5 * MINUTE_S),
)
#: How long a burn must hold before it alerts: a detector of the same failure
#: opens its case first, and the burn is then held back behind it.
BURN_FOR_S: Final = 5 * MINUTE_S


def good_query(signal: Signal) -> str:
    """1 when the service is good, 0 when it is bad, nothing when that is unknown."""
    if signal.kind == "availability":
        return f"({value_query(signal)} >= bool 1)"
    if signal.kind == "topic":
        limit = (signal.limit_s or MIN_IDLE_S) // MINUTE_S
        offsets = _offsets(signal.topic)
        # Known only where the offsets were already read when the window began.
        moved = f"(sum(increase({offsets}[{limit}m])) > bool 0)"
        return f"({moved} and count({offsets} offset {limit}m))"
    # A stopped container leaves no series: bad while the collector reports others.
    return f"(({value_query(signal)} <= bool {SEEN_S}) or 0 * {CONTAINERS_SEEN})"


def _failed_share(signal: Signal, window: str) -> str:
    """The share of requests that failed. No good series at all means every one did."""
    good = f"(sum(increase({signal.good_query}[{window}])) or vector(0))"
    return f"1 - {good} / sum(increase({signal.total_query}[{window}]))"


def bad_since_query(signal: Signal, target_bp: int, seconds: int) -> str:
    """Returns a series when the last ``seconds`` held any bad minute, or too many failures."""
    minutes = max(1, seconds // MINUTE_S)
    if signal.counted:
        share = _failed_share(signal, f"{max(2, minutes)}m")
        return f"{share} > {(10_000 - target_bp) / 10_000:.6g}"
    return f"min_over_time({good_query(signal)}[{minutes}m:1m]) < 1"


def _burn_expr(signal: Signal, level: BurnLevel, limit: float) -> str:
    windows = ((level.long_s, level.step_s), (level.short_s, MINUTE_S))
    spans = [(f"[{w // 60}m:{step // 60}m]", w // step) for w, step in windows]
    if signal.counted:
        parts = [f"{_failed_share(signal, f'{w // 60}m')} > {limit:.6g}" for w, _ in windows]
        # One failure on a quiet service is not a burn.
        parts.append(
            f"sum(increase({signal.total_query}[{level.long_s // 60}m])) >= {MIN_REQUESTS}"
        )
        known = f"({value_query(signal)})"
    else:
        known = good_query(signal)
        parts = [f"1 - avg_over_time({known}{span}) > {limit:.6g}" for span, _ in spans]
    # A window that is mostly unknown says nothing.
    parts += [f"count_over_time({known}{span}) >= {steps / 2:g}" for span, steps in spans]
    return " and ".join(f"({p})" for p in parts)


def burn_id(signal: Signal) -> str:
    """What the ids of this target's burn alerts start with."""
    return f"budget-burn/{signal.service}.{signal.measure}."


@dataclass(frozen=True, slots=True)
class BurnAlert:
    level: BurnLevel
    #: ``None`` when it can't work yet or ever; ``left_out`` says why.
    detector: SignalDetector | None
    left_out: str = ""


def burn_alerts(signal: Signal, target_bp: int, *, since: int, now: int) -> list[BurnAlert]:
    """The burn alerts a target gets, as detectors, and the ones it can't have."""
    service = signal.service
    out = []
    for level in BURN_LEVELS:
        limit = level.rate * (10_000 - target_bp) / 10_000
        if signal.kind == "logs":
            out.append(BurnAlert(level, None, "log lines are watched by the log silence detector"))
            continue
        if limit >= 1:
            most = 10_000 / (10_000 - target_bp)
            why = f"can't happen: a total outage uses this budget only {most:.1f} times too fast"
            out.append(BurnAlert(level, None, why))
            continue
        if now - since < level.long_s:
            out.append(BurnAlert(level, None, "starts once the service has been seen that long"))
            continue
        out.append(
            BurnAlert(
                level,
                SignalDetector(
                    id=burn_id(signal) + level.name,
                    cls="budget_burn",
                    subject=service,
                    engine="prometheus",
                    expr=_burn_expr(signal, level, limit),
                    for_s=BURN_FOR_S,
                    severity=level.severity,
                    summary=f"{service}: using its error budget "
                    + (f"over {level.rate:.1f} times too fast" if level.rate > 1 else "too fast"),
                    measured={
                        "target": percent(target_bp),
                        "windows": f"{level.long_s // HOUR_S} h and {level.short_s // 60} min",
                    },
                    enabled=True,
                    service=service,
                ),
            )
        )
    return out


def lookback(signal: Signal) -> int:
    """How many minutes before the first one are needed to judge it."""
    return (signal.limit_s or 0) // MINUTE_S


def classify(
    signal: Signal,
    values: Sequence[float | None],
    collector: Sequence[float | None] | None = None,
) -> list[bool | None]:
    """Each minute good, bad or unknown. The first :func:`lookback` values only give context."""
    known = [None if v is None or v != v else v for v in values]  # noqa: PLR0124 — NaN
    if signal.kind == "availability":
        return [None if v is None else v >= 1 for v in known]
    if signal.kind == "running":
        seen = collector if collector is not None else [None] * len(known)
        return [
            v <= SEEN_S if v is not None else (False if c else None)
            for v, c in zip(known, seen, strict=True)
        ]
    return _fresh(progress(signal, known, collector), lookback(signal))


def progress(
    signal: Signal,
    values: Sequence[float | None],
    collector: Sequence[float | None] | None = None,
) -> list[float | None]:
    """What happened in each minute: 0 is silence, None is unknown."""
    if signal.kind == "logs":  # no lines is silence while other services logged
        seen = collector if collector is not None else [None] * len(values)
        return [
            v if v is not None else (0.0 if c else None) for v, c in zip(values, seen, strict=True)
        ]
    # A topic's offsets: any change is progress, a fall too (it was created again).
    out: list[float | None] = []
    before: float | None = None
    for value in values:
        out.append(None if value is None or before is None else float(value != before))
        before = value if value is not None else before
    return out


def _fresh(values: Sequence[float | None], limit: int) -> list[bool | None]:
    """Good within ``limit`` minutes of progress; bad only when all of them are known."""
    out: list[bool | None] = []
    moved = gap = -1
    for i, value in enumerate(values):
        if value is None:
            gap = i
        elif value > 0:
            moved = i
        if i < limit:
            continue
        out.append(True if moved > i - limit else (None if gap > i - limit else False))
    return out


def freshness_limit(kind: Kind, per_minute: Sequence[float | None]) -> int | str:
    """The limit measured from the normal quiet runs, in seconds, or why there is none."""
    size = STEP_S // MINUTE_S
    steps: list[float | None] = []
    for at in range(0, len(per_minute) // size * size, size):
        known = [v for v in per_minute[at : at + size] if v is not None]
        steps.append(sum(known) if known else None)
    return quiet_limit(steps, MIN_SILENCE_S if kind == "logs" else MIN_IDLE_S)


@dataclass(frozen=True, slots=True)
class Hour:
    """One stored hour: how many of its minutes were good and unknown, and which were bad."""

    start: int
    good: int
    unknown: int
    bad_minutes: tuple[int, ...]
    #: Requests: how many failed, and ``good`` is how many didn't.
    failed: int | None = None

    @property
    def bad(self) -> int:
        return len(self.bad_minutes) if self.failed is None else self.failed

    @property
    def known_min(self) -> int:
        return 60 - self.unknown


def hours(start: int, minutes: Minutes) -> list[Hour]:
    """``minutes`` from ``start`` (a whole hour) as whole hours."""
    out = []
    for at in range(0, len(minutes) // 60 * 60, 60):
        chunk = minutes[at : at + 60]
        out.append(
            Hour(
                start=start + at * MINUTE_S,
                good=sum(m is True for m in chunk),
                unknown=sum(m is None for m in chunk),
                bad_minutes=tuple(i for i, m in enumerate(chunk) if m is False),
            )
        )
    return out


def request_hours(
    start: int,
    good: Sequence[float | None],
    total: Sequence[float | None],
    seen: Sequence[float | None],
) -> list[Hour]:
    """Hourly counts from ``start``; ``seen`` says, per minute, whether they were measured."""
    out = []
    for i, (ok, every) in enumerate(zip(good, total, strict=True)):
        # Prometheus extrapolates at a window's edges, so the counts aren't whole.
        count = round(every) if every is not None and every == every else 0  # noqa: PLR0124 — NaN
        fine = min(count, round(ok)) if ok is not None and ok == ok else 0  # noqa: PLR0124 — NaN
        unknown = sum(v is None for v in seen[i * 60 : i * 60 + 60])
        out.append(Hour(start + i * HOUR_S, fine, unknown, (), count - fine))
    return out


@dataclass(frozen=True, slots=True)
class Proposal:
    """What the history achieved, and the target it supports (``None``: the reason why not)."""

    good: int
    bad: int
    unknown: int
    target_bp: int | None
    reason: str


def propose(minutes: Minutes) -> Proposal:
    """The highest ladder target the measured minutes met, never one above it."""
    good = sum(m is True for m in minutes)
    bad = sum(m is False for m in minutes)
    return _propose(good, bad, len(minutes) - good - bad, good + bad)


def propose_requests(found: Sequence[Hour]) -> Proposal:
    """The same for requests, once there are enough of them."""
    good, bad = sum(h.good for h in found), sum(h.bad for h in found)
    unknown = sum(h.unknown for h in found)
    known_min = sum(h.known_min for h in found)
    if known_min >= MIN_HISTORY_MIN and good + bad < MIN_HISTORY_REQUESTS:
        reason = f"only {good + bad} requests measured; a proposal needs {MIN_HISTORY_REQUESTS}"
        return Proposal(good, bad, unknown, None, reason)
    return _propose(good, bad, unknown, known_min)


def _propose(good: int, bad: int, unknown: int, known_min: int) -> Proposal:
    known = good + bad
    if known_min < MIN_HISTORY_MIN:
        days = known_min / 1440
        reason = f"only {days:.1f} days measured; a proposal needs {MIN_HISTORY_MIN // 1440}"
        return Proposal(good, bad, unknown, None, reason)
    for bp in LADDER_BP:
        if good * 10_000 >= bp * known:
            return Proposal(good, bad, unknown, bp, "")
    of = "time" if known == known_min else "requests"
    reason = f"good {percent(good * 10_000 // known)} of the {of}, under the lowest target offered"
    return Proposal(good, bad, unknown, None, reason)


def parse_target(text: str) -> int:
    """``99.5`` or ``99.5%`` as basis points; refuses what one-minute steps can't measure."""
    try:
        value = Decimal(text.strip().removesuffix("%").strip()) * 100
    except InvalidOperation:
        value = Decimal(0)
    if not value.is_finite() or value != value.to_integral_value():
        raise DomainValidationError(  # noqa: TRY003
            "write the target as a percentage with up to two decimals, such as 99.5"
        )
    if not MIN_TARGET_BP <= value <= MAX_TARGET_BP:
        raise DomainValidationError(  # noqa: TRY003
            f"pick a target from {percent(MIN_TARGET_BP)} to {percent(MAX_TARGET_BP)}: "
            "a tighter one can't be measured minute by minute"
        )
    return int(value)


def percent(bp: int) -> str:
    """``9950`` → ``99.5%``."""
    whole, part = divmod(bp, 100)
    return f"{whole}.{part:02d}".rstrip("0").rstrip(".") + "%"


@dataclass(frozen=True, slots=True)
class Budget:
    """A target's budget over the 28 days, in minutes or in requests, from the stored hours."""

    target_bp: int
    good: int
    bad: int
    unknown: int
    #: The last 24 stored hours, for how fast the budget is going now.
    recent_good: int
    recent_bad: int
    #: How much of the 28 days was measured.
    known_min: int
    #: Requests, not minutes: ``unknown`` is still minutes.
    counted: bool = False

    @property
    def allowed(self) -> float:
        """For minutes, of the whole 28 days; for requests, of those seen so far."""
        whole = self.good + self.bad if self.counted else WINDOW_MIN
        return whole * (10_000 - self.target_bp) / 10_000

    @property
    def left(self) -> float:
        """Negative once it is spent."""
        return self.allowed - self.bad

    @property
    def left_if_unknown_was_bad(self) -> float:
        return self.left - self.unknown

    @property
    def achieved(self) -> str | None:
        known = self.good + self.bad
        # Rounded down: 99.999% achieved with a bad minute is never "100%".
        return percent(self.good * 10_000 // known) if known else None

    @property
    def met(self) -> bool:
        return self.good * 10_000 >= self.target_bp * (self.good + self.bad)

    @property
    def days(self) -> float:
        """Days actually measured, of the 28."""
        return self.known_min / 1440

    @property
    def burn(self) -> float | None:
        """1 uses the budget up in exactly 28 days; ``None`` when nothing was measured."""
        known = self.recent_good + self.recent_bad
        if not known:
            return None
        return (self.recent_bad / known) / ((10_000 - self.target_bp) / 10_000)


def budget(target_bp: int, stored: Iterable[Hour]) -> Budget:
    rows = sorted(stored, key=lambda h: h.start)
    recent = [h for h in rows if h.start > rows[-1].start - 86_400]
    return Budget(
        target_bp=target_bp,
        good=sum(h.good for h in rows),
        bad=sum(h.bad for h in rows),
        unknown=sum(h.unknown for h in rows),
        recent_good=sum(h.good for h in recent),
        recent_bad=sum(h.bad for h in recent),
        known_min=sum(h.known_min for h in rows),
        counted=any(h.failed is not None for h in rows),
    )


def bad_hours(target_bp: int, stored: Iterable[Hour]) -> list[Hour]:
    """Request hours that failed more than the target allows, oldest first."""
    return [
        h
        for h in sorted(stored, key=lambda h: h.start)
        if h.bad * 10_000 > (10_000 - target_bp) * (h.good + h.bad)
    ]


def bad_periods(stored: Iterable[Hour]) -> list[tuple[int, int]]:
    """Consecutive bad minutes as ``(start, end)`` in epoch seconds, oldest first."""
    out: list[tuple[int, int]] = []
    for hour in sorted(stored, key=lambda h: h.start):
        for minute in hour.bad_minutes:
            at = hour.start + minute * MINUTE_S
            if out and out[-1][1] == at:
                out[-1] = (out[-1][0], at + MINUTE_S)
            else:
                out.append((at, at + MINUTE_S))
    return out


__all__ = [
    "BURN_LEVELS",
    "CONTAINERS_QUERY",
    "HOUR_S",
    "MINUTE_S",
    "PROBES_QUERY",
    "REQUESTS_QUERY",
    "TOPICS_QUERY",
    "WINDOW_DAYS",
    "WINDOW_S",
    "Budget",
    "BurnAlert",
    "BurnLevel",
    "Hour",
    "Kind",
    "Proposal",
    "Signal",
    "bad_hours",
    "bad_periods",
    "bad_since_query",
    "budget",
    "burn_alerts",
    "burn_id",
    "classify",
    "collector_query",
    "freshness_limit",
    "good_query",
    "hourly_query",
    "hours",
    "lookback",
    "parse_selector",
    "parse_target",
    "percent",
    "progress",
    "propose",
    "propose_requests",
    "request_hours",
    "request_signals",
    "value_query",
]
