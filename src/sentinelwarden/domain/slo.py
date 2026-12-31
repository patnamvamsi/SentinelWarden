"""Reliability targets and error budgets (ADR-0037, WP-411). Pure.

A service's time is cut into minutes. Each is good, bad or **unknown**:

- *availability*: the HTTP probe succeeded. A failed probe is an explicit 0,
  so a missing sample means the prober was down: unknown.
- *running*: the container was seen recently. A container that stops leaves
  no sample at all, so a missing one is bad while the collector still reports
  other containers, and unknown when it reports none.

The budget is what the target allows to be bad over 28 days. Unknown time is
never counted as good: it is reported beside the budget, with what would be
left had all of it been bad.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Final, Literal

from sentinelwarden.domain.errors import DomainValidationError
from sentinelwarden.domain.signal_detectors import SignalDetector, is_label_value

Measure = Literal["availability", "running"]
MEASURES: Final[tuple[Measure, ...]] = ("availability", "running")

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

#: Per minute: True good, False bad, None unknown.
Minutes = Sequence[bool | None]


def value_query(measure: Measure, service: str) -> str:
    """The PromQL whose value says how ``service`` was at one instant."""
    if not is_label_value(service):
        raise DomainValidationError(f"not a service label: {service!r}")  # noqa: TRY003
    if measure == "availability":  # with several probes, all of them have to succeed
        return f'min(probe_success{{service="{service}"}})'
    return f'time() - max(container_last_seen{{service="{service}"}})'


#: Whether the container collector reported anything at all.
CONTAINERS_SEEN: Final = "count(container_last_seen)"
#: Which services have each signal, seen at any time in the last week.
SERVICES_QUERY: Final[Mapping[Measure, str]] = {
    "availability": 'count by (service) (last_over_time(probe_success{service!=""}[7d]))',
    "running": 'count by (service) (last_over_time(container_last_seen{service!=""}[7d]))',
}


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


def good_query(measure: Measure, service: str) -> str:
    """1 when ``service`` is good, 0 when it is bad, nothing when that is unknown."""
    if measure == "availability":
        return f"({value_query(measure, service)} >= bool 1)"
    # A stopped container leaves no series: bad while the collector reports others.
    return f"(({value_query(measure, service)} <= bool {SEEN_S}) or 0 * {CONTAINERS_SEEN})"


def bad_since_query(measure: Measure, service: str, seconds: int) -> str:
    """Returns a series when any minute of the last ``seconds`` was bad."""
    minutes = max(1, seconds // MINUTE_S)
    return f"min_over_time({good_query(measure, service)}[{minutes}m:1m]) < 1"


def burn_id(measure: Measure, service: str) -> str:
    """What the ids of this target's burn alerts start with."""
    return f"budget-burn/{service}.{measure}."


@dataclass(frozen=True, slots=True)
class BurnAlert:
    level: BurnLevel
    #: ``None`` when it can't work yet or ever; ``left_out`` says why.
    detector: SignalDetector | None
    left_out: str = ""


def burn_alerts(
    measure: Measure, service: str, target_bp: int, *, since: int, now: int
) -> list[BurnAlert]:
    """The burn alerts a target gets, as detectors, and the ones it can't have."""
    out = []
    good = good_query(measure, service)
    for level in BURN_LEVELS:
        limit = level.rate * (10_000 - target_bp) / 10_000
        if limit >= 1:
            most = 10_000 / (10_000 - target_bp)
            why = f"can't happen: a total outage uses this budget only {most:.1f} times too fast"
            out.append(BurnAlert(level, None, why))
            continue
        if now - since < level.long_s:
            out.append(BurnAlert(level, None, "starts once the service has been seen that long"))
            continue
        windows = ((level.long_s, level.step_s), (level.short_s, MINUTE_S))
        spans = [(f"[{w // 60}m:{step // 60}m]", w // step) for w, step in windows]
        parts = [f"1 - avg_over_time({good}{span}) > {limit:.6g}" for span, _ in spans]
        # A window that is mostly unknown says nothing.
        parts += [f"count_over_time({good}{span}) >= {steps / 2:g}" for span, steps in spans]
        out.append(
            BurnAlert(
                level,
                SignalDetector(
                    id=burn_id(measure, service) + level.name,
                    cls="budget_burn",
                    subject=service,
                    engine="prometheus",
                    expr=" and ".join(f"({p})" for p in parts),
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


def classify(
    measure: Measure, values: Sequence[float | None], collector: Sequence[float | None]
) -> list[bool | None]:
    """Each minute good, bad or unknown. ``collector`` matters to *running* only."""
    if measure == "availability":
        return [None if v is None or v != v else v >= 1 for v in values]  # noqa: PLR0124 — NaN
    out: list[bool | None] = []
    for age, seen in zip(values, collector, strict=True):
        if age is not None and age == age:  # noqa: PLR0124 — NaN
            out.append(age <= SEEN_S)
        else:
            out.append(False if seen else None)
    return out


@dataclass(frozen=True, slots=True)
class Hour:
    """One stored hour: how many of its minutes were good and unknown, and which were bad."""

    start: int
    good: int
    unknown: int
    bad_minutes: tuple[int, ...]

    @property
    def bad(self) -> int:
        return len(self.bad_minutes)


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


@dataclass(frozen=True, slots=True)
class Proposal:
    """What the history achieved, and the target it supports (``None``: the reason why not)."""

    good: int
    bad: int
    unknown: int
    target_bp: int | None
    reason: str


def propose(minutes: Minutes) -> Proposal:
    """The highest ladder target the measured history met, never one above it."""
    good = sum(m is True for m in minutes)
    bad = sum(m is False for m in minutes)
    unknown = len(minutes) - good - bad
    known = good + bad
    if known < MIN_HISTORY_MIN:
        days = known / 1440
        reason = f"only {days:.1f} days measured; a proposal needs {MIN_HISTORY_MIN // 1440}"
        return Proposal(good, bad, unknown, None, reason)
    for bp in LADDER_BP:
        if good * 10_000 >= bp * known:
            return Proposal(good, bad, unknown, bp, "")
    reason = f"good {percent(good * 10_000 // known)} of the time, under the lowest target offered"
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
    """A target's budget over the 28 days, in minutes, from the stored hours."""

    target_bp: int
    good: int
    bad: int
    unknown: int
    #: The last 24 stored hours, for how fast the budget is going now.
    recent_good: int
    recent_bad: int

    @property
    def allowed(self) -> float:
        return WINDOW_MIN * (10_000 - self.target_bp) / 10_000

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
        return (self.good + self.bad) / 1440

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
    )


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
    "CONTAINERS_SEEN",
    "HOUR_S",
    "MEASURES",
    "MINUTE_S",
    "SERVICES_QUERY",
    "WINDOW_DAYS",
    "WINDOW_S",
    "Budget",
    "BurnAlert",
    "BurnLevel",
    "Hour",
    "Measure",
    "Proposal",
    "bad_periods",
    "bad_since_query",
    "budget",
    "burn_alerts",
    "burn_id",
    "classify",
    "good_query",
    "hours",
    "parse_target",
    "percent",
    "propose",
    "value_query",
]
