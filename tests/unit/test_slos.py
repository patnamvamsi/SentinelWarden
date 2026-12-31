"""WP-411 (ADR-0037): reliability targets, measured from Prometheus, and their budgets.

``Prom`` stands in for Prometheus at the HTTP level: it answers the queries
the product really sends, forgets what is older than its retention, and
refuses a range query of too many points.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from hypothesis import given
from hypothesis import strategies as st

from sentinelwarden.adapters.db.uow import SqlUnitOfWork
from sentinelwarden.adapters.fakes.oidc import FakeOIDC
from sentinelwarden.adapters.system.ids import UlidIdGenerator
from sentinelwarden.adapters.tools.signal_history import HttpSignalHistory
from sentinelwarden.app.slos import Slo, SloService
from sentinelwarden.bootstrap import _event_sink, _slos
from sentinelwarden.domain.errors import DomainValidationError, ExternalServiceError, NotFound
from sentinelwarden.domain.slo import (
    LADDER_BP,
    MIN_HISTORY_MIN,
    Hour,
    bad_periods,
    budget,
    hours,
    parse_target,
    percent,
    propose,
)
from tests.unit.api_support import ADA, BOB, TENANT, login, make_client, seed_users

pytestmark = pytest.mark.unit

KEY = b"test" * 8
DAY = 86_400
Span = tuple[int, int]


@dataclass
class Prom:
    clock: Any
    retention_s: int = 7 * DAY
    #: Per service: when it was not running, or failed its probe.
    containers: dict[str, list[Span]] = field(default_factory=dict)
    probes: dict[str, list[Span]] = field(default_factory=dict)
    #: When a service first existed.
    born: dict[str, int] = field(default_factory=dict)
    #: When cAdvisor and the prober reported nothing.
    exporters_down: list[Span] = field(default_factory=list)
    unreachable: bool = False
    ranges: int = 0

    def _value(self, query: str, at: int) -> float | None:
        now = int(self.clock.now().timestamp())
        if at < now - self.retention_s or at > now or _in(self.exporters_down, at):
            return None
        if query == "count(container_last_seen)":
            up = [s for s, d in self.containers.items() if not _in(d, at)]
            return float(len(up) + 1)  # the collector's own container
        found = re.search(r'service="([^"]+)"', query)
        assert found, query
        name = found.group(1)
        if at < self.born.get(name, 0):
            return None
        if query == f'min(probe_success{{service="{name}"}})':
            return None if name not in self.probes else float(not _in(self.probes[name], at))
        assert query == f'time() - max(container_last_seen{{service="{name}"}})', query
        # A stopped container leaves no series at all, as cAdvisor has it.
        return None if _in(self.containers[name], at) else 7.0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.unreachable:
            return httpx.Response(503, text="starting")
        query = request.url.params["query"]
        if request.url.path == "/api/v1/query":
            if "probe_success" not in query and "container_last_seen" not in query:
                return _ok("vector", [])
            names = self.probes if "probe_success" in query else self.containers
            result = [{"metric": {"service": n}, "value": [0, "1"]} for n in names]
            return _ok("vector", result)
        assert request.url.path == "/api/v1/query_range"
        self.ranges += 1
        start, end, step = (int(request.url.params[k]) for k in ("start", "end", "step"))
        if (end - start) // step > 11_000:
            return httpx.Response(400, json={"status": "error", "error": "exceeded 11,000 points"})
        points = [(at, self._value(query, at)) for at in range(start, end + 1, step)]
        values = [[at, str(v)] for at, v in points if v is not None]
        return _ok("matrix", [{"metric": {}, "values": values}] if values else [])


def _in(spans: list[Span], at: int) -> bool:
    return any(start < at <= end for start, end in spans)


def _ok(kind: str, result: list[Any]) -> httpx.Response:
    return httpx.Response(
        200, json={"status": "success", "data": {"resultType": kind, "result": result}}
    )


@dataclass
class World:
    db: Any
    clock: Any
    prom: Prom

    def service(self, tenant: str = TENANT, components: tuple[str, ...] = ()) -> SloService:
        reader = HttpSignalHistory(
            prometheus=httpx.Client(
                base_url="http://prom", transport=httpx.MockTransport(self.prom)
            ),
            loki=None,
        )
        return _slos(
            self.db, KEY, tenant, self.clock, UlidIdGenerator(),
            reader=lambda: reader, components=lambda: components,
        )  # fmt: skip

    @property
    def now(self) -> int:
        return int(self.clock.now().timestamp())

    def enabled(self, target: str = "99.5", service: str = "api") -> Slo:
        slos = self.service()
        slos.measure()
        slos.enable(slos.find(service).id, target, actor="user_ada")
        slos.collect()
        return slos.find(service)

    def pass_time(self, **delta: float) -> None:
        self.clock.advance(timedelta(**delta).total_seconds())


@pytest.fixture
def world(db: Any, clock: Any) -> Iterator[World]:
    now = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
    clock.advance((now - clock.now()).total_seconds())
    yield World(db, clock, Prom(clock, containers={"api": []}))


def _budget(world: World, slo: Slo) -> Any:
    view, _, _ = world.service().view(slo.id)
    assert view.budget is not None
    return view.budget


def test_an_outage_reduces_the_budget_by_its_length(world: World) -> None:
    slo = world.enabled("99.5")
    before = _budget(world, slo)
    assert before.bad == 0 and round(before.allowed) == 202, "3 h 22 min in 28 days"
    down = world.now + 600
    world.prom.containers["api"].append((down, down + 37 * 60))
    world.pass_time(hours=2)
    world.service().collect()
    after = _budget(world, slo)
    assert after.bad == 37 and before.left - after.left == 37
    assert after.unknown == 0
    _, (period,), unmatched = world.service().view(slo.id)
    assert (period.start, period.minutes) == (down, 37) and unmatched == 37


def test_slo_nothing_counts_until_enabled(world: World) -> None:
    slos = world.service()
    assert slos.run_once() == 1
    (view,) = slos.views()
    assert view.slo.state == "proposed" and view.slo.proposed == "99.9%" and view.budget is None
    world.pass_time(hours=3)
    assert slos.collect() == 0
    with world.db.connect() as conn:
        assert conn.execute(sa.text("SELECT COUNT(*) FROM slo_hours")).scalar() == 0
    slos.enable(view.slo.id, "99", actor="user_ada")
    assert slos.collect() > 0
    slos.turn_off(view.slo.id, actor="user_ada")
    world.pass_time(hours=3)
    assert slos.collect() == 0, "off stops counting"


@pytest.mark.property
@given(bad=st.integers(0, 2_000), unknown=st.integers(0, 3_000))
def test_slo_target_never_above_measured(bad: int, unknown: int) -> None:
    good = 10_000
    found = propose([True] * good + [False] * bad + [None] * unknown)
    if found.target_bp is None:
        assert good / (good + bad) < LADDER_BP[-1] / 10_000 and "under the lowest" in found.reason
    else:
        assert found.target_bp <= 10_000 * good / (good + bad)
        higher = [bp for bp in LADDER_BP if bp > found.target_bp]
        assert all(bp > 10_000 * good / (good + bad) for bp in higher), "the highest one it met"


def test_slo_short_history_proposes_none(world: World) -> None:
    world.prom.retention_s = 2 * DAY
    world.service().measure()
    slo = world.service().find("api")
    assert slo.proposed_bp is None and slo.reason == "only 2.0 days measured; a proposal needs 5"
    assert propose([True] * MIN_HISTORY_MIN).target_bp == LADDER_BP[0]


def test_the_time_before_a_service_existed_is_not_an_outage(world: World) -> None:
    world.prom.born["api"] = world.now - 6 * DAY
    slo = world.enabled()
    assert slo.proposed == "99.9%" and slo.bad == 0
    assert _budget(world, slo).bad == 0


def test_slo_unknown_time_is_not_good(world: World) -> None:
    slo = world.enabled("99.5")
    before = _budget(world, slo)
    world.prom.exporters_down.append((world.now, world.now + 3 * 3600))
    world.pass_time(hours=6)
    world.service().collect()
    after = _budget(world, slo)
    assert after.unknown == 180 and after.good == before.good + 180
    assert after.left == before.left and after.left_if_unknown_was_bad == after.left - 180
    assert after.days == pytest.approx(before.days + 3 / 24)


def test_slo_source_down_is_unknown(world: World) -> None:
    world.prom.probes["web"] = []
    slo = world.enabled(service="web")
    assert slo.measure == "availability"
    at = world.now
    world.prom.exporters_down.append((at, at + 600))
    world.prom.probes["web"].append((at + 1200, at + 1500))
    world.pass_time(hours=2)
    world.service().collect()
    found = _budget(world, slo)
    assert (found.unknown, found.bad) == (10, 5)


def test_slo_missing_component_is_bad(world: World) -> None:
    slo = world.enabled()
    world.prom.containers["api"].append((world.now, world.now + 30 * DAY))
    world.pass_time(days=2)  # long after Prometheus last saw it
    world.service().collect()
    found = _budget(world, slo)
    assert found.bad == 2 * 1440 - 60, "the current hour isn't over"
    assert found.left < 0 and not found.met and found.burn == pytest.approx(200)


def test_slo_budget_outlives_prometheus(world: World) -> None:
    down = world.now + 3600
    slo = world.enabled()
    world.prom.containers["api"].append((down, down + 1200))
    for _ in range(20):
        world.pass_time(days=1)
        world.service().collect()
    found = _budget(world, slo)
    assert found.bad == 20 and found.days > 26, "13 days after Prometheus forgot it"
    for _ in range(9):
        world.pass_time(days=1)
        world.service().collect()
    assert _budget(world, slo).bad == 0, "28 days later it no longer counts"


def test_slo_collect_catches_up_once(world: World) -> None:
    slo = world.enabled()
    world.prom.unreachable = True
    world.pass_time(hours=5)
    with pytest.raises(ExternalServiceError):
        world.service().collect()
    world.prom.unreachable = False
    assert world.service().collect() == 5, "what couldn't be read wasn't stored as unknown"
    assert _budget(world, slo).unknown == 0
    asked = world.prom.ranges
    assert world.service().collect() == 0 and world.prom.ranges == asked
    world.pass_time(days=9)  # two days more than Prometheus keeps
    assert world.service().collect() == 9 * 24
    assert _budget(world, slo).unknown == pytest.approx(2 * 1440, abs=61)


def test_an_unreadable_service_does_not_hold_up_the_others(world: World, monkeypatch: Any) -> None:
    world.prom.containers["db"] = []
    world.enabled(service="api")
    slo = world.enabled(service="db")
    world.pass_time(hours=2)
    real = HttpSignalHistory.values

    def flaky(self: Any, engine: Any, expr: str, **kw: Any) -> Any:
        if '"api"' in expr:
            raise ExternalServiceError("timed out")  # noqa: TRY003
        return real(self, engine, expr, **kw)

    monkeypatch.setattr(HttpSignalHistory, "values", flaky)
    assert world.service().collect() == 2 and _budget(world, slo).unknown == 0


def test_slo_target_change_keeps_history(world: World) -> None:
    down = world.now - 2 * DAY
    world.prom.containers["api"].append((down, down + 3600))
    slo = world.enabled("99.5")
    assert _budget(world, slo).left == pytest.approx(201.6 - 60)
    world.service().enable(slo.id, "99.9", actor="user_ada")
    tight = _budget(world, slo)
    assert tight.bad == 60 and tight.left == pytest.approx(40.32 - 60)
    uow = SqlUnitOfWork(world.db)
    with uow:
        events = _event_sink(uow, KEY, world.clock).trace_events("onboarding", TENANT)
    decided = [e.payload for e in events if e.payload["action"] == "slo_decided"]
    assert [(d["before_bp"], d["target_bp"]) for d in decided] == [(None, 9950), (9950, 9990)]


def test_slo_tenant_scoped(world: World) -> None:
    slo = world.enabled()
    other = world.service("t_other")
    assert other.views() == []
    with pytest.raises(NotFound):
        other.view(slo.id)
    with pytest.raises(NotFound):
        other.turn_off(slo.id, actor="user_eve")
    assert other.collect() == 0


def test_a_probe_replaces_the_container_measure(world: World) -> None:
    world.service().measure()
    assert world.service().find("api").measure == "running"
    world.prom.probes["api"] = []
    world.service().measure()
    assert [v.slo.measure for v in world.service().views()] == ["availability"]


def test_only_known_components_and_probed_services_are_measured(world: World) -> None:
    world.prom.containers |= {"db": [], "someone-elses": []}
    world.prom.probes["web"] = []
    world.service(components=("api", "db")).measure()
    assert [v.slo.service for v in world.service().views()] == ["api", "db", "web"]


def test_it_measures_once_a_day(world: World) -> None:
    slos = world.service()
    slos.run_once()
    first = slos.find("api").measured_ts
    world.pass_time(hours=23)
    slos.run_once()
    assert slos.find("api").measured_ts == first
    world.pass_time(hours=2)
    slos.run_once()
    assert slos.find("api").measured_ts > first


def test_bad_time_is_matched_to_the_cases_open_then(world: World) -> None:
    slo = world.enabled()
    at = world.now
    world.prom.containers["api"] += [(at, at + 600), (at + 7200, at + 7500)]
    with world.db.begin() as conn:
        for case_id, service, opened, resolved in (
            ("case_it", "api", at + 180, at + 1800),
            ("case_other", "billing", at, None),
            ("case_later", "api", at + 7500 + 1800, None),
        ):
            conn.execute(
                sa.text(
                    "INSERT INTO cases (id, tenant_id, fingerprint, origin, status, severity, "
                    "service, opened_ts, last_alert_ts, resolved_ts, trace_id) VALUES "
                    "(:id, :t, :id, 'alert', :s, 'P2', :svc, :o, :o, :r, :id)"
                ),
                {"id": case_id, "t": TENANT, "s": "resolved" if resolved else "triaged",
                 "svc": service, "o": opened, "r": resolved},
            )  # fmt: skip
    world.pass_time(hours=4)
    world.service().collect()
    _, periods, unmatched = world.service().view(slo.id)
    assert [[c.id for c in p.cases] for p in periods] == [[], ["case_it"]], "newest first"
    assert unmatched == 5


@pytest.mark.parametrize(("text", "bp"), [("99.5", 9950), (" 99.95% ", 9995), ("50", 5000)])
def test_a_target_is_a_percentage(text: str, bp: int) -> None:
    assert parse_target(text) == bp
    assert parse_target(percent(bp)) == bp


@pytest.mark.parametrize("text", ["", "ninety", "100", "99.99", "49", "99.555", "nan", "1e9", "-1"])
def test_a_target_that_cannot_be_measured_is_refused(text: str) -> None:
    with pytest.raises(DomainValidationError):
        parse_target(text)


def test_hours_and_periods() -> None:
    minutes = [True] * 58 + [False] * 4 + [None] * 3 + [True] * 55
    found = hours(7200, minutes)
    assert [(h.start, h.good, h.bad, h.unknown) for h in found] == [
        (7200, 58, 2, 0), (10_800, 55, 2, 3),
    ]  # fmt: skip
    assert bad_periods(reversed(found)) == [(7200 + 58 * 60, 7200 + 62 * 60)], "across the hour"
    nearly = budget(
        9900, [Hour(0, 59, 0, (3,))] + [Hour(3600 * i, 60, 0, ()) for i in range(1, 600)]
    )
    assert nearly.achieved == "99.99%", "rounded down: never 100% with a bad minute"


def test_an_administrator_sets_a_target_on_the_page(world: World) -> None:
    seed_users(world.db, (BOB.sub, "analyst"))
    down = world.now - DAY
    world.prom.containers["api"].append((down, down + 1800))
    world.service().measure()
    slo = world.service().find("api")
    oidc = FakeOIDC()
    http = make_client(world.db, world.clock, UlidIdGenerator(), KEY, oidc)
    login(http, oidc, ADA)
    page = http.get("/ui/slos").text
    assert "No target is set yet" in page and "99.5%" in page
    form = {"csrf_token": http.cookies["sa_csrf"]}

    def post(**data: str) -> Any:
        url = f"/ui/slos/{slo.id}"
        return http.post(url, data=form | data, follow_redirects=False)

    refused = post(target="99.99")
    assert refused.status_code == 422 and "minute by minute" in refused.text
    assert 'value="99.99"' in refused.text, "what was typed is kept"
    assert post(target="99.9").status_code == 303
    world.service().collect()
    page = http.get(f"/ui/slos/{slo.id}").text
    assert "30 min" in page and "matches no case" in page and "10 min" in page
    assert "says nothing about whether it worked" in page
    listed = http.get("/ui/slos").text
    assert "of 28 days" in listed and "Every measured service has one" in listed
    assert post(action="off").status_code == 303
    assert "turned off" in http.get("/ui/slos").text
    assert post(action="off").status_code == 422

    login(http, oidc, BOB)  # an analyst reads, and can't decide
    form["csrf_token"] = http.cookies["sa_csrf"]
    assert post(target="99").status_code == 403
    assert "Only an administrator" in http.get(f"/ui/slos/{slo.id}").text


def test_old_hours_are_swept(world: World) -> None:
    from sentinelwarden.adapters.db.repos.retention import SqlRetention  # noqa: PLC0415

    world.enabled()
    uow = SqlUnitOfWork(world.db)
    with uow:
        swept = SqlRetention(uow).purge(
            TENANT, events_before_ms=0, alerts_before_ts=0, comms_before_ts=0,
            slo_hours_before_ts=world.now - 3 * DAY,
        )  # fmt: skip
        left = uow.connection.execute(sa.text("SELECT MIN(hour_ts) FROM slo_hours")).scalar()
        uow.commit()
    assert swept["slo_hours"] > 0 and left == world.now - 3 * DAY


def test_stored_minutes_are_json(world: World) -> None:
    world.prom.containers["api"].append((world.now - 7200, world.now - 7200 + 120))
    world.enabled()
    with world.db.connect() as conn:
        raw = conn.execute(
            sa.text("SELECT bad_minutes FROM slo_hours ORDER BY hour_ts DESC LIMIT 1")
        ).scalar()
    assert isinstance(raw, str) and json.loads(raw) == [0, 1]


def test_the_command_line_sets_and_lists_targets(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner  # noqa: PLC0415

    from sentinelwarden.entrypoints.cli import slo as slo_cli  # noqa: PLC0415
    from sentinelwarden.entrypoints.cli.main import app  # noqa: PLC0415

    monkeypatch.setattr(slo_cli, "load_config_default", lambda path: "cfg")
    monkeypatch.setattr(slo_cli, "resolve_master_key", lambda: KEY)
    monkeypatch.setattr(slo_cli, "slo_command", lambda cfg, key, use: use(world.service()))

    def run(*args: str) -> tuple[int, str]:
        done = CliRunner().invoke(app, ["slo", *args])
        return done.exit_code, done.output

    assert run("list") == (0, "nothing measured yet\n")
    assert run("measure") == (0, "measured 1 without a target\n")
    assert "proposed 99.9%" in run("list")[1]
    assert run("set", "api", "99.5", "--by", "ada")[0] == 0
    assert "nothing measured yet" in run("list")[1]
    world.service().collect()
    assert "202 of 202 min left" in run("list")[1]
    assert world.service().find("api").decided_by == "ada"
    assert run("set", "api", "100", "--by", "ada")[0] == 5
    assert run("set", "nope", "99", "--by", "ada")[0] == 4
    world.prom.unreachable = True
    assert run("measure")[0] == 1
    assert run("off", "api", "--by", "ada") == (0, "api: off\n")
