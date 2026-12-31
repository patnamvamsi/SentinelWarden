"""Post-incident reviews: the facts drafted from a case's record (ADR-0035, WP-401).

Pure. ``build_facts`` turns what is stored about a case into fixed sentences,
each with the evidence behind it; ``markdown`` renders a review. No model
writes any of it:

- a fact nobody recorded is a line that says "not recorded", never a guess;
- the start is when the case opened, and the review says that isn't
  necessarily when the failure began;
- the cause keeps the RCA's own verdict word. It is "confirmed" only when a
  person recorded it as the real one. The RCA's claims are model-written, so
  they aren't quoted: the checks are;
- people appear by what they did ("an approver"), never by name, and reasons
  they typed are left to the audit report.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final, Literal

from sentinelwarden.domain.errors import DomainValidationError
from sentinelwarden.domain.events import EventKind
from sentinelwarden.domain.model.event import Event
from sentinelwarden.domain.recovery import RECOVERY_KINDS

NOT_RECORDED: Final = "not recorded"
FACTS_VERSION: Final = 1
#: The longest answer or note a person can save.
MAX_TEXT: Final = 20_000

#: The drafted sections, in reading order. A note is kept per section, so a
#: person's text still fits after the facts are drafted again.
SECTIONS: Final[Mapping[str, str]] = {
    "summary": "Summary",
    "timeline": "Timeline",
    "cause": "Cause",
    "recovery": "Recovery",
    "stages": "Time to each stage",
    "helped": "What helped",
    "hindered": "What didn't help",
}
#: What only a person knows. Publishing needs an answer to both; "none" is one.
QUESTIONS: Final[Mapping[str, tuple[str, str]]] = {
    "impact": ("Customer impact", "Who was affected, how, and for how long?"),
    "lessons": ("Lessons", "What should change so this is less likely, or quicker to fix?"),
}

State = Literal["draft", "published"]


@dataclass(frozen=True, slots=True)
class Evidence:
    """A stored record a line rests on: a case, a proposal, or a trace of events."""

    kind: Literal["case", "proposal", "trace"]
    ref: str

    def as_dict(self) -> dict[str, str]:
        return {"kind": self.kind, "ref": self.ref}


@dataclass(frozen=True, slots=True)
class Line:
    text: str
    evidence: tuple[Evidence, ...] = ()
    at: str | None = None
    #: ``False``: the line says something was not recorded.
    recorded: bool = True

    def as_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "at": self.at,
            "recorded": self.recorded,
            "evidence": [e.as_dict() for e in self.evidence],
        }


@dataclass(frozen=True, slots=True)
class ReviewText:
    """A person's text: both answers, and a note beside any drafted section."""

    answers: Mapping[str, str] = field(default_factory=dict)
    notes: Mapping[str, str] = field(default_factory=dict)

    @classmethod
    def of(cls, answers: Mapping[str, str], notes: Mapping[str, str]) -> ReviewText:
        """Trimmed, known keys only, blanks dropped; a text too long to save is refused."""

        def keep(given: Mapping[str, str], known: Mapping[str, object]) -> dict[str, str]:
            kept = {k: given[k].replace("\r\n", "\n").strip() for k in known if k in given}
            if any(len(v) > MAX_TEXT for v in kept.values()):
                raise DomainValidationError(  # noqa: TRY003
                    f"keep each answer and note under {MAX_TEXT} characters"
                )
            return {k: v for k, v in kept.items() if v}

        return cls(keep(answers, QUESTIONS), keep(notes, SECTIONS))

    def unanswered(self) -> list[str]:
        return [title for key, (title, _) in QUESTIONS.items() if not self.answers.get(key)]

    def as_dict(self) -> dict[str, Any]:
        return {"answers": dict(self.answers), "notes": dict(self.notes)}


def duration(seconds: float) -> str:
    """``95`` → ``1 min 35 s``: at most two units."""
    left = max(0, int(seconds))
    parts = []
    for size, unit in ((86_400, "d"), (3_600, "h"), (60, "min"), (1, "s")):
        n, left = divmod(left, size)
        if n:
            parts.append(f"{n} {unit}")
    return " ".join(parts[:2]) or "0 s"


def _between(start: object, end: object) -> str | None:
    if not isinstance(start, str) or not isinstance(end, str):
        return None
    seconds = (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds()
    return duration(seconds) if seconds >= 0 else None


def _words(value: object) -> str:
    return str(value).replace("_", " ")


def _reason(why: object) -> str:
    return str(why or f"why is {NOT_RECORDED}").rstrip(".")


def _missing(what: str) -> Line:
    return Line(f"{what}: {NOT_RECORDED}.", recorded=False)


def latest_outcome(outcomes: Sequence[Mapping[str, Any]]) -> Mapping[str, Any]:
    """The last outcome recorded for the case (empty: none was)."""
    found = outcomes[-1].get("outcome") if outcomes else None
    return found if isinstance(found, Mapping) else {}


class _Draft:
    """One case's record, read section by section."""

    def __init__(  # noqa: PLR0913, PLR0917 — the parts of a case's record
        self,
        case: Mapping[str, Any],
        decision: object,
        rca: Sequence[Mapping[str, Any]],
        proposals: Sequence[Mapping[str, Any]],
        outcomes: Sequence[Mapping[str, Any]],
        events: Sequence[Event],
        related: Sequence[str],
    ) -> None:
        self.case = case
        self.decision: Mapping[str, Any] = decision if isinstance(decision, Mapping) else {}
        self.rca: Mapping[str, Any] = rca[-1] if rca else {}
        self.proposals = proposals
        self.outcome = latest_outcome(outcomes)
        self.events = events
        self.related = related
        self.here = (Evidence("case", str(case["id"])),)
        self.trace = (Evidence("trace", str(case["trace_id"])),)

    # -- small readings ----------------------------------------------------------------

    @property
    def cause(self) -> str | None:
        """The hypothesis the RCA supported, if it supported one."""
        if self.rca.get("outcome") != "SUPPORTED":
            return None
        step = self.rca.get("supported_by")
        return next((str(c["hypothesis"]) for c in self._checks() if c.get("step") == step), None)

    def _checks(self) -> list[Mapping[str, Any]]:
        checks = self.rca.get("checks") or []
        return [c for c in checks if isinstance(c, Mapping) and c.get("hypothesis")]

    def _triaged(self) -> Event | None:
        return next(
            (e for e in self.events if e.kind is EventKind.DECISION and e.payload.get("outcome")),
            None,
        )

    def _steps(self) -> list[tuple[Mapping[str, Any], Mapping[str, Any]]]:
        """Each proposal that was a runbook step, with the step."""
        return [(p, p["runbook_step"]) for p in self.proposals if p.get("runbook_step")]

    @staticmethod
    def _what(proposal: Mapping[str, Any]) -> str:
        """``service restart of proj-feed-1``: the kind, and the container it named."""
        payload = proposal.get("payload")
        dry = payload.get("dry_run") if isinstance(payload, Mapping) else None
        container = dry.get("container") if isinstance(dry, Mapping) else None
        kind = _words(proposal["kind"])
        return f"{kind} of {container}" if container else kind

    @staticmethod
    def _of(proposal: Mapping[str, Any]) -> tuple[Evidence, ...]:
        return (Evidence("proposal", str(proposal["id"])),)

    # -- sections ------------------------------------------------------------------------

    def summary(self) -> list[Line]:
        lines = []
        if self.outcome.get("drill"):
            lines.append(Line("This was a drill: the failure was caused on purpose.", self.here))
        if self.outcome.get("false_alarm"):
            lines.append(Line("Recorded as a false alarm: nothing was wrong.", self.here))
        service = self.case.get("service")
        lines.append(Line(f"Service: {service}.", self.here) if service else _missing("Service"))
        for what, key in (("Label", "classification"), ("Severity", "severity")):
            recorded, triaged = self.outcome.get(key), self.case.get(key)
            if recorded:
                lines.append(Line(f"{what}: {recorded}, recorded at resolution.", self.here))
            elif triaged:
                lines.append(
                    Line(f"{what}: {triaged}, from triage. No person recorded it.", self.here)
                )
            else:
                lines.append(_missing(what))
        opened, resolved = self.case.get("opened"), self.case.get("resolved")
        took = _between(opened, resolved)
        lines.append(
            Line(f"Duration: {took}, from the case opening to its resolution.", self.here)
            if took
            else _missing("Duration")
        )
        lines.append(
            Line(
                f"When the failure itself began: {NOT_RECORDED}. "
                "The only start time known is when the case opened.",
                recorded=False,
            )
        )
        if self.related:
            n = len(self.related)
            lines.append(
                Line(
                    f"Part of an alert storm, with {n} other case{'s' if n > 1 else ''}.",
                    tuple(Evidence("case", c) for c in self.related),
                )
            )
        return lines

    def timeline(self) -> list[Line]:  # noqa: PLR0912 — one branch per kind of record
        opened, resolved = self.case.get("opened"), self.case.get("resolved")
        lines: list[Line] = []
        came = "ticket" if self.case.get("origin") == "ticket" else "alert"
        if opened:
            lines.append(Line(f"The first {came} arrived and the case opened.", self.here, opened))
        triaged = self._triaged()
        if triaged is not None:
            routed = triaged.payload.get("outcome") == "routed"
            why = "" if routed else f": {_words(triaged.payload.get('reason')).replace('-', ' ')}"
            text = "Triage routed the case" if routed else "Triage held the case for a person"
            lines.append(Line(f"{text}{why}.", self.trace, triaged.ts.isoformat()))
        if self.rca:
            found = f" for {self.cause}" if self.cause else ""
            lines.append(
                Line(f"RCA returned {self.rca['outcome']}{found}.", self.here, self.rca["created"])
            )
        for p in self.proposals:
            what, link = self._what(p), self._of(p)
            who = "The agent" if p.get("created_by") == "agent" else "A person"
            lines.append(Line(f"{who} proposed: {what}.", link, p.get("created")))
            for i, s in enumerate(p.get("signatures") or []):
                nth = "A second approver" if i else "An approver"
                lines.append(Line(f"{nth} signed: {what}.", link, s.get("at")))
            lines.extend(
                Line(f"An approver {a['status']}: {what}.", link, a.get("at"))
                for a in p.get("approvals") or []
            )
            for s in p.get("sends") or []:
                if s["status"] == "done":
                    lines.append(Line(f"Carried out: {what}.", link, s.get("done")))
                elif s["status"] == "failed":
                    lines.append(Line(f"Failed to carry out: {what}.", link, s.get("done")))
            step = p.get("runbook_step") or {}
            if step.get("status") in ("verified", "failed", "stopped"):
                lines.append(Line(f"Step {step['status']}: {what}.", link, step.get("decided")))
        ended = datetime.fromisoformat(resolved).timestamp() if resolved else None
        words = {
            "human_takeover": "A person took the case over.",
            "hand_back": "A person handed the case back to the agent.",
            "reopened": "The case was reopened.",
            "resolved": "The case was resolved.",
            "alert_resolved": "The alert resolved at its source.",
        }
        for e in self.events:
            said = words.get(str(e.payload.get("transition")))
            if said is None or e.payload.get("refused"):
                continue
            last = ended is not None and int(e.ts.timestamp()) == int(ended)
            if e.payload.get("transition") == "resolved" and last:
                continue  # the case's own resolution, below
            lines.append(Line(said, self.trace, e.ts.isoformat()))
        if resolved:
            lines.append(Line("The case was resolved.", self.here, resolved))
        timed = [x for x in lines if x.at is not None]
        timed.sort(key=lambda x: datetime.fromisoformat(str(x.at)))
        untimed = [
            Line(f"{x.text} Time: {NOT_RECORDED}.", x.evidence) for x in lines if x.at is None
        ]
        return timed + untimed

    def cause_lines(self) -> list[Line]:
        if not self.rca:
            return [Line(f"Cause: {NOT_RECORDED}. No RCA ran on this case.", recorded=False)]
        named = self.cause
        head = f"RCA's verdict: {self.rca['outcome']}" + (f", for {named}" if named else "")
        lines = [Line(f"{head}.", self.here)]
        verdict = self.outcome.get("cause")
        if named and verdict == "right":
            lines.append(
                Line(f"Confirmed: a person recorded {named} as the real cause.", self.here)
            )
        elif named and verdict == "wrong":
            lines.append(Line(f"A person recorded that {named} was not the cause.", self.here))
            lines.append(_missing("The real cause"))
        elif named:
            lines.append(_missing(f"Whether {named} was the real cause"))
        else:
            lines.append(_missing("The real cause"))
        lines.extend(
            Line(f"Check {c.get('step')} ({c['hypothesis']}): {result}.", self.here)
            for c in self._checks()
            for result in ["held" if c.get("ok") else "did not hold" if c.get("ran") else "not run"]
        )
        return lines

    def recovery(self) -> list[Line]:
        lines = [
            Line(f"Runbook step {s['sop']}/{s['step']}: {self._what(p)}, {result}.", self._of(p))
            for p, s in self._steps()
            if s.get("executed") or s["status"] in ("verified", "failed")
            for result in ["carried out" if s["status"] == "proposed" else s["status"]]
        ]
        recorded = self.outcome.get("recovery")
        recovery = recorded if isinstance(recorded, Mapping) else {}
        lines.extend(
            Line(
                f"A person {RECOVERY_KINDS.get(str(s.get('kind')), _words(s.get('kind')))} "
                f"{s.get('target')}.",
                self.here,
            )
            for s in recovery.get("steps") or []
        )
        if not lines:
            lines.append(_missing("What was done to recover"))
        confirmed = recovery.get("confirmed_by")
        if confirmed == "check":
            lines.append(
                Line(f"Confirmed by a check that stopped holding: {recovery['check']}.", self.here)
            )
        elif confirmed == "alert_resolved":
            lines.append(Line("Confirmed by the alert resolving.", self.here))
        else:
            lines.append(_missing("How a person knew it had recovered"))
        return lines

    def stages(self) -> list[Line]:
        opened = self.case.get("opened")
        triaged = self._triaged()
        first = min((p for p in self.proposals if p.get("created")), key=_created, default=None)
        decided = [
            (a["at"], p) for p in self.proposals for a in p.get("approvals") or [] if a.get("at")
        ]
        answer = min(decided, key=lambda d: str(d[0]), default=None)
        stages: list[tuple[str, object, object, tuple[Evidence, ...]]] = [
            ("To triage", opened, triaged.ts.isoformat() if triaged else None, self.trace),
            ("To the RCA's verdict", opened, self.rca.get("created"), self.here),
        ]
        if first is not None:
            stages.append(("To the first proposal", opened, first["created"], self._of(first)))
        if answer is not None:
            at, p = answer
            stages.append(
                ("From a proposal to an approver's first decision", p["created"], at, self._of(p))
            )
        stages.append(("To resolution", opened, self.case.get("resolved"), self.here))
        out = []
        for what, start, end, link in stages:
            took = _between(start, end)
            out.append(Line(f"{what}: {took}.", link) if took else _missing(what))
        return out

    def helped(self) -> list[Line]:
        lines = []
        if self.cause and self.outcome.get("cause") == "right":
            lines.append(Line("RCA named the cause a person then confirmed.", self.here))
        label = self.outcome.get("classification")
        if label and label == self._label():
            lines.append(Line("Triage's label matched the one recorded at resolution.", self.here))
        lines.extend(
            Line(f"The runbook step was verified: {self._what(p)}.", self._of(p))
            for p, s in self._steps()
            if s["status"] == "verified"
        )
        return lines or [Line("Nothing on record shows what helped.", recorded=False)]

    def hindered(self) -> list[Line]:
        lines = [
            Line(
                f"Check {c.get('step')} could not run: {_reason(c.get('why'))}.",
                self.here,
            )
            for c in self._checks()
            if not c.get("ran")
        ]
        for p, s in self._steps():
            if s["status"] == "failed":
                why = _reason(s.get("reason"))
                lines.append(Line(f"A step failed: {self._what(p)}, {why}.", self._of(p)))
        lines.extend(
            Line(f"An approver rejected a proposal: {self._what(p)}.", self._of(p))
            for p in self.proposals
            if any(a["status"] == "rejected" for a in p.get("approvals") or [])
        )
        if self.cause and self.outcome.get("cause") == "wrong":
            lines.append(Line(f"RCA named the wrong cause: {self.cause}.", self.here))
        for what, said, was in (
            ("label", self._label(), self.outcome.get("classification")),
            ("severity", self.case.get("severity"), self.outcome.get("severity")),
        ):
            if said and was and said != was:
                lines.append(
                    Line(f"Triage's {what} was corrected, from {said} to {was}.", self.here)
                )
        return lines or [Line("Nothing on record shows what got in the way.", recorded=False)]

    def _label(self) -> object:
        return self.case.get("classification") or self.decision.get("classification")


def _created(proposal: Mapping[str, Any]) -> str:
    return str(proposal["created"])


def build_facts(  # noqa: PLR0913 — the parts of a case's record
    *,
    case: Mapping[str, Any],
    decision: object,
    rca: Sequence[Mapping[str, Any]],
    proposals: Sequence[Mapping[str, Any]],
    outcomes: Sequence[Mapping[str, Any]],
    events: Sequence[Event],
    related: Sequence[str] = (),
) -> dict[str, Any]:
    """The review's facts: what each section says, and the evidence of every line."""
    draft = _Draft(case, decision, rca, proposals, outcomes, events, related)
    sections = {
        "summary": draft.summary(),
        "timeline": draft.timeline(),
        "cause": draft.cause_lines(),
        "recovery": draft.recovery(),
        "stages": draft.stages(),
        "helped": draft.helped(),
        "hindered": draft.hindered(),
    }
    outcome = draft.outcome
    return {
        "v": FACTS_VERSION,
        "case": str(case["id"]),
        "service": case.get("service"),
        "label": outcome.get("classification") or draft._label(),
        "severity": outcome.get("severity") or case.get("severity"),
        "drill": bool(outcome.get("drill")),
        "opened": case.get("opened"),
        "resolved": case.get("resolved"),
        "sections": {k: [x.as_dict() for x in v] for k, v in sections.items()},
    }


def title(facts: Mapping[str, Any]) -> str:
    """``runtime/down on writer (drill)``."""
    name = f"{facts.get('label') or 'Unlabelled incident'}"
    if facts.get("service"):
        name += f" on {facts['service']}"
    return name + (" (drill)" if facts.get("drill") else "")


def clock_time(at: str) -> str:
    return datetime.fromisoformat(at).strftime("%Y-%m-%d %H:%M:%S UTC")


def _md(text: str) -> str:
    """Stored text as literal Markdown: one line, with nothing that starts a construct."""
    out = " ".join(text.split())
    # An underscore inside a word ("disk_full") is already literal.
    return re.sub(r"[\\`*\[\]<>|#]|(?<!\w)_|_(?!\w)", r"\\\g<0>", out)


def markdown(  # noqa: PLR0913 — a version's parts
    facts: Mapping[str, Any],
    text: ReviewText,
    *,
    version: int,
    state: State,
    outdated: bool,
    more: Sequence[tuple[str, Sequence[str]]] = (),
) -> str:
    """The review as Markdown: drafted facts, and a person's text marked as theirs."""
    out = [f"# Post-incident review: {_md(title(facts))}", ""]
    status = "Published" if state == "published" else "Draft, not published"
    out.append(f"Case `{facts['case']}`, version {version}. {status}.")
    if outdated:
        out.append("\n**Out of date:** the case was reopened after this version was drafted.")
    out.append("")
    for key, name in SECTIONS.items():
        out += [f"## {name}", ""]
        for line in facts["sections"][key]:
            refs = ", ".join(f"{e['kind']} `{e['ref']}`" for e in line["evidence"])
            at = f"{clock_time(line['at'])}: " if line["at"] else ""
            out.append(f"- {at}{_md(line['text'])}" + (f" ({refs})" if refs else ""))
        out.append("")
        if text.notes.get(key):
            out += ["**Added by a person:**", "", text.notes[key], ""]
    for key, (name, question) in QUESTIONS.items():
        answer = text.answers.get(key) or f"_Not answered yet: {question}_"
        out += [f"## {name}", "", answer, ""]
    for name, lines in more:
        out += [f"## {name}", "", *(f"- {_md(line)}" for line in lines), ""]
    return "\n".join(out).rstrip() + "\n"


__all__ = [
    "MAX_TEXT",
    "NOT_RECORDED",
    "QUESTIONS",
    "SECTIONS",
    "Evidence",
    "Line",
    "ReviewText",
    "State",
    "build_facts",
    "clock_time",
    "duration",
    "latest_outcome",
    "markdown",
    "title",
]
