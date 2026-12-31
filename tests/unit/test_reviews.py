"""WP-401 (ADR-0035): a resolved case gets a drafted review a person finishes and publishes.

A recovery runbook runs on a case (proposed, approved, carried out,
verified), RCA supports a cause, and a person resolves the case with its
outcome. The draft must state only what is on record, cite it, name nobody
and carry no secret; the published version must never change.

Canonical test IDs from ADR-0035 §Work packages, WP-401, live here.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
import sqlalchemy as sa

from sentinelwarden.adapters.db.repos.events import SqlEventSink
from sentinelwarden.adapters.db.repos.retention import SqlRetention
from sentinelwarden.adapters.db.uow import SqlUnitOfWork
from sentinelwarden.adapters.servicenow.semantics import ServiceNowSemantics
from sentinelwarden.app.audit_report import AuditReportService
from sentinelwarden.app.feedback import FeedbackService
from sentinelwarden.app.lifecycle import LifecycleService
from sentinelwarden.app.retention import RetentionService
from sentinelwarden.app.review_facts import QUESTIONS, SECTIONS, ReviewText, duration
from sentinelwarden.app.reviews import DRAFT_WINDOW, ReviewService, ReviewView
from sentinelwarden.bootstrap import review_service
from sentinelwarden.config.schema import Retention, ReviewsConfig
from sentinelwarden.domain.errors import (
    AuthorizationDenied,
    ConcurrencyConflict,
    DomainValidationError,
    NotFound,
)
from sentinelwarden.domain.events import EventKind
from sentinelwarden.domain.rbac import RoleGrant
from sentinelwarden.domain.recovery import Recovery, RecoveryStep
from sentinelwarden.domain.roles import Role
from sentinelwarden.domain.severity import Severity
from tests.unit.test_runbook_steps import CASE, TENANT, TRACE, World, _matches

pytestmark = pytest.mark.unit

SECRET = "AKIA" + "ABCDEFGHIJKLMNOP"
LABEL = "runtime/stalled"
ANALYST = [RoleGrant(Role.ANALYST)]
APPROVER = [RoleGrant(Role.APPROVER)]
DONE = ReviewText.of({"impact": "Prices were 12 minutes late.", "lessons": "none"}, {})


class Incident:
    """One case with a runbook recovery, and the services that resolve and review it."""

    def __init__(  # noqa: PLR0913, PLR0917 — the fixtures a full case needs
        self, db: Any, uow: Any, clock: Any, ids: Any, aead: Any, key: bytes
    ) -> None:
        self.db, self.uow, self.clock, self.ids, self.key = db, uow, clock, ids, key
        self.sink = SqlEventSink(uow=uow, cipher=aead)
        self.world = World(db, uow, clock, ids, self.sink)
        with db.begin() as conn:
            conn.execute(
                sa.text(
                    "UPDATE cases SET opened_ts = :now, last_alert_ts = :now, "
                    "classification = :l, severity = 'P2' WHERE id = :c"
                ),
                {"now": int(clock.now().timestamp()), "l": LABEL, "c": CASE},
            )
        self.lifecycle = LifecycleService(
            uow=uow, clock=clock, ids=ids, events=self.sink, tenant_id=TENANT,
            semantics=ServiceNowSemantics(),
            feedback=FeedbackService(
                uow=uow, clock=clock, ids=ids, events=self.sink, tenant_id=TENANT
            ),
        )  # fmt: skip
        self.reviews = self.service()

    def service(self, tenant: str = TENANT, **kw: Any) -> ReviewService:
        return review_service(SqlUnitOfWork(self.db), self.key, tenant, self.clock, self.ids, **kw)

    def rca(self, why: str = "tool call failed: timeout") -> None:
        artifact = {
            "outcome": "SUPPORTED", "plan": "runbook:compose", "reason": "a check held",
            "supported_by": "s1", "hypotheses": ["compose_stalled"],
            "evidence": [
                {"step": "s1", "hypothesis": "compose_stalled", "ran": True, "ok": True, "why": ""},
                {"step": "s2", "hypothesis": "disk_full", "ran": False, "ok": False, "why": why},
            ],
            "claims": [{"text": "MODEL WROTE THIS", "cites": ["F1"]}],
        }  # fmt: skip
        with self.db.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO rca_artifacts (id, tenant_id, case_id, outcome, artifact_json, "
                    "created_ts) VALUES ('rca_1', :t, :c, 'SUPPORTED', :a, :now)"
                ),
                {"t": TENANT, "c": CASE, "a": json.dumps(artifact),
                 "now": int(self.clock.now().timestamp())},
            )  # fmt: skip

    def recover(self) -> None:
        self.clock.advance(20)
        self.rca()
        self.world.runbooks.start(CASE, TRACE, _matches(self.world.sop), "rca_1")
        self.clock.advance(100)
        assert self.world.approve_and_run().status == "sent"
        self.clock.advance(30)
        assert self.world.runbooks.advance() == 1

    def resolve(self, **kw: Any) -> None:
        self.clock.advance(60)
        given: dict[str, Any] = {
            "classification": LABEL, "severity": Severity.P2, "cause": "right", "drill": False,
            "recovery": Recovery((RecoveryStep("service_restart", "feed"),), "alert_resolved"),
        }  # fmt: skip
        self.lifecycle.record_outcome(
            CASE, "user_ada", grants=APPROVER, labels=[LABEL, "runtime/down"], **(given | kw)
        )

    def reopen(self) -> None:
        self.clock.advance(600)
        with self.db.begin() as conn:
            conn.execute(
                sa.text("UPDATE cases SET status = 'reopened', resolved_ts = NULL WHERE id = :c"),
                {"c": CASE},
            )

    def drafted(self) -> ReviewView:
        view = self.reviews.for_case(CASE)
        assert view is not None
        return view

    def publish(self, view: ReviewView, text: ReviewText = DONE) -> None:
        self.reviews.publish(
            view.id, text, revision=view.revision, actor="user_bob", grants=APPROVER
        )

    def actions(self) -> list[tuple[str, str]]:
        with self.uow:
            events = self.sink.trace_events(TRACE, TENANT)
        return [(str(e.payload["action"]), e.actor) for e in events if e.kind is EventKind.REVIEW]


@pytest.fixture
def incident(  # noqa: PLR0913, PLR0917 — the fixtures a full case needs
    db: Any, uow: Any, clock: Any, ids: Any, aead: Any, master_key: bytes
) -> Iterator[Incident]:
    yield Incident(db, uow, clock, ids, aead, master_key)


def _texts(view: ReviewView, section: str) -> list[str]:
    return [line["text"] for line in view.facts["sections"][section]]


def test_review_drafted_on_resolution(incident: Incident) -> None:
    incident.recover()
    assert incident.reviews.draft_due() == 0, "the case is still open"
    incident.resolve()
    assert incident.reviews.draft_due() == 1
    assert incident.reviews.draft_due() == 0, "one review per case"
    view = incident.drafted()
    assert (view.version, view.state, view.outdated) == (1, "draft", False)
    assert view.title == "runtime/stalled on feed"
    assert "Duration: 3 min 30 s, from the case opening to its resolution." in _texts(
        view, "summary"
    )
    assert _texts(view, "timeline") == [
        "The first alert arrived and the case opened.",
        "RCA returned SUPPORTED for compose_stalled.",
        "The agent proposed: service restart of proj-consumer-1.",
        "An approver approved: service restart of proj-consumer-1.",
        "Carried out: service restart of proj-consumer-1.",
        "Step verified: service restart of proj-consumer-1.",
        "The agent proposed: service restart of proj-feed-1.",
        "The case was resolved.",
    ]
    assert _texts(view, "cause") == [
        "RCA's verdict: SUPPORTED, for compose_stalled.",
        "Confirmed: a person recorded compose_stalled as the real cause.",
        "Check s1 (compose_stalled): held.",
        "Check s2 (disk_full): not run.",
    ]
    assert _texts(view, "recovery") == [
        "Runbook step sop-feed/consumer: service restart of proj-consumer-1, verified.",
        "A person restarted feed.",
        "Confirmed by the alert resolving.",
    ]
    assert _texts(view, "stages") == [
        "To triage: not recorded.",
        "To the RCA's verdict: 20 s.",
        "To the first proposal: 20 s.",
        "From a proposal to an approver's first decision: 1 min 40 s.",
        "To resolution: 3 min 30 s.",
    ]
    assert "Check s2 could not run: tool call failed: timeout." in _texts(view, "hindered")
    assert "MODEL WROTE THIS" not in json.dumps(view.facts), "no model text (ADR-0035 §2)"
    assert incident.actions() == [("drafted", "system")]


def test_false_alarm_gets_no_review(incident: Incident) -> None:
    incident.resolve(classification=None, severity=None, cause=None, false_alarm=True)
    assert incident.reviews.draft_due() == 0
    assert incident.reviews.for_case(CASE) is None
    asked = incident.reviews.draft(CASE, actor="user_ada", grants=ANALYST)
    assert "Recorded as a false alarm: nothing was wrong." in _texts(
        incident.reviews.view(asked), "summary"
    ), "a person can still ask for one"


def test_only_the_configured_severities_are_drafted(incident: Incident) -> None:
    incident.resolve(severity=Severity.P3, drill=True)
    assert incident.service(severities=[Severity.P1, Severity.P2]).draft_due() == 0
    assert incident.service(severities=[Severity.P3]).draft_due() == 1, "the recorded one counts"
    view = incident.drafted()
    assert view.title.endswith("(drill)")
    assert "Triage's severity was corrected, from P2 to P3." in _texts(view, "hindered")


def test_an_old_resolution_is_drafted_only_when_asked(incident: Incident) -> None:
    incident.resolve()
    incident.clock.advance(DRAFT_WINDOW.total_seconds() + 1)
    assert incident.reviews.draft_due() == 0, "an upgrade doesn't draft the whole history"
    assert incident.reviews.draft(CASE, actor="user_ada", grants=ANALYST)


def test_one_bad_case_does_not_stop_the_others(incident: Incident) -> None:
    incident.resolve()
    with incident.db.begin() as conn:
        conn.execute(
            sa.text(
                "INSERT INTO cases (id, tenant_id, fingerprint, origin, status, opened_ts, "
                "last_alert_ts, resolved_ts, trace_id) SELECT 'case_bad', tenant_id, 'fp2', "
                "origin, status, opened_ts, last_alert_ts, resolved_ts - 1, 'tr_bad' FROM cases "
                "WHERE id = :c"
            ),
            {"c": CASE},
        )
        conn.execute(
            sa.text(
                "INSERT INTO events (id, tenant_id, trace_id, span_id, kind, actor, status, "
                "payload_enc, ts_ms) VALUES ('evt_bad', :t, 'tr_bad', 's', 'sync', 'x', 'ok', "
                ":p, 1)"
            ),
            {"t": TENANT, "p": b"not an envelope"},
        )
    assert incident.reviews.draft_due() == 1
    assert incident.reviews.for_case("case_bad") is None and incident.drafted()


def test_review_line_cites_its_evidence(incident: Incident) -> None:
    incident.recover()
    incident.resolve()
    incident.reviews.draft_due()
    view = incident.drafted()
    assert set(view.facts["sections"]) == set(SECTIONS)
    lines = [line for section in view.facts["sections"].values() for line in section]
    assert all(line["evidence"] for line in lines if line["recorded"]), "every fact has a source"
    (verified,) = [x for x in view.facts["sections"]["timeline"] if x["text"].startswith("Step")]
    ((kind, ref),) = [(e["kind"], e["ref"]) for e in verified["evidence"]]
    with incident.db.connect() as conn:
        found = conn.execute(
            sa.text("SELECT id FROM proposals WHERE id = :p AND status = 'executed'"), {"p": ref}
        ).scalar()
    assert kind == "proposal" and found == ref


def test_storm_cases_link_to_each_other(incident: Incident) -> None:
    incident.resolve()
    with incident.db.begin() as conn:
        conn.execute(
            sa.text(
                "INSERT INTO case_groups (id, tenant_id, opened_ts, rule) "
                "VALUES ('grp_1', :t, 1, 'a')"
            ),
            {"t": TENANT},
        )
        conn.execute(
            sa.text(
                "INSERT INTO cases (id, tenant_id, fingerprint, origin, status, opened_ts, "
                "last_alert_ts, trace_id) VALUES ('case_other', :t, 'fp2', 'alert', 'open', 1, 1, "
                "'tr_other')"
            ),
            {"t": TENANT},
        )
        conn.execute(sa.text("UPDATE cases SET group_id = 'grp_1'"))
    incident.reviews.draft_due()
    line = incident.drafted().facts["sections"]["summary"][-1]
    assert line["text"] == "Part of an alert storm, with 1 other case."
    assert line["evidence"] == [{"kind": "case", "ref": "case_other"}]


def test_review_missing_fact_says_not_recorded(incident: Incident) -> None:
    with incident.db.begin() as conn:  # a case its source resolved: no RCA, no outcome
        conn.execute(
            sa.text(
                "UPDATE cases SET status = 'resolved', resolved_ts = :now, service = NULL, "
                "classification = NULL, severity = NULL WHERE id = :c"
            ),
            {"now": int(incident.clock.now().timestamp()), "c": CASE},
        )
    incident.reviews.draft_due()
    view = incident.drafted()
    summary = _texts(view, "summary")
    assert {"Service: not recorded.", "Label: not recorded.", "Severity: not recorded."} <= set(
        summary
    )
    assert any(
        "When the failure itself began: not recorded." in s and "when the case opened" in s
        for s in summary
    ), "the case opening isn't presented as the start of the failure"
    assert _texts(view, "cause") == ["Cause: not recorded. No RCA ran on this case."]
    assert _texts(view, "recovery") == [
        "What was done to recover: not recorded.",
        "How a person knew it had recovered: not recorded.",
    ]


def test_an_unconfirmed_cause_is_never_called_confirmed(incident: Incident) -> None:
    incident.rca()
    incident.resolve(cause="wrong")
    incident.reviews.draft_due()
    cause = _texts(incident.drafted(), "cause")
    assert "A person recorded that compose_stalled was not the cause." in cause
    assert "The real cause: not recorded." in cause
    assert not any("onfirmed" in c for c in cause)
    assert "RCA named the wrong cause: compose_stalled." in _texts(incident.drafted(), "hindered")


def test_review_names_no_person(incident: Incident) -> None:
    incident.recover()
    with incident.db.begin() as conn:
        conn.execute(sa.text("UPDATE approvals SET reason = 'user_ada: ok, ask user_bob'"))
    incident.resolve()
    incident.reviews.draft_due()
    incident.publish(incident.drafted())
    view = incident.drafted()
    for text in (json.dumps(view.facts), view.markdown()):
        assert "user_ada" not in text and "user_bob" not in text and "@" not in text
        assert "n approver approved" in text


def test_review_publish_needs_both_answers(incident: Incident) -> None:
    incident.resolve()
    incident.reviews.draft_due()
    view = incident.drafted()
    half = ReviewText.of({"impact": "none", "lessons": "  "}, {})
    with pytest.raises(DomainValidationError, match="answer before publishing: Lessons"):
        incident.publish(view, half)
    assert incident.drafted().state == "draft"
    with pytest.raises(AuthorizationDenied):
        incident.reviews.publish(view.id, DONE, revision=0, actor="user_ada", grants=ANALYST)
    elsewhere = [RoleGrant(Role.APPROVER, "service:ledger")]
    with pytest.raises(AuthorizationDenied):
        incident.reviews.publish(view.id, DONE, revision=0, actor="user_ada", grants=elsewhere)
    incident.publish(view)
    assert incident.drafted().state == "published", '"none" is an answer'
    assert incident.actions() == [("drafted", "system"), ("published", "user_bob")]
    assert incident.reviews.counts() == {"cases": 1, "published": 1, "never_published": 0}


def test_a_save_never_overwrites_another(incident: Incident) -> None:
    incident.resolve()
    incident.reviews.draft_due()
    view = incident.drafted()
    note = ReviewText.of({}, {"cause": "It was the lock, not the feed."})
    incident.reviews.save(view.id, note, revision=0, actor="user_ada", grants=ANALYST)
    with pytest.raises(ConcurrencyConflict, match="someone else saved"):
        incident.reviews.save(view.id, DONE, revision=0, actor="user_bob", grants=ANALYST)
    assert incident.drafted().text == note
    with pytest.raises(DomainValidationError, match="characters"):
        ReviewText.of({"impact": "x" * 20_001}, {})


def test_published_review_is_immutable(incident: Incident) -> None:
    incident.resolve()
    incident.reviews.draft_due()
    first = incident.drafted()
    incident.publish(first)
    with pytest.raises(ConcurrencyConflict, match="never changes"):
        incident.publish(incident.drafted())
    for change in ("text_json = '{}'", "facts_json = '{}'", "state = 'draft'"):
        with (
            pytest.raises(sa.exc.DatabaseError, match="published review never changes"),
            incident.db.begin() as conn,
        ):
            conn.execute(sa.text(f"UPDATE incident_reviews SET {change}"))  # noqa: S608
    second = incident.reviews.revise(first.id, actor="user_ada", grants=ANALYST)
    view = incident.drafted()
    assert (view.id, view.version, view.state) == (second, 2, "draft")
    assert view.text == DONE and view.facts == first.facts
    assert incident.reviews.find(CASE, version=1).state == "published"
    assert [v for v, _, _ in incident.reviews.versions(CASE)] == [2, 1]
    assert incident.reviews.draft_due() == 0, "a revision isn't a missing review"


def test_a_reopened_case_makes_its_review_out_of_date(incident: Incident) -> None:
    incident.resolve()
    incident.reviews.draft_due()
    view = incident.drafted()
    incident.reviews.save(view.id, DONE, revision=0, actor="user_ada", grants=ANALYST)
    incident.reopen()
    view = incident.drafted()
    assert view.outdated and "**Out of date:**" in view.markdown()
    with pytest.raises(ConcurrencyConflict, match="out of date"):
        incident.publish(view)
    with pytest.raises(DomainValidationError, match="once the case is resolved"):
        incident.reviews.draft(CASE, actor="user_ada", grants=ANALYST)
    incident.resolve()
    assert incident.reviews.draft_due() == 1
    again = incident.drafted()
    assert (again.version, again.outdated) == (2, False)
    assert again.text == DONE, "what people wrote isn't lost"
    with pytest.raises(ConcurrencyConflict, match="newer version"):
        incident.publish(view)


def _sweep(incident: Incident, reviews_days: int | None) -> dict[str, int]:
    return RetentionService(
        uow=incident.uow, store=SqlRetention(incident.uow), events=incident.sink,
        ids=incident.ids, clock=incident.clock, tenant_id=TENANT,
        events_days=30, alerts_days=30, comms_days=30, reviews_days=reviews_days,
    ).sweep()  # fmt: skip


def test_review_survives_event_retention(incident: Incident) -> None:
    incident.recover()
    incident.resolve()
    incident.reviews.draft_due()
    before = incident.drafted()
    incident.publish(before)
    incident.clock.advance(timedelta(days=60).total_seconds())
    assert _sweep(incident, None)["events"] > 0
    after = incident.drafted()
    assert after.facts == before.facts
    assert "incident_reviews" not in _sweep(incident, None), "kept unless a limit is set"
    assert _sweep(incident, 90)["incident_reviews"] == 0
    assert _sweep(incident, 30)["incident_reviews"] == 1
    with pytest.raises(NotFound):
        incident.reviews.view(after.id)


def test_review_no_secrets(incident: Incident) -> None:
    incident.rca(why=f"tool call failed: bad key {SECRET}")
    incident.resolve()
    incident.reviews.draft_due()
    view = incident.drafted()
    text = ReviewText.of({"impact": f"we rotated {SECRET}"}, {"cause": SECRET})
    incident.reviews.save(view.id, text, revision=0, actor="user_ada", grants=ANALYST)
    with incident.db.connect() as conn:
        stored = conn.execute(sa.text("SELECT facts_json, text_json FROM incident_reviews")).one()
    assert SECRET not in stored[0] and SECRET not in stored[1]
    assert "<AWS_ACCESS_KEY_1>" in stored[0] and "<AWS_ACCESS_KEY_1>" in stored[1]


def test_review_tenant_scoped(incident: Incident) -> None:
    incident.resolve()
    other = incident.service("beta")
    assert other.draft_due() == 0
    incident.reviews.draft_due()
    view = incident.drafted()
    assert other.recent() == [] and other.versions(CASE) == []
    assert other.counts()["cases"] == 0 and other.for_case(CASE) is None
    with pytest.raises(NotFound):
        other.view(view.id)
    with pytest.raises(NotFound):
        other.draft(CASE, actor="user_eve", grants=APPROVER)
    with pytest.raises(NotFound):
        other.publish(view.id, DONE, revision=0, actor="user_eve", grants=APPROVER)


def test_the_audit_report_records_who_reviewed(incident: Incident) -> None:
    from tests.unit.test_audit_report import _service  # noqa: PLC0415

    incident.resolve()
    incident.reviews.draft_due()
    incident.publish(incident.drafted())
    audit: AuditReportService = _service(incident.uow, incident.sink, incident.clock, incident.key)
    seen = [x["actor"] for x in audit.report(CASE)["timeline"] if x["kind"] == "review"]
    assert seen == ["system", "user_bob"], "names stay in the audit report"


def test_markdown_shows_whose_text_is_whose(incident: Incident) -> None:
    incident.resolve()
    incident.reviews.draft_due()
    view = incident.drafted()
    text = ReviewText.of({"impact": "Prices were late."}, {"cause": "A lock was held."})
    incident.reviews.save(view.id, text, revision=0, actor="user_ada", grants=ANALYST)
    out = incident.drafted().markdown()
    assert out.startswith("# Post-incident review: runtime/stalled on feed\n")
    assert "version 1. Draft, not published." in out
    assert "**Added by a person:**\n\nA lock was held." in out
    assert "## Customer impact\n\nPrices were late." in out
    assert f"_Not answered yet: {QUESTIONS['lessons'][1]}_" in out


def test_review_config_and_durations() -> None:
    assert ReviewsConfig().enabled and len(ReviewsConfig().severities) == 4
    assert ReviewsConfig.model_validate({"severities": ["P1"]}).severities == [Severity.P1]
    with pytest.raises(ValueError, match="greater than or equal to 30"):
        Retention(events_days=1, comms_days=1, alerts_days=1, reviews_days=1)
    assert [duration(s) for s in (0, 95, 3600, 90_061)] == ["0 s", "1 min 35 s", "1 h", "1 d 1 h"]


def test_a_person_edits_and_publishes_on_the_page(incident: Incident) -> None:
    from sentinelwarden.adapters.fakes.oidc import FakeOIDC  # noqa: PLC0415
    from tests.unit.api_support import ADA, BOB, login, logout, make_client  # noqa: PLC0415

    incident.recover()
    incident.resolve()
    incident.reviews.draft_due()
    oidc = FakeOIDC()
    http = make_client(incident.db, incident.clock, incident.ids, incident.key, oidc)
    login(http, oidc, ADA)  # the first sign-in is the admin
    view = incident.drafted()
    url = f"/ui/reviews/{view.id}"
    assert url in http.get(f"/ui/cases/{CASE}").text
    assert url in http.get("/ui/reviews").text
    page = http.get(url).text
    assert "Save and publish" in page and "Who was affected" in page
    assert '<a class="cite" href="/ui/proposals/' in page

    def post(path: str, **fields: str) -> Any:
        form = {"csrf_token": str(http.cookies.get("sa_csrf")), **fields}
        return http.post(path, data=form, follow_redirects=False)

    refused = post(url, revision="0", action="publish", answer_impact="<b>12 min</b>")
    assert refused.status_code == 422 and "answer before publishing: Lessons" in refused.text
    assert "&lt;b&gt;12 min&lt;/b&gt;" in refused.text, "what was typed is kept, as text"
    answers = {"answer_impact": "<b>12 min</b>", "answer_lessons": "none", "note_cause": "A lock."}
    assert post(url, revision="x", action="save", **answers).status_code == 409
    assert post(url, revision="0", action="publish", **answers).status_code == 303
    page = http.get(url).text
    assert "a published version never changes" in page and "Save draft" not in page
    assert "Added by a person" in page and "<b>12 min</b>" not in page
    assert "never published" in http.get("/ui/stats").text
    got = http.get(f"{url}/export")
    assert got.headers["content-type"].startswith("text/markdown")
    assert got.headers["content-disposition"] == f'attachment; filename="review-{CASE}-v1.md"'
    revised = post(f"{url}/revise")
    assert revised.status_code == 303 and "version 2" in http.get(revised.headers["location"]).text

    logout(http)
    login(http, oidc, BOB)
    with incident.db.begin() as conn:
        conn.execute(
            sa.text(
                "INSERT INTO role_assignments (user_id, tenant_id, role, scope, granted_ts) "
                "VALUES ('sub-bob', :t, 'viewer', '*', 0)"
            ),
            {"t": TENANT},
        )
    assert "Save draft" not in http.get(revised.headers["location"]).text
    assert post(revised.headers["location"], revision="0", action="save").status_code == 403
    assert post(f"/ui/cases/{CASE}/review").status_code == 403


def test_review_export_command(
    incident: Incident, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    from typer.testing import CliRunner  # noqa: PLC0415

    from sentinelwarden.entrypoints.cli import review as command  # noqa: PLC0415
    from sentinelwarden.entrypoints.cli.main import app  # noqa: PLC0415

    incident.resolve()
    incident.reviews.draft_due()

    def export(_config: Any, _key: Any, ref: str, *, version: int | None) -> Any:
        view = incident.reviews.find(ref, version)
        return view, view.markdown()

    monkeypatch.setattr(command, "export_review", export)
    monkeypatch.setattr(command, "load_config_default", lambda _path: None)
    monkeypatch.setattr(command, "resolve_master_key", lambda: b"")
    runner = CliRunner()
    shown = runner.invoke(app, ["review", "export", CASE])
    assert shown.exit_code == 0 and shown.output == incident.drafted().markdown()
    out = tmp_path / "review.md"
    wrote = runner.invoke(app, ["review", "export", incident.drafted().id, "--out", str(out)])
    assert "(version 1, draft)" in wrote.output and out.read_text() == shown.output
    assert runner.invoke(app, ["review", "export", CASE, "--version", "7"]).exit_code == 4
