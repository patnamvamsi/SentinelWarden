"""What follows a post-incident review: its actions, and the check for a repeat (ADR-0035, WP-402).

**Actions** are written by people: a title, an owner, a due date and a state
(``open``, ``done`` or ``dropped``; dropping one needs a reason). They belong
to the case, so every version of its review shows the same list. They stay in
the product: nothing here opens a ticket or messages anyone.

**The repeat check** looks once, 24 hours after an alert case resolved, for
another case of the same alert opened in that time. A ticket's fingerprint is
its own number, so a ticket case is never checked. No repeat can also mean
that alerting was down, so the answer never says the problem is fixed.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from types import TracebackType
from typing import Final, Literal, Protocol, Self, cast

import sqlalchemy as sa

from sentinelwarden.app.review_facts import duration
from sentinelwarden.app.reviews import allow_review, review_event
from sentinelwarden.domain.audit_report import Redact
from sentinelwarden.domain.errors import DomainValidationError, NotFound
from sentinelwarden.domain.ids import IdPrefix
from sentinelwarden.domain.rbac import Permission, RoleGrant
from sentinelwarden.ports.clock import Clock
from sentinelwarden.ports.events import EventSink
from sentinelwarden.ports.idgen import IdGenerator

ActionState = Literal["open", "done", "dropped"]
ACTION_STATES: Final[tuple[ActionState, ...]] = ("open", "done", "dropped")
MAX_TITLE: Final = 200
MAX_REASON: Final = 1_000
REPEAT_WINDOW: Final = timedelta(hours=24)
_ACTIONS = (
    "SELECT a.id, a.case_id, a.title, a.owner_id, u.name AS owner, a.due_on, a.state, a.reason "
    "FROM review_actions a JOIN users u ON u.id = a.owner_id AND u.tenant_id = a.tenant_id "
    "WHERE a.tenant_id = :t AND "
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
class FollowUp:
    id: str
    case_id: str
    title: str
    owner_id: str
    owner: str
    due_on: str
    state: ActionState
    reason: str | None
    overdue: bool

    def line(self) -> str:
        """``Add an alert: open, Ada, due 2027-01-08 (overdue)``, for the export."""
        text = f"{self.title}: {self.state}, {self.owner}, due {self.due_on}"
        if self.overdue:
            return f"{text} (overdue)"
        return f"{text}. Dropped because: {self.reason}" if self.state == "dropped" else text


@dataclass(frozen=True, slots=True)
class Repeat:
    """The check's answer in one sentence, and the case that came back, if one did."""

    text: str
    case_id: str | None = None


class ReviewFollowUp:
    def __init__(  # noqa: PLR0913 — the standard ports
        self,
        *,
        uow: _UoW,
        events: EventSink,
        redact: Redact,
        clock: Clock,
        ids: IdGenerator,
        tenant_id: str,
    ) -> None:
        self._uow = uow
        self._events = events
        self._redact = redact
        self._clock = clock
        self._ids = ids
        self._tenant = tenant_id

    # -- actions -----------------------------------------------------------------------------

    def add(  # noqa: PLR0913 — an action's fields, and who adds it
        self,
        case_id: str,
        *,
        title: str,
        owner_id: str,
        due_on: str,
        actor: str,
        grants: Collection[RoleGrant],
    ) -> str:
        with self._uow:
            trace_id = self._reviewed(case_id, grants)
            named = " ".join(title.split())
            if not named or len(named) > MAX_TITLE:
                raise DomainValidationError(  # noqa: TRY003
                    f"say what has to be done, in up to {MAX_TITLE} characters"
                )
            if self._date(due_on) < self._today():
                raise DomainValidationError("pick a due date that hasn't passed")  # noqa: TRY003
            self._owner(owner_id)
            action_id = self._ids.new(IdPrefix.REVIEW_ACTION)
            now = int(self._clock.now().timestamp())
            self._uow.connection.execute(
                sa.text(
                    "INSERT INTO review_actions (id, tenant_id, case_id, title, owner_id, due_on, "
                    "state, created_ts, updated_ts) VALUES (:id, :t, :c, :title, :o, :due, "
                    "'open', :now, :now)"
                ),
                {
                    "id": action_id,
                    "t": self._tenant,
                    "c": case_id,
                    "title": self._redact(named)[0],
                    "o": owner_id,
                    "due": due_on,
                    "now": now,
                },
            )
            self._emit(trace_id, actor, case_id, "action_added", action_id=action_id)
            self._uow.commit()
        return action_id

    def change(  # noqa: PLR0913 — an action's fields, and who changes it
        self,
        action_id: str,
        *,
        owner_id: str,
        due_on: str,
        state: str,
        reason: str,
        actor: str,
        grants: Collection[RoleGrant],
    ) -> str:
        """Change an action's owner, date or state; the id of its case."""
        with self._uow:
            found = self._read("a.id = :id", {"id": action_id})
            if not found:
                raise NotFound(f"action not found: {action_id!r}")  # noqa: TRY003
            before = found[0]
            trace_id = self._allowed(before.case_id, grants)
            if state not in ACTION_STATES:
                raise DomainValidationError("pick open, done or dropped")  # noqa: TRY003
            why = " ".join(reason.split())
            if state == "dropped" and not why:
                raise DomainValidationError("say why this action is dropped")  # noqa: TRY003
            if len(why) > MAX_REASON:
                raise DomainValidationError(  # noqa: TRY003
                    f"keep the reason under {MAX_REASON} characters"
                )
            self._date(due_on)
            if owner_id != before.owner_id:  # someone who has since left can stay named
                self._owner(owner_id)
            self._uow.connection.execute(
                sa.text(
                    "UPDATE review_actions SET owner_id = :o, due_on = :due, state = :s, "
                    "reason = :r, updated_ts = :now WHERE id = :id AND tenant_id = :t"
                ),
                {
                    "o": owner_id,
                    "due": due_on,
                    "s": state,
                    "r": self._redact(why)[0] if state == "dropped" else None,
                    "now": int(self._clock.now().timestamp()),
                    "id": action_id,
                    "t": self._tenant,
                },
            )
            self._emit(
                trace_id,
                actor,
                before.case_id,
                "action_changed",
                action_id=action_id,
                before=before.state,
                state=state,
            )
            self._uow.commit()
        return before.case_id

    def of_case(self, case_id: str) -> list[FollowUp]:
        with self._uow:
            return self._read("a.case_id = :c", {"c": case_id})

    def overdue(self) -> list[FollowUp]:
        """Open actions past their date, the longest overdue first."""
        with self._uow:
            return self._read(
                "a.state = 'open' AND a.due_on < :today", {"today": self._today().isoformat()}
            )

    def open_count(self) -> int:
        with self._uow:
            return int(
                self._uow.connection.execute(
                    sa.text(
                        "SELECT COUNT(*) FROM review_actions WHERE tenant_id = :t "
                        "AND state = 'open'"
                    ),
                    {"t": self._tenant},
                ).scalar_one()
            )

    def owners(self) -> list[tuple[str, str]]:
        """Who an action can be given to: the instance's active users, by name."""
        with self._uow:
            rows = self._uow.connection.execute(
                sa.text(
                    "SELECT id, name FROM users WHERE tenant_id = :t AND is_active = 1 "
                    "ORDER BY name, id"
                ),
                {"t": self._tenant},
            ).all()
        return [(str(i), str(n)) for i, n in rows]

    # -- the repeat check ----------------------------------------------------------------------

    def check_repeats(self) -> int:
        """Answer every reviewed alert case resolved a day ago or more; how many."""
        window = int(REPEAT_WINDOW.total_seconds())
        now = int(self._clock.now().timestamp())
        with self._uow:
            conn = self._uow.connection
            due = conn.execute(
                sa.text(
                    "SELECT c.id, c.fingerprint, c.resolved_ts, c.trace_id FROM cases c "
                    "WHERE c.tenant_id = :t AND c.origin = 'alert' AND c.status = 'resolved' "
                    "AND c.resolved_ts <= :until AND EXISTS (SELECT 1 FROM incident_reviews r "
                    "WHERE r.tenant_id = c.tenant_id AND r.case_id = c.id "
                    "AND r.resolved_ts = c.resolved_ts) AND NOT EXISTS (SELECT 1 FROM "
                    "review_repeat_checks k WHERE k.tenant_id = c.tenant_id AND k.case_id = c.id "
                    "AND k.resolved_ts = c.resolved_ts) ORDER BY c.resolved_ts, c.id LIMIT 200"
                ),
                {"t": self._tenant, "until": now - window},
            ).all()
            for case_id, fingerprint, resolved_ts, trace_id in due:
                again = conn.execute(
                    sa.text(
                        "SELECT id FROM cases WHERE tenant_id = :t AND fingerprint = :f "
                        "AND id <> :c AND opened_ts >= :since AND opened_ts <= :until "
                        "ORDER BY opened_ts, id LIMIT 1"
                    ),
                    {
                        "t": self._tenant,
                        "f": fingerprint,
                        "c": case_id,
                        "since": resolved_ts,
                        "until": resolved_ts + window,
                    },
                ).scalar()
                conn.execute(
                    sa.text(
                        "INSERT INTO review_repeat_checks (tenant_id, case_id, resolved_ts, "
                        "checked_ts, repeat_case_id) VALUES (:t, :c, :r, :now, :again)"
                    ),
                    {
                        "t": self._tenant,
                        "c": case_id,
                        "r": resolved_ts,
                        "now": now,
                        "again": again,
                    },
                )
                self._emit(str(trace_id), "system", str(case_id), "repeat_checked", repeat=again)
            self._uow.commit()
        return len(due)

    def repeat(self, case_id: str) -> Repeat:
        """What the check found for the case's current resolution, or why there's no answer."""
        with self._uow:
            row = self._uow.connection.execute(
                sa.text(
                    "SELECT c.origin, c.status, c.resolved_ts, k.checked_ts, k.repeat_case_id, "
                    "a.opened_ts AS again_ts FROM cases c LEFT JOIN review_repeat_checks k "
                    "ON k.tenant_id = c.tenant_id AND k.case_id = c.id "
                    "AND k.resolved_ts = c.resolved_ts LEFT JOIN cases a "
                    "ON a.id = k.repeat_case_id AND a.tenant_id = c.tenant_id "
                    "WHERE c.id = :c AND c.tenant_id = :t"
                ),
                {"c": case_id, "t": self._tenant},
            ).first()
        if row is None:
            raise NotFound(f"case not found: {case_id!r}")  # noqa: TRY003
        if row.origin != "alert":
            return Repeat("Not checked: only cases that came from an alert can be.")
        if row.status != "resolved":
            return Repeat("Not checked: the case is open again.")
        if row.checked_ts is None:
            return Repeat("Not checked yet: the check runs 24 hours after the case is resolved.")
        if row.repeat_case_id is None:
            return Repeat(
                "No repeat seen in the 24 hours after it was resolved. "
                "That is also what a silent alerting system looks like."
            )
        after = duration(int(row.again_ts) - int(row.resolved_ts))
        return Repeat(f"It came back {after} after it was resolved.", str(row.repeat_case_id))

    # -- helpers -------------------------------------------------------------------------------

    def export_sections(self, case_id: str) -> list[tuple[str, Sequence[str]]]:
        """What the Markdown export adds to a review: the actions, and the check's answer."""
        actions = [a.line() for a in self.of_case(case_id)]
        repeat = self.repeat(case_id)
        seen = f" Case {repeat.case_id}." if repeat.case_id else ""
        return [
            ("Follow-up actions", actions or ["None."]),
            ("Did it come back?", [repeat.text + seen]),
        ]

    def _read(self, where: str, args: dict[str, object]) -> list[FollowUp]:
        today = self._today().isoformat()
        rows = self._uow.connection.execute(
            sa.text(_ACTIONS + where + " ORDER BY a.due_on, a.id"),
            {"t": self._tenant, **args},
        ).all()
        return [
            FollowUp(
                id=str(r.id),
                case_id=str(r.case_id),
                title=str(r.title),
                owner_id=str(r.owner_id),
                owner=str(r.owner),
                due_on=str(r.due_on),
                state=cast(ActionState, str(r.state)),
                reason=r.reason,
                overdue=r.state == "open" and str(r.due_on) < today,
            )
            for r in rows
        ]

    def _reviewed(self, case_id: str, grants: Collection[RoleGrant]) -> str:
        """The case's trace, once the person may edit its review and it has one."""
        trace_id = self._allowed(case_id, grants)
        if not self._uow.connection.execute(
            sa.text("SELECT 1 FROM incident_reviews WHERE tenant_id = :t AND case_id = :c LIMIT 1"),
            {"t": self._tenant, "c": case_id},
        ).scalar():
            raise NotFound(f"no review for {case_id!r}")  # noqa: TRY003
        return trace_id

    def _allowed(self, case_id: str, grants: Collection[RoleGrant]) -> str:
        row = self._uow.connection.execute(
            sa.text("SELECT service, trace_id FROM cases WHERE id = :c AND tenant_id = :t"),
            {"c": case_id, "t": self._tenant},
        ).first()
        if row is None:
            raise NotFound(f"case not found: {case_id!r}")  # noqa: TRY003
        allow_review(grants, Permission.EDIT_REVIEW, row.service)
        return str(row.trace_id)

    def _owner(self, owner_id: str) -> None:
        if not self._uow.connection.execute(
            sa.text("SELECT 1 FROM users WHERE id = :o AND tenant_id = :t AND is_active = 1"),
            {"o": owner_id, "t": self._tenant},
        ).scalar():
            raise DomainValidationError("pick who owns this action")  # noqa: TRY003

    def _today(self) -> date:
        return self._clock.now().astimezone(UTC).date()

    @staticmethod
    def _date(text: str) -> date:
        try:
            return datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=UTC).date()
        except ValueError:
            raise DomainValidationError("pick a due date") from None  # noqa: TRY003

    def _emit(
        self, trace_id: str, actor: str, case_id: str, action: str, **detail: str | None
    ) -> None:
        self._events.append(
            review_event(
                self._ids,
                self._clock,
                tenant_id=self._tenant,
                trace_id=trace_id,
                actor=actor,
                payload={"action": action, "case_id": case_id, **detail},
            )
        )


__all__ = ["ACTION_STATES", "MAX_TITLE", "REPEAT_WINDOW", "FollowUp", "Repeat", "ReviewFollowUp"]
