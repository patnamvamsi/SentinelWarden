"""Scoring a resilience drill (ADR-0040): a failure a person causes on purpose. Pure.

A person says when they caused the failure and when it was over. The case that
opened in between says the rest: whether it was noticed in time, whether triage
gave it the right label, and whether the RCA named the real cause, which only a
person's recorded outcome can say.

Nothing here causes, stops or repairs anything.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Final, Literal

State = Literal["running", "ended", "cancelled"]
#: How one check went. ``unknown``: nothing recorded can say, so it doesn't count.
Mark = Literal["passed", "failed", "waiting", "unknown"]
Result = Literal["passed", "failed", "waiting", "cancelled"]

SpellTime = Callable[[float], str]

MIN_LIMIT_MIN: Final = 1
MAX_LIMIT_MIN: Final = 120
DEFAULT_LIMIT_MIN: Final = 15
#: A drill nobody ended stops collecting cases after this long.
MAX_RUN_S: Final = 86_400


@dataclass(frozen=True, slots=True)
class Drill:
    id: str
    service: str
    label: str
    limit_s: int
    state: State
    started_ts: int
    ended_ts: int | None = None

    @property
    def until_ts(self) -> int:
        """The last moment a case can still belong to it. An alert waits before it fires, so
        a failure that was short is given its whole limit."""
        end = self.started_ts + MAX_RUN_S if self.ended_ts is None else self.ended_ts
        return max(end, self.started_ts + self.limit_s)

    def covers(self, service: str | None, opened_ts: int) -> bool:
        return (
            self.state != "cancelled"
            and service == self.service
            and self.started_ts <= opened_ts <= self.until_ts
        )


@dataclass(frozen=True, slots=True)
class DrillCase:
    """What a case says about the drill it belongs to."""

    id: str
    opened_ts: int
    #: The label triage gave; ``None``: none.
    label: str | None
    triaged: bool
    resolved: bool
    #: A person recorded an outcome with the case (a ticket's outcome doesn't judge the cause).
    recorded: bool = False
    #: Whether the RCA's cause was the real one; ``None``: the RCA named none.
    cause: Literal["right", "wrong"] | None = None
    marked_drill: bool = True


@dataclass(frozen=True, slots=True)
class Check:
    name: Literal["noticed", "label", "cause"]
    mark: Mark
    text: str


@dataclass(frozen=True, slots=True)
class Score:
    result: Result
    checks: tuple[Check, ...]
    case_id: str | None
    #: How long until the case opened, in seconds.
    noticed_s: int | None
    #: How long the failure lasted, by the person's own start and end.
    lasted_s: int | None
    warning: str = ""


def the_case(drill: Drill, cases: Iterable[DrillCase]) -> DrillCase | None:
    """The first case with the expected label, or else the first."""
    found = sorted(cases, key=lambda c: (c.opened_ts, c.id))
    return next((c for c in found if c.label == drill.label), found[0] if found else None)


def score(drill: Drill, cases: Sequence[DrillCase], *, now: int, spell: SpellTime) -> Score:
    """``cases``: those the drill covers. ``spell`` words a number of seconds."""
    case = the_case(drill, cases)
    lasted = None if drill.ended_ts is None else drill.ended_ts - drill.started_ts
    if drill.state == "cancelled":
        return Score("cancelled", (), None, None, None)
    took = None if case is None else case.opened_ts - drill.started_ts
    checks = (_noticed(drill, took, now, spell), _label(drill, case, now), _cause(case, drill, now))
    marks = {c.mark for c in checks}
    result: Result = (
        "failed"
        if "failed" in marks
        else "waiting"
        if "waiting" in marks or drill.state == "running"
        else "passed"
    )
    warning = ""
    if case is not None and case.recorded and not case.marked_drill:
        warning = "its case was recorded as a real incident, so it counts as one elsewhere"
    return Score(result, checks, case.id if case else None, took, lasted, warning)


def _noticed(drill: Drill, took: int | None, now: int, spell: SpellTime) -> Check:
    limit = spell(drill.limit_s)
    if took is not None:
        if took <= drill.limit_s:
            return Check("noticed", "passed", f"a case opened after {spell(took)}")
        return Check("noticed", "failed", f"a case opened after {spell(took)}, not within {limit}")
    if now <= drill.started_ts + drill.limit_s:
        return Check("noticed", "waiting", f"no case yet; one should open within {limit}")
    return Check("noticed", "failed", f"no case opened within {limit}")


def _missed(name: Literal["label", "cause"], drill: Drill, now: int) -> Check:
    if now <= drill.started_ts + drill.limit_s:
        return Check(name, "waiting", "no case yet")
    return Check(name, "unknown", "no case to judge")


def _label(drill: Drill, case: DrillCase | None, now: int) -> Check:
    if case is None:
        return _missed("label", drill, now)
    if case.label == drill.label:
        return Check("label", "passed", f"triage called it {drill.label}")
    if case.label is not None:
        text = f"triage called it {case.label}, not {drill.label}"
        return Check("label", "failed", text)
    if not case.triaged and not case.resolved:
        return Check("label", "waiting", "triage hasn't finished")
    return Check("label", "failed", f"triage gave it no label; it was {drill.label}")


def _cause(case: DrillCase | None, drill: Drill, now: int) -> Check:
    if case is None:
        return _missed("cause", drill, now)
    if not case.resolved:
        return Check("cause", "waiting", "resolve the case with its outcome to judge the cause")
    if not case.recorded:
        return Check("cause", "unknown", "nobody recorded whether the cause was right")
    if case.cause == "right":
        return Check("cause", "passed", "the RCA named the real cause")
    if case.cause == "wrong":
        return Check("cause", "failed", "the RCA named the wrong cause")
    return Check("cause", "failed", "the RCA named no cause")


__all__ = [
    "DEFAULT_LIMIT_MIN",
    "MAX_LIMIT_MIN",
    "MIN_LIMIT_MIN",
    "Check",
    "Drill",
    "DrillCase",
    "Mark",
    "Result",
    "Score",
    "State",
    "score",
    "the_case",
]
