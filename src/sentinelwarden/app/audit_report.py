"""The audit report (WP-304, ADR-0028): any trace, as one signed account of its case.

``report(ref)`` takes a trace id or a case id. A trace belongs to the case that
opened it or to one of that case's proposals, approvals or sends; the report
covers every trace of the case. It reads, never writes:

- the case and its triage decision, with what the decision was made with;
- the timeline: every event of those traces, one summary line each (never
  the decrypted payloads, which can hold the customer's text);
- each RCA artifact: outcome, plan, the checks and the cited claims;
- each proposal: payload and hash, who approved it (and the second approver
  for the kinds that need two), the runbook step it carried out, and each
  send with the authorization behind it (an approval, a grant with its
  conditions, or a comms plan);
- the outcomes people recorded;
- the control credentials' history (bound, verified, unbound, with probes);
- the versions: model pinned and served and the prompt version per slot,
  the decision's taxonomy, rules, packs and calibration, each runbook's hash.

Every string goes through the secret and card detectors before the report is
signed, and the counts are reported. The signature covers the canonical JSON
of everything else (``domain.audit_report``).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC
from types import TracebackType
from typing import Any, Protocol, Self

import sqlalchemy as sa

from sentinelwarden.app.case_record import CaseRecords
from sentinelwarden.app.onboarding_audit import TRACE as ONBOARDING_TRACE
from sentinelwarden.app.replay import summarize
from sentinelwarden.domain.audit_report import REPORT_VERSION, Redact, plain, redact_strings
from sentinelwarden.domain.audit_report import signed_bytes as _signed_bytes
from sentinelwarden.domain.errors import NotFound
from sentinelwarden.domain.events import EventKind
from sentinelwarden.domain.model.event import Event
from sentinelwarden.ports.clock import Clock
from sentinelwarden.ports.events import EventRepository
from sentinelwarden.ports.signing import ReportSigner

#: The credentials ``control bind`` and ``bind-record`` store (ADR-0027 §4).
_CONTROL = "control:"
_ACCESS = frozenset({"access_decided", "access_verified", "access_unbound"})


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


class AuditReportService:
    def __init__(  # noqa: PLR0913 — the ports a read-only report needs
        self,
        *,
        uow: _UoW,
        events: EventRepository,
        signer: ReportSigner,
        redact: Redact,
        clock: Clock,
        tenant_id: str,
    ) -> None:
        self._uow = uow
        self._events = events
        self._records = CaseRecords(uow=uow, events=events, tenant_id=tenant_id)
        self._signer = signer
        self._redact = redact
        self._clock = clock
        self._tenant = tenant_id

    def report(self, ref: str) -> dict[str, Any]:
        """The signed report for a trace id or a case id; ``NotFound`` if it names nothing."""
        with self._uow:
            found = self._records.collect(ref)
            if found.case is None and not found.events:
                raise NotFound(f"no case or trace {ref!r}")  # noqa: TRY003
            control = self._control()
        body: dict[str, Any] = {
            "case": found.case,
            "decision": found.decision,
            "subject": {"ref": ref, "traces": list(found.traces)},
            "timeline": [self._line(e) for e in found.events],
            "rca": found.rca,
            "proposals": found.proposals,
            "outcomes": found.outcomes,
            "control": control,
            "versions": self._versions(found.events, found.decision, found.proposals),
        }
        return self._sign(body)

    def _control(self) -> list[dict[str, Any]]:
        """Every bind, verification and unbind of a control credential, oldest first."""
        out = []
        for e in self._events.trace_events(ONBOARDING_TRACE, self._tenant):
            p = e.payload
            request = p.get("request")
            if e.kind != EventKind.ONBOARDING or p.get("action") not in _ACCESS:
                continue
            if not (isinstance(request, str) and request.startswith(_CONTROL)):
                continue
            out.append(
                {
                    "at": e.ts.isoformat(),
                    "action": p.get("action"),
                    "actor": e.actor,
                    "status": e.status,
                    "request": request,
                    "bound": p.get("bound"),
                    "why": p.get("why"),
                    "probes": p.get("probes", []),
                }
            )
        return out

    # -- versions, lines, signature ---------------------------------------------------------

    @staticmethod
    def _line(e: Event) -> dict[str, Any]:
        return {
            "at": e.ts.isoformat(),
            "trace": e.trace_id,
            "kind": e.kind.value,
            "actor": e.actor,
            "status": e.status,
            "model": e.model,
            "tokens": {"in": e.tokens_in, "out": e.tokens_out},
            "summary": summarize(e.kind, e.payload),
        }

    @staticmethod
    def _versions(
        events: Sequence[Event], decision: object, proposals: Sequence[Mapping[str, Any]]
    ) -> dict[str, Any]:
        models = sorted(
            {
                (
                    str(e.payload.get("slot")),
                    str(e.payload.get("model")),
                    str(e.payload.get("resolved_model")),
                    str(e.payload.get("prompt_version") or "not recorded"),
                )
                for e in events
                if e.kind == EventKind.LLM
            }
        )
        recorded = decision.get("versions") if isinstance(decision, Mapping) else None
        runbooks = sorted(
            {
                (str(p["runbook_step"]["sop"]), str(p["runbook_step"]["sop_hash"]))
                for p in proposals
                if p.get("runbook_step")
            }
        )
        return {
            "models": [{"slot": s, "model": m, "served": r, "prompt": v} for s, m, r, v in models],
            "decision": recorded or "not recorded",
            "runbooks": [{"sop": d, "sop_hash": h} for d, h in runbooks],
        }

    def _sign(self, body: Mapping[str, Any]) -> dict[str, Any]:
        counts: dict[str, int] = {}
        clean = redact_strings(plain(body), self._redact, counts)
        if not isinstance(clean, dict):  # a mapping stays a mapping
            raise TypeError("the report body isn't a mapping")  # noqa: TRY003
        report: dict[str, Any] = {
            "report_version": REPORT_VERSION,
            "generated": self._clock.now().astimezone(UTC).isoformat(),
            "tenant": self._tenant,
            **clean,
            "redacted": dict(sorted(counts.items())),
        }
        report["signature"] = {
            "alg": self._signer.algorithm,
            "key_id": self._signer.key_id,
            "public_key": self._signer.public_key,
            "value": self._signer.sign(_signed_bytes(report)),
        }
        return report


__all__ = ["AuditReportService"]
