"""Capacity forecasts (ADR-0038): when a resource runs out, from its own history.

Every resource is one number, the share used of a real limit. Two questions
are asked of it, by calculation only:

- **Running out** (:func:`forecast`): from the highest value of each day, so a
  daily rhythm isn't growth. The growth is the median of the slopes between
  every two of the last 7 days (Theil-Sen), so one odd day hardly moves it, and
  the 10th and 90th percentile of the same slopes give the range.
- **Filling now** (:func:`filling`): from the last 6 hours, for what fills
  faster than a day can show.

The rules and their numbers were tried on simulated data; ADR-0038 has the
results. All of them are provisional. Pure.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final, Literal, get_args

from sentinelwarden.domain.signal_detectors import SignalDetector

Kind = Literal["disk", "connections", "memory", "redis", "kafka"]
KINDS: Final[tuple[Kind, ...]] = get_args(Kind)
Warning_ = Literal["running_out", "filling_up"]
#: One series: its labels and its values, a step apart.
Series = Sequence[tuple[Mapping[str, str], Sequence[float | None]]]

DAY_S: Final = 86_400
HOUR_S: Final = 3600
FIT_DAYS: Final = 7
MIN_DAYS: Final = 5
#: How far back a level counts as seen before.
PEAK_DAYS: Final = 28
WARN_DAYS: Final = 14
#: A warning that fired lasts until the date is further away than this.
CLEAR_DAYS: Final = 21
FILL_HOURS: Final = 6
FILL_HISTORY_H: Final = 7 * 24
MIN_FILL_HISTORY_H: Final = 72
FILL_SHARE: Final = 0.8
FILL_ABOVE: Final = 0.05
FILL_WITHIN_H: Final = 24
#: Above this a warning that fired stays, even when it no longer grows.
FULL_SHARE: Final = 0.95
#: No date is given further away than this.
_FAR_DAYS: Final = 3650.0

_FS: Final = 'fstype!~"tmpfs|ramfs|devtmpfs|overlay|squashfs|iso9660|nsfs|autofs|fuse.*"'
_NO_LIMIT_BYTES: Final = "1e15"  # cgroup v2 reports "no limit" as a huge number
_LIMIT: Final = 'container_spec_memory_limit_bytes{service!=""}'

#: The share used now, one series for each resource.
SHARE_QUERY: Final[Mapping[Kind, str]] = {
    "disk": (
        "max by (instance, device, mountpoint) ("
        f"(1 - node_filesystem_avail_bytes{{{_FS}}} / (node_filesystem_size_bytes{{{_FS}}} > 0)) "
        f"unless (node_filesystem_readonly{{{_FS}}} == 1))"
    ),
    "connections": (
        "sum by (instance) (pg_stat_database_numbackends) "
        "/ on (instance) max by (instance) (pg_settings_max_connections)"
    ),
    "memory": (
        'max by (service) (container_memory_working_set_bytes{service!=""} '
        f"/ ({_LIMIT} > 0 < {_NO_LIMIT_BYTES}))"
    ),
    "redis": ("max by (instance) (redis_memory_used_bytes / (redis_memory_max_bytes > 0))"),
    # What a group hasn't read, of what the topic still holds. At 1 the next
    # messages Kafka deletes were never read. A topic that never deleted has no end.
    "kafka": (
        "max by (consumergroup, topic) ("
        "clamp_min(max by (consumergroup, topic, partition) (kafka_consumergroup_lag), 0) "
        "/ on (topic, partition) group_left () "
        "(max by (topic, partition) (kafka_topic_partition_current_offset "
        "- (kafka_topic_partition_oldest_offset > 0)) > 0))"
    ),
}
#: Resources that are there but have no limit to run into.
NO_LIMIT_QUERY: Final[Mapping[Kind, str]] = {
    "memory": f"(max by (service) ({_LIMIT}) == 0) or (max by (service) ({_LIMIT}) >= 1e15)",
    "redis": "max by (instance) (redis_memory_max_bytes) == 0",
}
NO_LIMIT_REASON: Final[Mapping[Kind, str]] = {
    "memory": "the container has no memory limit",
    "redis": "maxmemory isn't set",
}
_ADDRESS: Final = re.compile(r"\d+(?:\.\d+){3}(?::\d+)?$")
#: Kinds an exporter reports for a whole host or server, told apart by ``instance``.
_HOSTED: Final[frozenset[Kind]] = frozenset({"disk", "connections", "redis"})


def daily_query(kind: Kind) -> str:
    """The highest share of the day that ends at each step; nothing for a day half measured."""
    window = f"({SHARE_QUERY[kind]})[1d:5m]"
    return f"max_over_time({window}) and count_over_time({window}) >= 144"


Key = tuple[str, str]


def several(series: Series) -> bool:
    """Whether more than one exporter reports now, so the instance has to be named."""
    return len({labels.get("instance", "") for labels, _ in series}) > 1


def key(kind: Kind, labels: Mapping[str, str], *, hosts: bool) -> Key | None:
    """``(host, name)`` of what a series is about. The host stays empty while there is one:
    an exporter's address changes when its container does, and that isn't a new disk."""
    host = labels.get("instance", "") if hosts and kind in _HOSTED else ""
    match kind:
        case "disk":
            name = labels.get("mountpoint", "")
        case "memory":
            name = labels.get("service", "")
        case "kafka":
            group, topic = labels.get("consumergroup", ""), labels.get("topic", "")
            name = f"{group}/{topic}" if group and topic else ""
        case "connections":
            name = "postgres"
        case _:
            name = "redis"
    return (host, name) if name else None


def fold(kind: Kind, series: Series, *, hosts: bool) -> dict[Key, list[float | None]]:
    """The series by resource; where several are one resource, the highest value counts."""
    out: dict[Key, list[float | None]] = {}
    for labels, values in series:
        found = key(kind, labels, hosts=hosts)
        if found is None:
            continue
        clean = [None if v is None or not math.isfinite(v) else v for v in values]
        before = out.get(found)
        out[found] = (
            clean
            if before is None
            else [
                max((v for v in pair if v is not None), default=None)
                for pair in zip(before, clean, strict=True)
            ]
        )
    return out


def one_mount_each(series: Series) -> Series:
    """A device mounted at several places is one disk: the shortest path names it."""
    best: dict[Key, str] = {}
    for labels, _ in series:
        device = (labels.get("instance", ""), labels.get("device", ""))
        mount = labels.get("mountpoint", "")
        if device not in best or (len(mount), mount) < (len(best[device]), best[device]):
            best[device] = mount
    return [
        (labels, values)
        for labels, values in series
        if best[labels.get("instance", ""), labels.get("device", "")]
        == labels.get("mountpoint", "")
    ]


@dataclass(frozen=True, slots=True)
class Forecast:
    """Days from the end of the last measured day until it is full."""

    early: float
    mid: float
    late: float
    #: The share it grows by per day.
    growth: float


def _slopes(points: Sequence[tuple[int, float]]) -> tuple[float, float, float]:
    """The 10th, 50th and 90th percentile of the slopes between every two points."""
    found = sorted(
        (b[1] - a[1]) / (b[0] - a[0]) for i, a in enumerate(points) for b in points[i + 1 :]
    )

    def at(q: float) -> float:
        return found[min(len(found) - 1, int(q * len(found)))]

    return at(0.1), at(0.5), at(0.9)


def _recent(days: Mapping[int, float], last: int, count: int) -> list[tuple[int, float]]:
    return [(d, days[d]) for d in range(last - count + 1, last + 1) if d in days]


def _until(left: float, growth: float) -> float:
    return min(_FAR_DAYS, max(0.0, left) / growth)


def forecast(days: Mapping[int, float], last: int) -> Forecast | str:
    """When it runs out, or why that can't be said. ``days``: the highest share by day
    number; ``last``: the last day that ended."""
    week = _recent(days, last, FIT_DAYS)
    if len(week) < MIN_DAYS:
        return f"only {len(week)} of the last {FIT_DAYS} days measured; a forecast needs {MIN_DAYS}"
    if last not in days:
        return "the last day wasn't measured"
    slow, mid, fast = _slopes(week)
    if slow <= 0:
        return "it isn't growing steadily"
    if days[last] < max(v for _, v in _recent(days, last, PEAK_DAYS)):
        return f"it was higher within the last {PEAK_DAYS} days and came down again"
    ago = next(d for d in (3, 4, 2, 5, 6, 1) if last - d in days)
    if (days[last] - days[last - ago]) / ago < mid / 2:
        return "it grew earlier this week but has slowed down"
    left = 1 - days[last]
    return Forecast(_until(left, fast), _until(left, mid), _until(left, slow), mid)


def runs_out(days: Mapping[int, float], last: int) -> bool:
    """Whether to warn: two days in a row said it is full within two weeks."""
    return all(
        isinstance(found, Forecast) and found.mid <= WARN_DAYS
        for found in (forecast(days, last), forecast(days, last - 1))
    )


def still_runs_out(days: Mapping[int, float], last: int) -> bool:
    """Whether a warning that fired goes on. Looser than :func:`runs_out`, so a
    day that is a little lower doesn't end it and start another."""
    week = _recent(days, last, FIT_DAYS)
    if len(week) < 2:  # noqa: PLR2004 — a slope needs two days; without them nothing is known
        return True
    if week[-1][1] >= FULL_SHARE:
        return True
    growth = _slopes(week)[1]
    return growth > 0 and _until(1 - week[-1][1], growth) <= CLEAR_DAYS


def _last_hours(values: Sequence[float | None]) -> list[tuple[int, float]]:
    recent = values[-FILL_HOURS - 1 :]
    return [(i, v) for i, v in enumerate(recent) if v is not None]


def filling(values: Sequence[float | None]) -> float | None:
    """Hours until it is full, when it fills faster than ever in the week; else ``None``.
    ``values``: one an hour, the last one now."""
    now = values[-1] if values else None
    recent = _last_hours(values)
    before = [v for v in values[: -FILL_HOURS - 1] if v is not None]
    if now is None or now < FILL_SHARE or len(recent) < FILL_HOURS:
        return None
    if len(before) + len(recent) < MIN_FILL_HISTORY_H or now <= max(before) + FILL_ABOVE:
        return None
    slow, mid, _ = _slopes(recent)
    if slow <= 0:
        return None
    left = max(0.0, 1 - now) / mid
    return left if left <= FILL_WITHIN_H else None


def still_filling(values: Sequence[float | None]) -> bool:
    """Whether a warning that fired goes on. What can't be read changes nothing."""
    now = values[-1] if values else None
    recent = _last_hours(values)
    if now is None or len(recent) < 2:  # noqa: PLR2004 — as above
        return True
    return now >= FULL_SHARE or (now >= FILL_SHARE and _slopes(recent)[1] > 0)


_WHAT: Final[Mapping[Kind, str]] = {
    "disk": "Disk",
    "connections": "Database connections",
    "memory": "Memory of",
    "redis": "Redis memory",
    "kafka": "Kafka backlog of",
}


def title(kind: Kind, host: str, name: str) -> str:
    """What a person calls it: ``Disk /data on 10.0.0.4:9100``."""
    what = _WHAT[kind] if kind in {"connections", "redis"} else f"{_WHAT[kind]} {name}"
    return f"{what} on {host}" if host else what


def case_service(kind: Kind, host: str, name: str) -> str:
    """What its case is about. A disk is the host's, and each disk gets its own case."""
    # An address would be masked in the case's identity, and two hosts be one case.
    host = re.sub(r"(?::\d+)?$", "", host).replace(".", "-") if _ADDRESS.match(host) else host
    if kind == "disk":
        return f"{host or 'host'}:{name}"
    if kind == "kafka":
        return name.partition("/")[0]
    return f"{name}@{host}" if host else name


def day_name(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%d")


def warning(  # noqa: PLR0913 — what the case says
    cls: Warning_,
    *,
    resource_id: str,
    kind: Kind,
    host: str,
    name: str,
    summary: str,
    measured: Mapping[str, object],
) -> SignalDetector:
    """The warning as a detector, so it enters the same intake as any other."""
    return SignalDetector(
        id=f"{cls.replace('_', '-')}/{resource_id}",
        cls=cls,
        subject=case_service(kind, host, name),
        engine="prometheus",
        expr=SHARE_QUERY[kind],
        for_s=0,
        severity="warning" if cls == "running_out" else "high",
        summary=f"{title(kind, host, name)}: {summary}",
        measured=dict(measured),
        enabled=True,
    )


def soonest(items: Iterable[tuple[float | None, float | None]]) -> list[int]:
    """The order to list in: the earliest date first, then the fullest."""
    rows = list(items)
    return sorted(
        range(len(rows)),
        key=lambda i: (rows[i][0] is None, rows[i][0] or 0.0, -(rows[i][1] or 0.0)),
    )


__all__ = [
    "DAY_S",
    "FILL_HISTORY_H",
    "HOUR_S",
    "KINDS",
    "NO_LIMIT_QUERY",
    "NO_LIMIT_REASON",
    "PEAK_DAYS",
    "SHARE_QUERY",
    "Forecast",
    "Key",
    "Kind",
    "Series",
    "case_service",
    "daily_query",
    "day_name",
    "filling",
    "fold",
    "forecast",
    "key",
    "one_mount_each",
    "runs_out",
    "several",
    "soonest",
    "still_filling",
    "still_runs_out",
    "title",
    "warning",
]
