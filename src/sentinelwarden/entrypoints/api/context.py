"""What the API needs from the composition root (``bootstrap.build_api_context``)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from sentinelwarden.app.approvals import ApprovalService
from sentinelwarden.app.capacity import CapacityService
from sentinelwarden.app.catalog_review import CatalogReview
from sentinelwarden.app.comms import CommsPlans
from sentinelwarden.app.component_summaries import ComponentSummaryStore
from sentinelwarden.app.detector_review import DetectorReview
from sentinelwarden.app.drills import Drills
from sentinelwarden.app.graph_review import GraphReview
from sentinelwarden.app.lifecycle import LifecycleService
from sentinelwarden.app.onboarding_control import OnboardingControl
from sentinelwarden.app.queries import AdminQueries
from sentinelwarden.app.readiness_store import OnboardingStatusStore, ReadinessStore
from sentinelwarden.app.replay import ReplayView
from sentinelwarden.app.request_review import RequestReview
from sentinelwarden.app.review_follow_up import ReviewFollowUp
from sentinelwarden.app.reviews import ReviewService
from sentinelwarden.app.runbook_versions import RunbookVersions
from sentinelwarden.app.setup import SetupService
from sentinelwarden.app.slos import SloService
from sentinelwarden.app.stats import StatsService
from sentinelwarden.app.toil import ToilService
from sentinelwarden.app.tool_review import ToolReviews
from sentinelwarden.app.trace_answer import TraceAnswer
from sentinelwarden.app.tracing import TraceRun
from sentinelwarden.app.webhooks import WebhookService
from sentinelwarden.domain.model.flow import Flow
from sentinelwarden.domain.promotion import PromotionGate
from sentinelwarden.domain.recovery import RecoveryOptions, RecoveryStep
from sentinelwarden.ports.clock import Clock
from sentinelwarden.ports.diagnostics import SchemaProbe
from sentinelwarden.ports.identity import IdentityProvider


@dataclass(frozen=True)
class ApiContext:
    """Per-process wiring. Services are factories: one service (and UoW) per call."""

    setup: Callable[[], SetupService]
    approvals: Callable[[], ApprovalService]
    queries: Callable[[], AdminQueries]
    stats: Callable[[], StatsService]
    replay: Callable[[str], ReplayView]
    lifecycle: Callable[[], LifecycleService]
    comms_plans: Callable[[], CommsPlans]
    webhooks: Callable[[], WebhookService]
    tenant_id: str
    identity: IdentityProvider
    session_secret: str
    secure_cookies: bool
    config_marker: str
    clock: Clock
    promotion_gate: PromotionGate = field(default_factory=PromotionGate)
    session_ttl: timedelta = timedelta(hours=12)
    login_ttl: timedelta = timedelta(minutes=10)
    idp_label: str = "your identity provider"
    #: 02 §1: the operating mode (``shadow``, ``assisted``, ``standard``), shown in the rail.
    mode: str | None = None
    #: ADR-0015 (WP-O3b): the system graph under review; ``None`` in tests that don't need it.
    graph_review: Callable[[], GraphReview] | None = None
    request_review: Callable[[], RequestReview] | None = None
    #: WP-O6b: the system's last readiness report.
    readiness: Callable[[], ReadinessStore] | None = None
    #: ADR-0017 (WP-A4): the last ``onboard run``'s steps and needs.
    onboarding_status: Callable[[], OnboardingStatusStore] | None = None
    #: ADR-0023 §2 (WP-223): the stored manifest and the autopilot's run requests.
    onboarding_control: Callable[[], OnboardingControl] | None = None
    #: ADR-0023 §3 (WP-222): each component's summary, written by onboarding.
    component_summaries: Callable[[], ComponentSummaryStore] | None = None
    #: ADR-0023 §2 (WP-223): measured detectors, and which ones a person enabled.
    detector_review: Callable[[], DetectorReview] | None = None
    #: ADR-0023 §2 (WP-223): the drafted catalog, and the services a person accepted.
    catalog_review: Callable[[], CatalogReview] | None = None
    #: ADR-0023 §4 (WP-224): each evaluated detector's state, by id.
    detector_watches: Callable[[], Mapping[str, Mapping[str, object]]] | None = None
    #: ADR-0017 (WP-A6): the tenant's onboarding events, newest first.
    onboarding_history: Callable[[], list[dict[str, object]]] | None = None
    #: ADR-0017 (WP-A6): which calibration triage scores with (``fitted`` or
    #: ``artifact``), and why.
    calibration_in_use: Callable[[], tuple[str, str]] | None = None
    #: ADR-0024: a service's taxonomy labels, which a ticketless case's outcome picks from.
    outcome_labels: Callable[[str | None], list[str]] | None = None
    #: ADR-0027 §2: distilled runbooks, deployed and rolled back by a person.
    runbook_versions: Callable[[], RunbookVersions] | None = None
    #: ADR-0040: failures people cause on purpose, timed.
    drills: Callable[[], Drills] | None = None
    #: ADR-0039: the fixes people keep doing by hand.
    toil: Callable[[], ToilService] | None = None
    #: ADR-0027 §1: the services and checks a case's recovery steps may name.
    recovery_options: Callable[[str | None], RecoveryOptions] | None = None
    #: ADR-0027 §1: steps the agent observed while the case was open, as suggestions.
    observed_steps: Callable[[Mapping[str, object]], list[RecoveryStep]] | None = None
    #: ADR-0021: the reviewed flows, and one trace (flow, object id, who asks).
    flows: Callable[[], Mapping[str, Flow]] | None = None
    trace: Callable[[str, str, str], tuple[TraceRun, TraceAnswer | None]] | None = None
    #: ADR-0029 (WP-302): bound tools' evals, trust reviews and approvals.
    tool_reviews: Callable[[], ToolReviews] | None = None
    #: WP-304: the signed audit report of a trace or case.
    audit_report: Callable[[str], dict[str, Any]] | None = None
    #: ADR-0035: post-incident reviews, drafted, edited and published.
    reviews: Callable[[], ReviewService] | None = None
    #: ADR-0035 §4 and §5: follow-up actions, and the 24 h repeat check.
    review_follow_up: Callable[[], ReviewFollowUp] | None = None
    #: ADR-0037: reliability targets and their budgets.
    slos: Callable[[], SloService] | None = None
    #: ADR-0038: when each resource runs out, and its warning.
    capacity: Callable[[], CapacityService] | None = None
    #: ADR-0037 §5: who evaluates the burn alerts (``slos.burn_alerts``).
    burn_alerts: str = "internal"
    #: 02 §2 ``/readyz``: the database's applied revision against this build's head.
    schema: SchemaProbe | None = None
