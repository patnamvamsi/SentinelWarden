"""WP-441 (ADR-0040): a person causes a failure, and the product only times and scores it."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

import pytest
import sqlalchemy as sa

from sentinelwarden.adapters.fakes.oidc import FakeOIDC
from sentinelwarden.app.drills import Drills, DrillView
from sentinelwarden.bootstrap import _drills
from sentinelwarden.domain.errors import (
    AuthorizationDenied,
    ConcurrencyConflict,
    DomainValidationError,
    NotFound,
)
from sentinelwarden.domain.rbac import RoleGrant
from sentinelwarden.domain.roles import Role
from tests.unit.api_support import ADA, BOB, TENANT, catalog, login, make_client, seed_users

pytestmark = pytest.mark.unit

KEY = b"test" * 8
CATALOG = catalog("payments", "ledger")
DOWN, STALLED = "runtime/down", "runtime/stalled"
ADMIN = (RoleGrant(Role.ADMIN),)


def _labels(service: str | None) -> list[str]:
    return [DOWN, STALLED]


@dataclass
class World:
    db: Any
    clock: Any
    ids: Any
    n: int = field(default=0)

    def drills(self, tenant: str = TENANT) -> Drills:
        return _drills(self.db, KEY, tenant, self.clock, self.ids, CATALOG, _labels)

    def start(self, service: str = "payments", label: str = DOWN, **kw: Any) -> str:
        return self.drills().start(service, label, actor="user_ada", grants=ADMIN, **kw)

    def stop(self, drill: str) -> None:
        self.drills().stop(drill, actor="user_ada", grants=ADMIN)

    def view(self) -> DrillView:
        return self.drills().recent()[0]

    def marks(self) -> tuple[str, dict[str, str]]:
        s = self.view().score
        return s.result, {c.name: c.mark for c in s.checks}

    def case(self, service: str = "payments", label: str | None = DOWN) -> str:
        """An alert opens a case now, and triage gives it a label."""
        self.n += 1
        case = f"case_{self.n:02d}"
        with self.db.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO cases (id, tenant_id, fingerprint, origin, status, opened_ts, "
                    "last_alert_ts, trace_id, service, decision_json) VALUES (:id, :t, :id, "
                    "'alert', 'triaged', :now, :now, :id, :s, :d)"
                ),
                {
                    "id": case, "t": TENANT, "s": service,
                    "now": int(self.clock.now().timestamp()),
                    "d": json.dumps({"outcome": "routed", "classification": label}),
                },
            )  # fmt: skip
        return case

    def resolve(self, case: str, **outcome: Any) -> None:
        payload = {"source": "case", "cause": "right", "drill": True} | outcome
        self.n += 1
        with self.db.begin() as conn:
            conn.execute(
                sa.text("UPDATE cases SET status = 'resolved', resolved_ts = :now WHERE id = :id"),
                {"id": case, "now": int(self.clock.now().timestamp())},
            )
            conn.execute(
                sa.text(
                    "INSERT INTO feedback (id, tenant_id, case_id, kind, payload, ts) "
                    "VALUES (:id, :t, :c, 'outcome', :p, :n)"
                ),
                {"id": f"fb_{self.n}", "t": TENANT, "c": case, "p": json.dumps(payload),
                 "n": self.n},
            )  # fmt: skip


@pytest.fixture
def world(db: Any, clock: Any, ids: Any) -> World:
    return World(db, clock, ids)


def test_drill_passes_when_noticed_named_and_explained(world: World) -> None:
    drill = world.start()
    assert world.marks() == ("waiting", dict.fromkeys(("noticed", "label", "cause"), "waiting"))
    world.clock.advance(150)
    world.case("ledger")
    case = world.case()
    world.clock.advance(300)
    world.stop(drill)
    assert world.marks() == (
        "waiting",
        {"noticed": "passed", "label": "passed", "cause": "waiting"},
    )
    world.resolve(case)
    view = world.view()
    assert (view.score.result, view.score.case_id) == ("passed", case)
    assert (view.score.noticed_s, view.score.lasted_s) == (150, 450)
    assert view.score.checks[0].text == "a case opened after 2 min 30 s"
    assert [s for _, s in view.others] == ["ledger"]


def test_drill_nobody_noticed_fails(world: World) -> None:
    drill = world.start(limit_min=5)
    world.clock.advance(120)
    world.stop(drill)
    assert world.marks()[0] == "waiting", "the alert may still be on its way"
    world.clock.advance(200)
    assert world.marks() == (
        "failed",
        {"noticed": "failed", "label": "unknown", "cause": "unknown"},
    )
    world.case()
    assert world.view().score.case_id is None, "a case after the drill isn't its case"


def test_drill_noticed_late_or_misread_fails(world: World) -> None:
    drill = world.start(limit_min=5)
    world.clock.advance(400)
    case = world.case(label=STALLED)
    world.stop(drill)
    world.resolve(case, cause=None)
    result, marks = world.marks()
    assert result == "failed" and set(marks.values()) == {"failed"}
    texts = [c.text for c in world.view().score.checks]
    assert texts == [
        "a case opened after 6 min 40 s, not within 5 min",
        "triage called it runtime/stalled, not runtime/down",
        "the RCA named no cause",
    ]


def test_drill_judges_the_case_with_the_expected_label(world: World) -> None:
    drill = world.start()
    world.case(label=STALLED)
    world.clock.advance(60)
    expected = world.case()
    world.stop(drill)
    assert world.view().score.case_id == expected
    world.resolve(expected, drill=False)
    assert "recorded as a real incident" in world.view().score.warning


def test_drill_one_at_a_time_and_never_beside_an_open_case(world: World) -> None:
    drill = world.start()
    with pytest.raises(DomainValidationError, match="already running"):
        world.start()
    world.stop(drill)
    with pytest.raises(ConcurrencyConflict):
        world.stop(drill)
    case = world.case()
    with pytest.raises(DomainValidationError, match=f"open case \\({case}\\)"):
        world.start()
    world.start("ledger")
    for bad in (("nope", DOWN), ("payments", "no/label")):
        with pytest.raises(DomainValidationError):
            world.start(*bad)
    with pytest.raises(DomainValidationError, match="1 to 120 minutes"):
        world.start(limit_min=0)
    with pytest.raises(NotFound):
        world.stop("drill_nope")


def test_drill_cancelled_counts_for_nothing(world: World) -> None:
    drill = world.start()
    case = world.case()
    assert world.drills().covers_case(case)
    world.drills().cancel(drill, actor="user_ada", grants=ADMIN)
    assert world.view().score.result == "cancelled"
    assert not world.drills().covers_case(case)
    assert world.drills().never() == ["ledger", "payments"]


def test_drill_needs_a_role_over_the_service(world: World) -> None:
    only_ledger = (RoleGrant(Role.ANALYST, "service:ledger"),)
    drills = world.drills()
    with pytest.raises(AuthorizationDenied):
        drills.start("payments", DOWN, actor="user_bob", grants=only_ledger)
    assert [s for s, _ in drills.options(only_ledger)] == ["ledger"]
    drill = world.start()
    with pytest.raises(AuthorizationDenied):
        drills.stop(drill, actor="user_bob", grants=only_ledger)


def test_drill_tenant_scoped(world: World) -> None:
    drill = world.start()
    other = world.drills("t_other")
    assert other.recent() == [] and not other.covers_case(world.case())
    with pytest.raises(NotFound):
        other.stop(drill, actor="user_eve", grants=ADMIN)


def test_drill_changes_nothing_but_its_own_clock(world: World) -> None:
    """INV: no proposal, no outbox row, no action of any kind."""
    drill = world.start()
    world.stop(drill)
    with world.db.connect() as conn:
        for table in ("proposals", "outbox", "approvals", "cases", "webhook_inbox"):
            count = conn.execute(sa.text(f"SELECT COUNT(*) FROM {table}")).scalar()  # noqa: S608
            assert count == 0, table


def test_the_drills_page(world: World) -> None:
    seed_users(world.db, (BOB.sub, "viewer"))
    oidc = FakeOIDC()
    http = make_client(
        world.db, world.clock, world.ids, KEY, oidc, cat=CATALOG, outcome_labels=_labels
    )
    login(http, oidc, ADA)
    page = http.get("/ui/drills").text
    assert "No drill yet" in page and "ledger, payments" in page

    def post(path: str, **form: str) -> Any:
        data = {"csrf_token": http.cookies["sa_csrf"]} | form
        return http.post(path, data=data, follow_redirects=False)

    assert post("/ui/drills", target="", limit_min="5").status_code == 422
    assert post("/ui/drills", target=f"payments|{DOWN}", limit_min="x").status_code == 422
    assert post("/ui/drills", target=f"payments|{DOWN}", limit_min="5").status_code == 303
    assert "one should open within 5 min" in http.get("/ui/drills").text
    case = world.case()
    page = http.get(f"/ui/cases/{case}").text
    assert 'name="drill" checked' in page and "one was running" in page
    drill = world.view().drill.id
    assert post(f"/ui/drills/{drill}", action="stop").status_code == 303
    assert "Triage called it" in http.get("/ui/drills").text.replace("triage", "Triage")
    login(http, oidc, BOB)
    assert "Start the clock" not in http.get("/ui/drills").text
    assert post("/ui/drills", target=f"ledger|{DOWN}", limit_min="5").status_code == 403


def test_the_drill_command(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    from typer.testing import CliRunner  # noqa: PLC0415

    from sentinelwarden.entrypoints.cli import drill as cli  # noqa: PLC0415
    from sentinelwarden.entrypoints.cli.main import app  # noqa: PLC0415

    monkeypatch.setattr(cli, "load_config_default", lambda path: "cfg")
    monkeypatch.setattr(cli, "resolve_master_key", lambda: KEY)
    monkeypatch.setattr(cli, "drill_command", lambda cfg, key, use: use(world.drills()))

    def run(*args: str) -> tuple[int, str]:
        done = CliRunner().invoke(app, ["drill", *args])
        return done.exit_code, done.output

    assert run("list") == (0, "no drill yet\n")
    assert run("start", "payments", "no/label", "--by", "ada")[0] == 5
    assert run("start", "payments", DOWN, "--by", "ada", "--within", "3")[0] == 0
    world.case()
    assert "payments  runtime/down  running" in run("list")[1]
    assert run("stop", "payments", "--by", "ada") == (0, "payments: ended\n")
    assert run("stop", "payments", "--by", "ada")[0] == 4
