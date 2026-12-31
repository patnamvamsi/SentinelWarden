"""WP-402 (ADR-0035 §4, §5): a review's follow-up actions, and the 24 h check for a repeat."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
import sqlalchemy as sa

from sentinelwarden.adapters.db.uow import SqlUnitOfWork
from sentinelwarden.app.review_follow_up import ReviewFollowUp
from sentinelwarden.bootstrap import review_follow_up
from sentinelwarden.domain.errors import AuthorizationDenied, DomainValidationError, NotFound
from sentinelwarden.domain.rbac import RoleGrant
from sentinelwarden.domain.roles import Role
from tests.unit.test_reviews import (  # noqa: F401 — the fixture
    ANALYST,
    SECRET,
    Incident,
    _sweep,
    incident,
)
from tests.unit.test_runbook_steps import CASE, TENANT

pytestmark = pytest.mark.unit


def _follow_up(incident: Incident, tenant: str = TENANT) -> ReviewFollowUp:  # noqa: F811
    return review_follow_up(
        SqlUnitOfWork(incident.db), incident.key, tenant, incident.clock, incident.ids
    )


def _due(incident: Incident, days: int) -> str:  # noqa: F811
    return str((incident.clock.now() + timedelta(days=days)).date())


def _add(incident: Incident, title: str = "Alert on lock waits", **kw: Any) -> str:  # noqa: F811
    given = {"owner_id": "user_bob", "due_on": _due(incident, 7), "actor": "user_ada",
             "grants": ANALYST}  # fmt: skip
    return _follow_up(incident).add(CASE, title=title, **(given | kw))


@pytest.fixture
def reviewed(incident: Incident) -> Incident:  # noqa: F811
    incident.resolve()
    incident.reviews.draft_due()
    return incident


def _case(world: Incident, case_id: str, fingerprint: str, opened_ts: int) -> None:
    with world.db.begin() as conn:
        conn.execute(
            sa.text(
                "INSERT INTO cases (id, tenant_id, fingerprint, origin, status, opened_ts, "
                "last_alert_ts, trace_id) VALUES (:id, :t, :f, 'alert', 'resolved', :o, :o, :id)"
            ),
            {"id": case_id, "t": TENANT, "f": fingerprint, "o": opened_ts},
        )


def test_review_action_overdue_on_stats(reviewed: Incident) -> None:
    from sentinelwarden.adapters.fakes.oidc import FakeOIDC  # noqa: PLC0415
    from tests.unit.api_support import ADA, login, make_client  # noqa: PLC0415

    late, closed = _add(reviewed), _add(reviewed, "Write the runbook")
    follow_up = _follow_up(reviewed)
    follow_up.change(
        closed, owner_id="user_bob", due_on=_due(reviewed, 7), state="done", reason="",
        actor="user_ada", grants=ANALYST,
    )  # fmt: skip
    reviewed.clock.advance(timedelta(days=7).total_seconds())
    assert follow_up.overdue() == [], "due today isn't overdue"
    reviewed.clock.advance(timedelta(days=1).total_seconds())
    assert [a.id for a in follow_up.overdue()] == [late] and follow_up.open_count() == 1
    assert follow_up.of_case(CASE)[0].line().endswith("(overdue)")

    oidc = FakeOIDC()
    http = make_client(reviewed.db, reviewed.clock, reviewed.ids, reviewed.key, oidc)
    login(http, oidc, ADA)
    page = http.get("/ui/stats").text
    assert "1 open" in page and "1 overdue" in page and "Alert on lock waits" in page
    assert "Write the runbook" not in page


def test_dropped_action_needs_reason(reviewed: Incident) -> None:
    action = _add(reviewed)
    follow_up = _follow_up(reviewed)

    def change(state: str, reason: str = "", **kw: Any) -> None:
        given = {"owner_id": "user_bob", "due_on": _due(reviewed, 7), "actor": "user_ada",
                 "grants": ANALYST}  # fmt: skip
        follow_up.change(action, state=state, reason=reason, **(given | kw))

    with pytest.raises(DomainValidationError, match="say why"):
        change("dropped", "  ")
    with (
        pytest.raises(sa.exc.IntegrityError),
        reviewed.db.begin() as conn,
    ):
        conn.execute(sa.text("UPDATE review_actions SET state = 'dropped'"))
    change("dropped", "the feed is being retired")
    (dropped,) = follow_up.of_case(CASE)
    assert dropped.line().endswith("Dropped because: the feed is being retired")
    change("open")
    assert follow_up.of_case(CASE)[0].reason is None, "open again, with no reason left over"
    with pytest.raises(DomainValidationError, match="open, done or dropped"):
        change("fixed")
    with pytest.raises(AuthorizationDenied):
        change("done", grants=[RoleGrant(Role.VIEWER)])
    assert [a for a, _ in reviewed.actions()] == [
        "drafted", "action_added", "action_changed", "action_changed",
    ]  # fmt: skip


def test_an_action_needs_a_title_an_owner_and_a_date(reviewed: Incident) -> None:
    for bad, why in (
        ({"title": " "}, "what has to be done"),
        ({"owner_id": "user_eve"}, "who owns"),
        ({"due_on": "soon"}, "pick a due date"),
        ({"due_on": _due(reviewed, -1)}, "hasn't passed"),
    ):
        with pytest.raises(DomainValidationError, match=why):
            _add(reviewed, **bad)
    with pytest.raises(AuthorizationDenied):
        _add(reviewed, grants=[RoleGrant(Role.ANALYST, "service:ledger")])
    _add(reviewed, f"Rotate {SECRET}")
    assert _follow_up(reviewed).of_case(CASE)[0].title == "Rotate <AWS_ACCESS_KEY_1>"
    beta = _follow_up(reviewed, "beta")
    assert beta.of_case(CASE) == [] and beta.owners() == [] and beta.open_count() == 0
    with pytest.raises(NotFound):
        beta.change(
            _add(reviewed), owner_id="user_bob", due_on=_due(reviewed, 7), state="done",
            reason="", actor="user_eve", grants=ANALYST,
        )  # fmt: skip


def test_an_action_needs_a_review(incident: Incident) -> None:  # noqa: F811
    with pytest.raises(NotFound, match="no review"):
        _add(incident)


def test_repeat_check_links_the_new_case(reviewed: Incident) -> None:
    resolved = int(reviewed.clock.now().timestamp())
    _case(reviewed, "case_before", "fp", resolved - 5_000)
    _case(reviewed, "case_unrelated", "fp_other", resolved + 60)
    _case(reviewed, "case_again", "fp", resolved + 3_600)
    follow_up = _follow_up(reviewed)
    reviewed.clock.advance(24 * 3600 - 1)
    assert follow_up.check_repeats() == 0, "not a day yet"
    assert follow_up.repeat(CASE).text.startswith("Not checked yet")
    reviewed.clock.advance(1)
    assert follow_up.check_repeats() == 1
    assert follow_up.check_repeats() == 0, "checked once"
    found = follow_up.repeat(CASE)
    assert (found.text, found.case_id) == ("It came back 1 h after it was resolved.", "case_again")
    assert reviewed.actions()[-1] == ("repeat_checked", "system")
    out = reviewed.drafted().markdown(follow_up.export_sections(CASE))
    assert "- It came back 1 h after it was resolved. Case case_again." in out


def test_repeat_check_never_says_fixed(reviewed: Incident) -> None:
    resolved = int(reviewed.clock.now().timestamp())
    _case(reviewed, "case_later", "fp", resolved + 25 * 3_600)
    reviewed.clock.advance(3 * 24 * 3600)  # the worker was down: the window is still a day
    follow_up = _follow_up(reviewed)
    assert _follow_up(reviewed, "beta").check_repeats() == 0
    assert follow_up.check_repeats() == 1
    found = follow_up.repeat(CASE)
    assert found.case_id is None and found.text.startswith("No repeat seen in the 24 hours")
    assert "silent alerting" in found.text, "it says what it can't tell"
    out = reviewed.drafted().markdown(follow_up.export_sections(CASE)).lower()
    assert "fixed" not in out


def test_a_ticket_case_is_not_checked_for_a_repeat(reviewed: Incident) -> None:
    with reviewed.db.begin() as conn:
        conn.execute(sa.text("UPDATE cases SET origin = 'ticket'"))
    reviewed.clock.advance(2 * 24 * 3600)
    assert _follow_up(reviewed).check_repeats() == 0
    assert "only cases that came from an alert" in _follow_up(reviewed).repeat(CASE).text


def test_a_reopened_case_is_checked_again_after_its_next_resolution(reviewed: Incident) -> None:
    follow_up = _follow_up(reviewed)
    reviewed.clock.advance(24 * 3600)
    assert follow_up.check_repeats() == 1
    reviewed.reopen()
    assert follow_up.repeat(CASE).text == "Not checked: the case is open again."
    reviewed.resolve()
    reviewed.reviews.draft_due()
    assert follow_up.repeat(CASE).text.startswith("Not checked yet")
    reviewed.clock.advance(24 * 3600)
    assert follow_up.check_repeats() == 1


def test_retention_keeps_an_open_action(reviewed: Incident) -> None:
    keep, done = _add(reviewed), _add(reviewed, "Write the runbook")
    follow_up = _follow_up(reviewed)
    follow_up.change(
        done, owner_id="user_bob", due_on=_due(reviewed, 7), state="done", reason="",
        actor="user_ada", grants=ANALYST,
    )  # fmt: skip
    reviewed.clock.advance(24 * 3600)
    follow_up.check_repeats()
    reviewed.clock.advance(60 * 24 * 3600)
    swept = _sweep(reviewed, 30)
    assert (swept["review_actions"], swept["review_repeat_checks"]) == (1, 1)
    assert [a.id for a in follow_up.of_case(CASE)] == [keep], "still to do, however old"


def test_a_person_adds_and_closes_an_action_on_the_page(reviewed: Incident) -> None:
    from sentinelwarden.adapters.fakes.oidc import FakeOIDC  # noqa: PLC0415
    from tests.unit.api_support import ADA, BOB, login, logout, make_client  # noqa: PLC0415

    oidc = FakeOIDC()
    http = make_client(reviewed.db, reviewed.clock, reviewed.ids, reviewed.key, oidc)
    login(http, oidc, ADA)
    view = reviewed.drafted()
    reviewed.publish(view)
    url = f"/ui/reviews/{view.id}"

    def post(path: str, **fields: str) -> Any:
        form = {"csrf_token": str(http.cookies.get("sa_csrf")), **fields}
        return http.post(path, data=form, follow_redirects=False)

    due = _due(reviewed, 7)
    added = post(f"{url}/actions", title="<i>Alert</i>", owner="user_bob", due_on=due)
    assert added.status_code == 303, "a published review still takes follow-ups"
    page = http.get(url).text
    assert "&lt;i&gt;Alert&lt;/i&gt;" in page and f"due {due}" in page
    (action,) = _follow_up(reviewed).of_case(CASE)
    change = f"{url}/actions/{action.id}"
    assert post(change, state="dropped", owner="user_bob", due_on=due).status_code == 422
    assert post(change, state="done", owner="user_bob", due_on=due).status_code == 303
    export = http.get(f"{url}/export").text
    assert "## Follow-up actions" in export and "## Did it come back?" in export
    logout(http)
    login(http, oidc, BOB)  # no role
    assert post(change, state="open", owner="user_bob", due_on=due).status_code == 403
