"""Repeated manual fixes (ADR-0039): the same recovery done by hand again and again. Pure.

A **fix** is the ordered steps that recovered a real incident. It counts as
done **by hand** unless verified runbook steps carried out every one of them.
Incidents with the same steps in the same order are one fix, whatever caused
them: a person did the same work each time.

Nothing is estimated. An incident without a recorded recovery is counted as
that, and the time shown is how long the incidents were open, which is not the
time someone spent on them.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from statistics import median_low
from typing import Final, Literal

from sentinelwarden.domain.recovery import RECOVERY_KINDS
from sentinelwarden.domain.runbook_mine import MIN_RECURRENCES, Recurrence, artifact_id

Steps = tuple[tuple[str, str], ...]
#: What is left before the product can propose a fix itself.
Next = Literal["live", "ready", "checking", "counting", "no_cause"]
#: A fix done by hand this often is listed.
REPEATED: Final = 2


@dataclass(frozen=True, slots=True)
class Incident:
    """One resolved incident, with what a person recorded and what a runbook did."""

    case_id: str
    opened_ts: int
    resolved_ts: int
    #: ``(kind, target service)`` in order.
    recorded: Steps = ()
    #: The runbook steps carried out and verified.
    by_runbook: Steps = ()
    drill: bool = False
    false_alarm: bool = False

    @property
    def steps(self) -> Steps:
        return self.recorded or self.by_runbook

    @property
    def by_hand(self) -> bool:
        return bool(Counter(self.recorded) - Counter(self.by_runbook))


@dataclass(frozen=True, slots=True)
class Draft:
    """The state of the runbook distilled for one cause and these steps."""

    active: bool
    #: Why it can't be deployed yet; empty when it can.
    problems: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Fix:
    steps: Steps
    by_hand: int
    by_runbook: int
    #: The incidents it was done by hand in, newest first.
    cases: tuple[str, ...]
    #: How long those incidents were open, in seconds.
    open_total_s: int
    open_typical_s: int
    last_ts: int
    next: Next
    why: str

    @property
    def what(self) -> str:
        """``restarted feed, then started consumer``."""
        return ", then ".join(f"{RECOVERY_KINDS.get(k, k)} {t}" for k, t in self.steps)

    def as_dict(self) -> dict[str, object]:
        return {**asdict(self), "what": self.what}


@dataclass(frozen=True, slots=True)
class ToilReport:
    #: Fixes done by hand at least :data:`REPEATED` times, the most frequent first.
    fixes: tuple[Fix, ...]
    #: Real incidents resolved in the window: no drills and no false alarms.
    incidents: int
    #: Of those: fixed by hand, fixed by a runbook, and with no fix recorded.
    by_hand: int
    by_runbook: int
    not_recorded: int
    #: Left out of every number above.
    drills: int
    false_alarms: int

    def as_dict(self) -> dict[str, object]:
        return {**asdict(self), "fixes": [f.as_dict() for f in self.fixes]}


def _next(
    steps: Steps, confirmed: Mapping[str, int], drafts: Mapping[str, Draft]
) -> tuple[Next, str]:
    """How far the fix is from being proposed by a runbook, from its furthest cause."""
    found = [d for h in confirmed if (d := drafts.get(artifact_id(h, steps))) is not None]
    if any(d.active for d in found):
        return "live", "a runbook proposes this fix when its cause is found"
    if any(not d.problems for d in found):
        return "ready", "a runbook is drafted and passed its check; an administrator can deploy it"
    if found:
        return "checking", f"a runbook is drafted, but {'; '.join(found[0].problems)}"
    if confirmed:
        n = max(confirmed.values())
        if n >= MIN_RECURRENCES:
            return "counting", "enough incidents have the same confirmed cause; a draft is due"
        return "counting", (
            f"{n} of the {MIN_RECURRENCES} incidents a runbook needs have the same confirmed cause"
        )
    return "no_cause", (
        "no alert incident with this fix has a cause a person confirmed, "
        "so no runbook can be drafted"
    )


def report(
    incidents: Iterable[Incident],
    *,
    recurrences: Sequence[Recurrence] = (),
    drafts: Mapping[str, Draft] | None = None,
) -> ToilReport:
    """``recurrences`` and ``drafts`` (by artifact) are what the runbook miner has, all time."""
    every = list(incidents)
    real = [i for i in every if not i.drill and not i.false_alarm]
    groups: dict[Steps, list[Incident]] = {}
    for i in real:
        if i.steps:
            groups.setdefault(i.steps, []).append(i)
    fixes = [
        _fix(steps, group, recurrences, drafts or {})
        for steps, group in groups.items()
        if sum(i.by_hand for i in group) >= REPEATED
    ]
    fixes.sort(key=lambda f: (-f.by_hand, -f.open_total_s, f.steps))
    return ToilReport(
        fixes=tuple(fixes),
        incidents=len(real),
        by_hand=sum(i.by_hand for i in real),
        by_runbook=sum(bool(i.steps) and not i.by_hand for i in real),
        not_recorded=sum(not i.steps for i in real),
        drills=sum(i.drill for i in every),
        false_alarms=sum(i.false_alarm and not i.drill for i in every),
    )


def _fix(
    steps: Steps,
    group: Collection[Incident],
    recurrences: Sequence[Recurrence],
    drafts: Mapping[str, Draft],
) -> Fix:
    manual = sorted((i for i in group if i.by_hand), key=lambda i: (-i.resolved_ts, i.case_id))
    took = [max(0, i.resolved_ts - i.opened_ts) for i in manual]
    confirmed = Counter(r.hypothesis for r in recurrences if r.steps == steps)
    state, why = _next(steps, confirmed, drafts)
    return Fix(
        steps=steps,
        by_hand=len(manual),
        by_runbook=len(group) - len(manual),
        cases=tuple(i.case_id for i in manual),
        open_total_s=sum(took),
        open_typical_s=median_low(took),
        last_ts=manual[0].resolved_ts,
        next=state,
        why=why,
    )


__all__ = ["REPEATED", "Draft", "Fix", "Incident", "Next", "Steps", "ToilReport", "report"]
