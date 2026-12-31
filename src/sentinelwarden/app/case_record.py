"""Everything stored about one case, read in one unit of work (ADR-0028, ADR-0035).

``CaseRecords.collect(ref)`` takes a trace id or a case id and returns the
case, its triage decision, RCA artifacts, proposals (with approvals,
signatures, runbook step and sends), recorded outcomes and the events of all
its traces. It reads, never writes. The audit report signs it; a
post-incident review is drafted from it.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from types import TracebackType
from typing import Any, Protocol, Self

import sqlalchemy as sa

from sentinelwarden.domain.model.event import Event
from sentinelwarden.ports.events import EventRepository

_CASE = (
    "SELECT id, origin, service, classification, severity, status, opened_ts, resolved_ts, "
    "trace_id, decision_json, external_id FROM cases WHERE tenant_id = :t AND "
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


def _when(ts: object) -> str | None:
    """Epoch seconds as UTC ISO 8601."""
    if not isinstance(ts, int) or isinstance(ts, bool):
        return None
    return datetime.fromtimestamp(ts, UTC).isoformat()


def _json(text: object) -> Any:  # noqa: ANN401 — stored JSON, whatever its shape
    if not isinstance(text, str):
        return None
    try:
        return json.loads(text)
    except ValueError:
        return text


@dataclass(frozen=True, slots=True)
class CaseRecord:
    #: ``None``: the reference names a trace that belongs to no case.
    case: dict[str, Any] | None
    decision: Any
    traces: Sequence[str]
    #: Every event of ``traces``, in time order.
    events: Sequence[Event]
    rca: list[dict[str, Any]]
    proposals: list[dict[str, Any]]
    outcomes: list[dict[str, Any]]


class CaseRecords:
    def __init__(self, *, uow: _UoW, events: EventRepository, tenant_id: str) -> None:
        self._uow = uow
        self._events = events
        self._tenant = tenant_id

    def collect(self, ref: str) -> CaseRecord:
        with self._uow:
            conn = self._uow.connection
            case = self._case(conn, ref)
            decision: Any = None
            traces = [ref]
            proposals: list[dict[str, Any]] = []
            rca: list[dict[str, Any]] = []
            outcomes: list[dict[str, Any]] = []
            if case is not None:
                proposals = self._proposals(conn, str(case["id"]))
                traces = sorted(
                    {str(case["trace_id"])}
                    | {t for p in proposals for t in p.pop("_traces")}
                    | ({ref} if ref != case["id"] else set())
                )
                decision = _json(case.pop("decision_json"))
                rca = self._rca(conn, str(case["id"]))
                outcomes = self._outcomes(conn, str(case["id"]))
            events = [e for t in traces for e in self._events.trace_events(t, self._tenant)]
        events.sort(key=lambda e: (e.ts, e.span_id))
        return CaseRecord(case, decision, traces, events, rca, proposals, outcomes)

    # -- the case -------------------------------------------------------------------------

    def _case(self, conn: sa.Connection, ref: str) -> dict[str, Any] | None:
        row = (
            conn.execute(
                sa.text(_CASE + "(id = :r OR trace_id = :r)"),
                {"t": self._tenant, "r": ref},
            )
            .mappings()
            .first()
        )
        if row is None:
            found = conn.execute(
                sa.text(
                    "SELECT case_id FROM proposals WHERE tenant_id = :t AND trace_id = :r "
                    "UNION SELECT case_id FROM outbox WHERE tenant_id = :t AND trace_id = :r "
                    "UNION SELECT p.case_id FROM approvals a JOIN proposals p ON p.id = "
                    "a.proposal_id WHERE a.tenant_id = :t AND a.trace_id = :r"
                ),
                {"t": self._tenant, "r": ref},
            ).scalar()
            if found is None:
                return None
            row = (
                conn.execute(
                    sa.text(_CASE + "id = :r"),
                    {"t": self._tenant, "r": found},
                )
                .mappings()
                .first()
            )
            if row is None:
                return None
        case = dict(row)
        case["opened"] = _when(case.pop("opened_ts"))
        case["resolved"] = _when(case.pop("resolved_ts"))
        return case

    def _proposals(self, conn: sa.Connection, case_id: str) -> list[dict[str, Any]]:
        args = {"t": self._tenant, "c": case_id}
        rows = conn.execute(
            sa.text(
                "SELECT id, action_kind, scope, status, payload_json, payload_hash, trace_id, "
                "created_by, created_at_ts FROM proposals WHERE tenant_id = :t AND case_id = :c "
                "ORDER BY created_at_ts, id"
            ),
            args,
        ).mappings()
        out: list[dict[str, Any]] = []
        for row in rows:
            pid = str(row["id"])
            approvals = [
                {
                    "approver": a["approver_id"],
                    "status": a["status"],
                    "payload_hash": a["payload_hash"],
                    "reason": a["reason"],
                    "at": _when(a["approved_at_ts"]),
                    "_trace": a["trace_id"],
                }
                for a in conn.execute(
                    sa.text(
                        "SELECT approver_id, status, payload_hash, reason, approved_at_ts, "
                        "trace_id FROM approvals WHERE proposal_id = :p AND tenant_id = :t "
                        "ORDER BY approved_at_ts"
                    ),
                    {"p": pid, "t": self._tenant},
                ).mappings()
            ]
            signatures = [
                {
                    "approver": s["approver_id"],
                    "payload_hash": s["payload_hash"],
                    "at": _when(s["signed_ts"]),
                }
                for s in conn.execute(
                    sa.text(
                        "SELECT approver_id, payload_hash, signed_ts FROM approval_signatures "
                        "WHERE proposal_id = :p AND tenant_id = :t ORDER BY signed_ts"
                    ),
                    {"p": pid, "t": self._tenant},
                ).mappings()
            ]
            step = (
                conn.execute(
                    sa.text(
                        "SELECT sop_doc, sop_hash, step_id, status, reason, executed_ts, "
                        "decided_ts FROM runbook_steps WHERE proposal_id = :p AND tenant_id = :t"
                    ),
                    {"p": pid, "t": self._tenant},
                )
                .mappings()
                .first()
            )
            sends = self._sends(conn, pid)
            traces = {str(row["trace_id"])} | {s.pop("_trace") for s in sends}
            traces |= {str(a["_trace"]) for a in approvals if a["_trace"]}
            for a in approvals:
                a.pop("_trace")
            out.append(
                {
                    "id": pid,
                    "kind": row["action_kind"],
                    "scope": row["scope"],
                    "status": row["status"],
                    "payload": _json(row["payload_json"]),
                    "payload_hash": row["payload_hash"],
                    "created_by": row["created_by"],
                    "created": _when(row["created_at_ts"]),
                    "approvals": approvals,
                    "signatures": signatures,
                    "runbook_step": None
                    if step is None
                    else {
                        "sop": step["sop_doc"],
                        "sop_hash": step["sop_hash"],
                        "step": step["step_id"],
                        "status": step["status"],
                        "reason": step["reason"],
                        "executed": _when(step["executed_ts"]),
                        "decided": _when(step["decided_ts"]),
                    },
                    "sends": sends,
                    "_traces": traces,
                }
            )
        return out

    def _sends(self, conn: sa.Connection, proposal_id: str) -> list[dict[str, Any]]:
        """The proposal's outbox rows, each with the authorization the database required."""
        rows = conn.execute(
            sa.text(
                "SELECT o.id, o.status, o.attempts, o.external_ref, o.last_error, o.done_at_ts, "
                "o.payload_hash, o.trace_id, o.approval_id, o.policy_grant_id, o.comms_plan_id "
                "FROM outbox o JOIN approvals a ON a.id = o.approval_id "
                "WHERE a.proposal_id = :p AND o.tenant_id = :t "
                "UNION SELECT o.id, o.status, o.attempts, o.external_ref, o.last_error, "
                "o.done_at_ts, o.payload_hash, o.trace_id, o.approval_id, o.policy_grant_id, "
                "o.comms_plan_id FROM outbox o JOIN proposals p ON p.case_id = o.case_id "
                "AND p.payload_hash = o.payload_hash WHERE p.id = :p AND o.tenant_id = :t "
                "AND o.approval_id IS NULL "
                "UNION SELECT o.id, o.status, o.attempts, o.external_ref, o.last_error, "
                "o.done_at_ts, o.payload_hash, o.trace_id, o.approval_id, o.policy_grant_id, "
                "o.comms_plan_id FROM outbox o JOIN comms_plans cp ON cp.id = o.comms_plan_id "
                "WHERE cp.proposal_id = :p AND o.tenant_id = :t ORDER BY 1"
            ),
            {"p": proposal_id, "t": self._tenant},
        ).mappings()
        out = []
        for row in rows:
            if row["approval_id"] is not None:
                authorization: dict[str, Any] = {"approval": row["approval_id"]}
            elif row["policy_grant_id"] is not None:
                authorization = {"grant": self._grant(conn, str(row["policy_grant_id"]))}
            else:
                authorization = {"comms_plan": row["comms_plan_id"]}
            out.append(
                {
                    "id": row["id"],
                    "status": row["status"],
                    "attempts": row["attempts"],
                    "external_ref": row["external_ref"],
                    "last_error": row["last_error"],
                    "done": _when(row["done_at_ts"]),
                    "payload_hash": row["payload_hash"],
                    "authorization": authorization,
                    "_trace": str(row["trace_id"]),
                }
            )
        return out

    def _grant(self, conn: sa.Connection, grant_id: str) -> dict[str, Any]:
        row = (
            conn.execute(
                sa.text(
                    "SELECT id, action_kind, scope, status, requested_by, granted_by, "
                    "granted_at_ts, valid_to_ts, conditions_json FROM policy_grants "
                    "WHERE id = :g AND tenant_id = :t"
                ),
                {"g": grant_id, "t": self._tenant},
            )
            .mappings()
            .first()
        )
        if row is None:
            return {"id": grant_id}
        return {
            "id": row["id"],
            "kind": row["action_kind"],
            "scope": row["scope"],
            "status": row["status"],
            "requested_by": row["requested_by"],
            "granted_by": row["granted_by"],
            "granted": _when(row["granted_at_ts"]),
            "valid_to": _when(row["valid_to_ts"]),
            "conditions": _json(row["conditions_json"]),
        }

    def _rca(self, conn: sa.Connection, case_id: str) -> list[dict[str, Any]]:
        out = []
        for row in conn.execute(
            sa.text(
                "SELECT id, outcome, artifact_json, created_ts FROM rca_artifacts "
                "WHERE tenant_id = :t AND case_id = :c ORDER BY created_ts, id"
            ),
            {"t": self._tenant, "c": case_id},
        ).mappings():
            artifact = _json(row["artifact_json"])
            art = artifact if isinstance(artifact, Mapping) else {}
            out.append(
                {
                    "id": row["id"],
                    "outcome": row["outcome"],
                    "created": _when(row["created_ts"]),
                    "reason": art.get("reason"),
                    "plan": art.get("plan"),
                    "supported_by": art.get("supported_by"),
                    "hypotheses": art.get("hypotheses", []),
                    "checks": art.get("evidence", []),
                    "claims": art.get("claims", []),
                    "sop_steps": art.get("sop_steps", []),
                }
            )
        return out

    def _outcomes(self, conn: sa.Connection, case_id: str) -> list[dict[str, Any]]:
        return [
            {"at": _when(r["ts"]), "outcome": _json(r["payload"])}
            for r in conn.execute(
                sa.text(
                    "SELECT payload, ts FROM feedback WHERE tenant_id = :t AND case_id = :c "
                    "AND kind = 'outcome' ORDER BY ts, id"
                ),
                {"t": self._tenant, "c": case_id},
            ).mappings()
        ]


__all__ = ["CaseRecord", "CaseRecords"]
