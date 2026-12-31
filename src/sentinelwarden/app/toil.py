"""The report of repeated manual fixes, read from resolved incidents (ADR-0039, WP-431).

Read-only: the recoveries people recorded with their outcomes (ADR-0027 §1),
the runbook steps that ran, and the runbooks distilled so far.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from datetime import timedelta
from types import TracebackType
from typing import Any, Protocol, Self

import sqlalchemy as sa

from sentinelwarden.app.runbook_versions import RunbookVersions
from sentinelwarden.domain.toil import Draft, Incident, Steps, ToilReport, report
from sentinelwarden.ports.clock import Clock

_RESOLVED = (
    "FROM cases c {join} WHERE c.tenant_id = :t AND c.status = 'resolved' "
    "AND c.resolved_ts IS NOT NULL AND c.resolved_ts >= :since "
)
_CASES = sa.text(
    "SELECT c.id, c.opened_ts, c.resolved_ts, f.payload "
    + _RESOLVED.format(
        join="LEFT JOIN feedback f ON f.tenant_id = c.tenant_id AND f.case_id = c.id "
        "AND f.kind = 'outcome'"
    )
    + "ORDER BY c.resolved_ts, c.id, f.ts, f.id"
)
_STEPS = sa.text(
    "SELECT c.id, p.action_kind, p.payload_json "
    + _RESOLVED.format(
        join="JOIN runbook_steps rs ON rs.tenant_id = c.tenant_id AND rs.case_id = c.id "
        "AND rs.status = 'verified' JOIN proposals p ON p.id = rs.proposal_id "
        "AND p.tenant_id = c.tenant_id"
    )
    + "ORDER BY c.id, rs.created_ts, rs.id"
)


class _UoW(Protocol):
    @property
    def connection(self) -> sa.Connection: ...

    def __enter__(self) -> Self: ...

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None: ...


class ToilService:
    def __init__(
        self,
        *,
        uow: _UoW,
        clock: Clock,
        tenant_id: str,
        runbooks: Callable[[], RunbookVersions] | None = None,
    ) -> None:
        self._uow = uow
        self._clock = clock
        self._tenant = tenant_id
        self._runbooks = runbooks

    def report(self, *, window: timedelta | None) -> ToilReport:
        """Over the incidents resolved in ``window`` (``None``: all time)."""
        since = 0 if window is None else int((self._clock.now() - window).timestamp())
        given = {"t": self._tenant, "since": since}
        ran: dict[str, Steps] = {}
        outcomes: dict[str, tuple[int, int, Mapping[str, Any]]] = {}
        with self._uow:
            conn = self._uow.connection
            for row in conn.execute(_STEPS, given).mappings():
                target = json.loads(row["payload_json"]).get("target_service")
                if target:  # a database record a step changed has no service to name
                    step = (str(row["action_kind"]), str(target))
                    ran[str(row["id"])] = (*ran.get(str(row["id"]), ()), step)
            for row in conn.execute(_CASES, given).mappings():  # the last outcome wins
                outcome = json.loads(row["payload"]) if row["payload"] else {}
                outcomes[str(row["id"])] = (row["opened_ts"], row["resolved_ts"], outcome)
        incidents = [
            Incident(
                case_id=case_id,
                opened_ts=int(opened),
                resolved_ts=int(resolved),
                recorded=_recorded(outcome),
                by_runbook=ran.get(case_id, ()),
                drill=bool(outcome.get("drill")),
                false_alarm=bool(outcome.get("false_alarm")),
            )
            for case_id, (opened, resolved, outcome) in outcomes.items()
        ]
        if self._runbooks is None:
            return report(incidents)
        versions = self._runbooks()
        drafts: dict[str, Draft] = {}
        for v in versions.versions():  # newest first; the live one says it all
            if v.active or v.artifact not in drafts:
                drafts[v.artifact] = Draft(v.active, tuple(v.problems))
        return report(incidents, recurrences=versions.recurrences(), drafts=drafts)


def _recorded(outcome: Mapping[str, Any]) -> Steps:
    recovery = outcome.get("recovery")
    steps = recovery.get("steps") if isinstance(recovery, Mapping) else None
    return tuple((str(s["kind"]), str(s["target"])) for s in steps or [])


__all__ = ["ToilService"]
