"""WP-431 (ADR-0039): the fixes people keep doing by hand."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

import pytest
import sqlalchemy as sa

from sentinelwarden.adapters.db.uow import SqlUnitOfWork
from sentinelwarden.adapters.fakes.oidc import FakeOIDC
from sentinelwarden.app.runbook_versions import RunbookVersions
from sentinelwarden.app.toil import ToilService
from sentinelwarden.domain.toil import ToilReport
from tests.unit.api_support import ADA, TENANT, login, make_client
from tests.unit.test_runbook_miner import _RCA, CATALOG, STEPS, _compile

pytestmark = pytest.mark.unit

RESTART = (("service_restart", "feed"),)
Steps = tuple[tuple[str, str], ...]


@dataclass
class World:
    db: Any
    clock: Any
    ids: Any
    n: int = field(default=0)

    @property
    def now(self) -> int:
        return int(self.clock.now().timestamp())

    def versions(self) -> RunbookVersions:
        return RunbookVersions(
            uow=SqlUnitOfWork(self.db), catalog=CATALOG, compile_check=_compile,
            clock=self.clock, ids=self.ids, tenant_id=TENANT,
        )  # fmt: skip

    def report(self, days: int | None = 90, tenant: str = TENANT) -> ToilReport:
        service = ToilService(
            uow=SqlUnitOfWork(self.db), clock=self.clock, tenant_id=tenant, runbooks=self.versions
        )
        return service.report(window=None if days is None else timedelta(days=days))

    def incident(  # noqa: PLR0913 — an incident and its outcome
        self,
        steps: Steps | None = RESTART,
        *,
        days_ago: float = 1,
        open_s: int = 600,
        cause: str | None = "right",
        ran: Steps = (),
        ran_status: str = "verified",
        **outcome: Any,
    ) -> str:
        """A resolved incident; ``steps=None``: no outcome recorded."""
        self.n += 1
        case, resolved = f"case_{self.n:02d}", self.now - int(days_ago * 86_400)
        given = {"id": case, "t": TENANT, "x": f"x_{self.n}", "o": resolved - open_s, "r": resolved}
        with self.db.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO cases (id, tenant_id, fingerprint, origin, status, opened_ts, "
                    "last_alert_ts, trace_id, service, resolved_ts) VALUES (:id, :t, :x, 'alert', "
                    "'resolved', :o, :o, :x, 'feed', :r)"
                ),
                given,
            )
            conn.execute(
                sa.text(
                    "INSERT INTO rca_artifacts (id, tenant_id, case_id, outcome, artifact_json, "
                    "created_ts) VALUES (:x, :t, :id, 'SUPPORTED', :a, 0)"
                ),
                given | {"a": json.dumps(_RCA)},
            )
            for i, (kind, target) in enumerate(ran):
                step = given | {"p": f"{case}_p{i}", "k": kind, "i": i, "s": ran_status}
                step["pay"] = json.dumps({"target_service": target})
                conn.execute(
                    sa.text(
                        "INSERT INTO proposals (id, tenant_id, case_id, action_kind, scope, "
                        "payload_json, payload_hash, trace_id, created_by, created_at_ts) VALUES "
                        "(:p, :t, :id, :k, 's', :pay, 'h', :x, 'agent', :i)"
                    ),
                    step,
                )
                conn.execute(
                    sa.text(
                        "INSERT INTO runbook_steps (id, tenant_id, case_id, proposal_id, sop_doc, "
                        "sop_hash, step_id, status, created_ts) VALUES "
                        "(:p, :t, :id, :p, 'd', 'h', 'step', :s, :i)"
                    ),
                    step,
                )
        if steps is not None:
            self.outcome(case, steps, cause=cause, **outcome)
        return case

    def outcome(self, case: str, steps: Steps, *, cause: str | None = "right", **more: Any) -> None:
        self.n += 1
        recovery = {
            "steps": [{"kind": k, "target": t, "observed": False} for k, t in steps],
            "confirmed_by": "alert_resolved" if steps else None,
            "check": None,
        }
        payload = {"source": "case", "cause": cause, "recovery": recovery, **more}
        with self.db.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO feedback (id, tenant_id, case_id, kind, payload, ts) "
                    "VALUES (:id, :t, :c, 'outcome', :p, :n)"
                ),
                {"id": f"fb_{self.n:03d}", "t": TENANT, "c": case, "p": json.dumps(payload),
                 "n": self.n},
            )  # fmt: skip


@pytest.fixture
def world(db: Any, clock: Any, ids: Any) -> World:
    clock.advance(400 * 86_400)
    return World(db, clock, ids)


def test_repeated_fix_is_same_steps_any_cause(world: World) -> None:
    world.incident(open_s=600, days_ago=3)
    world.incident(open_s=60, days_ago=2, cause="wrong")
    newest = world.incident(open_s=6_000, days_ago=1, cause=None)
    world.incident(STEPS)  # once isn't repeated
    world.incident((("service_restart", "consumer"),), days_ago=100)
    world.incident((("service_restart", "consumer"),), days_ago=1)
    found = world.report()
    (fix,) = found.fixes
    assert (fix.what, fix.by_hand, fix.by_runbook) == ("restarted feed", 3, 0)
    assert (fix.open_total_s, fix.open_typical_s) == (6_660, 600)
    assert fix.cases[0] == newest and fix.last_ts == world.now - 86_400
    assert (found.incidents, found.by_hand) == (5, 5), "the one 100 days ago is outside"
    assert [f.what for f in world.report(days=None).fixes] == [
        "restarted feed",
        "restarted consumer",
    ]


def test_repeated_fix_ignores_drills_and_false_alarms(world: World) -> None:
    world.incident()
    world.incident(drill=True)
    world.incident((), false_alarm=True)
    world.incident(())
    world.incident(None)
    found = world.report()
    assert found.fixes == ()
    assert (found.incidents, found.by_hand, found.not_recorded) == (3, 1, 2)
    assert (found.drills, found.false_alarms) == (1, 1)


def test_the_last_outcome_recorded_counts(world: World) -> None:
    world.incident()
    corrected = world.incident(STEPS)
    world.outcome(corrected, RESTART)
    assert [f.by_hand for f in world.report().fixes] == [2]


def test_repeated_fix_done_by_runbook_is_not_manual(world: World) -> None:
    world.incident(STEPS)
    world.incident(STEPS, ran=STEPS[:1])  # a person did the rest
    world.incident(STEPS, ran=STEPS)
    world.incident(None, ran=STEPS)
    world.incident(STEPS, ran=STEPS, ran_status="failed")
    found = world.report()
    (fix,) = found.fixes
    assert (fix.by_hand, fix.by_runbook) == (3, 2)
    assert (found.by_hand, found.by_runbook, found.not_recorded) == (3, 2, 0)


def test_repeated_fix_says_what_a_runbook_needs(world: World) -> None:
    def state() -> tuple[str, str]:
        (fix,) = world.report().fixes
        return fix.next, fix.why

    for days in (9, 8):
        world.incident(STEPS, days_ago=days, cause=None)
    assert state()[0] == "no_cause"
    for days in (7, 6):
        world.incident(STEPS, days_ago=days)
    assert state() == (
        "counting",
        "2 of the 3 incidents a runbook needs have the same confirmed cause",
    )
    world.incident(STEPS, days_ago=5)
    world.versions().mine()
    assert state()[0] == "checking" and "no holdout case yet" in state()[1]
    world.incident(STEPS, days_ago=4)
    world.clock.advance(3600)
    world.versions().mine()
    assert state()[0] == "ready"
    (draft,) = world.versions().versions()
    with world.db.begin() as conn:
        conn.execute(
            sa.text(
                "INSERT INTO users (id, tenant_id, email, name, created_ts) "
                "VALUES ('user_ada', :t, 'ada@acme.test', 'Ada', 1)"
            ),
            {"t": TENANT},
        )
    world.versions().deploy(draft.id, "user_ada")
    assert state()[0] == "live"


def test_repeated_fix_tenant_scoped(world: World) -> None:
    world.incident(ran=RESTART)
    world.incident()
    assert world.report(tenant="t_other").incidents == 0


def test_the_page_the_api_and_the_command(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    from typer.testing import CliRunner  # noqa: PLC0415

    from sentinelwarden.entrypoints.cli import toil as cli  # noqa: PLC0415
    from sentinelwarden.entrypoints.cli.main import app  # noqa: PLC0415

    oidc = FakeOIDC()
    versions: Callable[[], RunbookVersions] = world.versions
    http = make_client(
        world.db, world.clock, world.ids, b"test" * 8, oidc, runbook_versions=versions
    )
    assert http.get("/api/v1/stats/repeated-fixes").status_code == 401
    login(http, oidc, ADA)
    world.incident(None)
    assert "only known when it is recorded" in http.get("/ui/repeated-fixes").text
    for _ in range(5):
        world.incident(open_s=5_400)
    page = http.get("/ui/repeated-fixes?window=all").text
    assert "restarted feed" in page and "7 h 30 min" in page and "and 2 more" in page
    assert "; a draft is due" in page
    assert http.get("/ui/repeated-fixes?window=soon").status_code == 422
    (fix,) = http.get("/api/v1/stats/repeated-fixes").json()["fixes"]
    assert (fix["by_hand"], fix["what"]) == (5, "restarted feed")

    service = ToilService(uow=SqlUnitOfWork(world.db), clock=world.clock, tenant_id=TENANT)
    monkeypatch.setattr(cli, "load_config_default", lambda path: "cfg")
    monkeypatch.setattr(cli, "build_toil", lambda cfg: service)
    done = CliRunner().invoke(app, ["repeated-fixes"])
    assert done.exit_code == 0 and "5x  restarted feed" in done.output
    done = CliRunner().invoke(app, ["repeated-fixes", "--json"])
    assert json.loads(done.output)["not_recorded"] == 1
    assert CliRunner().invoke(app, ["repeated-fixes", "--window", "x"]).exit_code == 2
