"""WP-421 and WP-422 (ADR-0038): when a resource runs out, and the warning before it.

``Metrics`` stands in for Prometheus at the HTTP level: it answers the queries
the product sends from a function of time per resource, and forgets what is
older than its retention. The real queries were checked with ``promtool``.
"""

from __future__ import annotations

import json
import math
import random
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from hypothesis import given
from hypothesis import strategies as st

from sentinelwarden.adapters.crypto.aead import Aead
from sentinelwarden.adapters.db.repos.blobs import SqlKeyStore
from sentinelwarden.adapters.db.repos.webhooks import WebhookInbox
from sentinelwarden.adapters.db.uow import SqlUnitOfWork
from sentinelwarden.adapters.fakes.oidc import FakeOIDC
from sentinelwarden.adapters.system.ids import UlidIdGenerator
from sentinelwarden.adapters.tools.signal_history import HttpSignalHistory
from sentinelwarden.app.capacity import CapacityService, Resource
from sentinelwarden.bootstrap import _capacity, _event_sink
from sentinelwarden.domain.capacity import (
    KINDS,
    NO_LIMIT_QUERY,
    SHARE_QUERY,
    Forecast,
    Kind,
    case_service,
    daily_query,
    filling,
    forecast,
    runs_out,
    title,
)
from sentinelwarden.domain.errors import DomainValidationError, ExternalServiceError, NotFound
from tests.unit.api_support import ADA, BOB, TENANT, login, make_client, seed_users

pytestmark = pytest.mark.unit

KEY = b"test" * 8
DAY = 86_400
Use = Callable[[int], float | None]


@dataclass
class Metrics:
    clock: Any
    retention_s: int = 30 * DAY
    #: Per kind: labels, and the share used at a time.
    uses: dict[Kind, list[tuple[dict[str, str], Use]]] = field(default_factory=dict)
    unlimited: dict[Kind, list[dict[str, str]]] = field(default_factory=dict)
    unreachable: bool = False
    broken: set[Kind] = field(default_factory=set)
    daily_reads: int = 0

    def _at(self, use: Use, at: int) -> float | None:
        now = int(self.clock.now().timestamp())
        return use(at) if now - self.retention_s <= at <= now else None

    def _peak(self, use: Use, at: int) -> float | None:
        found = [self._at(use, t) for t in range(at - DAY + 1800, at + 1, 1800)]
        known = [v for v in found if v is not None]
        return max(known) if len(known) >= 24 else None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        query = request.url.params["query"]
        assert request.url.path == "/api/v1/query_range"
        start, end, step = (int(request.url.params[k]) for k in ("start", "end", "step"))
        kind, read = self._which(query)
        if self.unreachable or kind in self.broken:
            return httpx.Response(503, text="starting")
        result = []
        for labels, use in read:
            points = [(at, use(at)) for at in range(start, end + 1, step)]
            values = [[at, str(v)] for at, v in points if v is not None]
            if values:
                result.append({"metric": labels, "values": values})
        data = {"resultType": "matrix", "result": result}
        return httpx.Response(200, json={"status": "success", "data": data})

    def _which(self, query: str) -> tuple[Kind, list[tuple[dict[str, str], Use]]]:
        for kind in KINDS:
            uses = self.uses.get(kind, [])
            if query == SHARE_QUERY[kind]:
                return kind, [(labels, partial(self._at, u)) for labels, u in uses]
            if query == daily_query(kind):
                self.daily_reads += 1
                return kind, [(labels, partial(self._peak, u)) for labels, u in uses]
            if query == NO_LIMIT_QUERY.get(kind):
                return kind, [(labels, lambda at: 1.0) for labels in self.unlimited.get(kind, [])]
        raise AssertionError(query)


@dataclass
class World:
    db: Any
    clock: Any
    metrics: Metrics

    def service(self, tenant: str = TENANT, components: tuple[str, ...] = ()) -> CapacityService:
        client = httpx.Client(base_url="http://prom", transport=httpx.MockTransport(self.metrics))
        reader = HttpSignalHistory(prometheus=client, loki=None)
        return _capacity(
            self.db, KEY, tenant, self.clock, UlidIdGenerator(),
            reader=lambda: reader, components=lambda: components,
        )  # fmt: skip

    @property
    def now(self) -> int:
        return int(self.clock.now().timestamp())

    def disk(self, use: Use, mount: str = "/data", **labels: str) -> None:
        given = {"instance": "10.0.0.4:9100", "device": f"/dev{mount}", "mountpoint": mount}
        self.metrics.uses.setdefault("disk", []).append((given | labels, use))

    def on(self, kind: str = "disk") -> Resource:
        service = self.service()
        service.run_once()
        service.turn_on(service.find(kind).id, actor="user_ada")
        return service.find(kind)

    def run(self, hours: int) -> list[dict[str, Any]]:
        """Measure once an hour; the alerts sent meanwhile."""
        before = len(self.alerts())
        for _ in range(hours):
            self.clock.advance(3600)
            self.service().run_once()
        return self.alerts()[before:]

    def alerts(self) -> list[dict[str, Any]]:
        uow = SqlUnitOfWork(self.db)
        inbox = WebhookInbox(uow, Aead(master_key=KEY, keys=SqlKeyStore(uow), clock=self.clock))
        with uow:
            found = inbox.pending(TENANT, limit=500)
        return [json.loads(event) for _, event in found]


@pytest.fixture
def world(db: Any, clock: Any) -> Iterator[World]:
    now = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
    clock.advance((now - clock.now()).total_seconds())
    yield World(db, clock, Metrics(clock))


def _grows(world: World, *, full_in: float, over: float = 30, start: float = 0.4) -> Use:
    """Grows from ``start`` to full over ``over`` days, and is full ``full_in`` days from now."""
    full = world.now + full_in * DAY
    return lambda at: min(1.0, max(start, 1 - (full - at) / (over * DAY) * (1 - start)))


def _state(alerts: list[dict[str, Any]]) -> list[tuple[str, str, str]]:
    return [(a["alert_type"], a["alert_status"], a["severity_hint"]) for a in alerts]


# -- measuring and forecasting ---------------------------------------------------------------


def test_the_date_range_holds_the_real_date(world: World) -> None:
    world.disk(_grows(world, full_in=10))
    world.service().run_once()
    disk = world.service().find("disk")
    assert disk.title == "Disk /data" and disk.reason == ""
    assert disk.early_ts is not None and disk.late_ts is not None
    assert disk.early_ts - DAY <= world.now + 10 * DAY <= disk.late_ts + DAY
    assert disk.growth == pytest.approx(0.02, rel=0.01) and disk.state == "proposed"


@pytest.mark.property
@given(seed=st.integers(0, 10_000), over=st.integers(10, 40))
def test_capacity_range_holds_real_date(seed: int, over: int) -> None:
    rnd = random.Random(seed)  # noqa: S311 — a simulation
    growth = 0.6 / over
    days = {d: 0.4 + growth * d + rnd.uniform(-0.05, 0.05) * growth for d in range(over - 3)}
    last = over - 4
    found = forecast(days, last)
    assert isinstance(found, Forecast)
    assert found.early <= found.mid <= found.late
    assert found.early - 0.5 <= (1 - 0.4) / growth - last <= found.late + 0.5


def test_capacity_no_limit_no_forecast(world: World) -> None:
    world.metrics.unlimited = {
        "memory": [{"service": "api"}],
        "redis": [{"instance": "redis:9121"}],
    }
    service = world.service()
    service.run_once()
    found = {r.title: (r.share, r.reason) for r in service.resources()}
    assert found == {
        "Memory of api": (None, "the container has no memory limit"),
        "Redis memory": (None, "maxmemory isn't set"),
    }
    with pytest.raises(DomainValidationError, match="no memory limit"):
        service.turn_on(service.find("memory").id, actor="user_ada")


def test_a_limit_taken_away_takes_the_date_with_it(world: World) -> None:
    world.metrics.uses["memory"] = [({"service": "api"}, _grows(world, full_in=10))]
    world.service().run_once()
    assert world.service().find("memory").mid_ts is not None
    world.metrics.uses["memory"], world.metrics.unlimited = [], {"memory": [{"service": "api"}]}
    world.run(1)
    memory = world.service().find("memory")
    assert memory.share is None and memory.mid_ts is None and "no memory limit" in memory.reason


def test_capacity_cycle_is_not_growth(world: World) -> None:
    def emptied_every(days: int) -> Use:
        return lambda at: 0.4 + 0.4 * (at % (days * DAY)) / (days * DAY)

    world.disk(emptied_every(9), "/logs")
    world.disk(lambda at: 0.6 + 0.2 * math.sin(2 * math.pi * at / DAY), "/daily")
    service = world.service()
    service.run_once()
    for mount in ("/logs", "/daily"):
        service.turn_on(service.find("disk", mount).id, actor="user_ada")
    assert world.run(24 * 20) == []
    assert service.find("disk", "/daily").reason == "it isn't growing steadily"


@pytest.mark.parametrize(
    ("days", "reason"),
    [
        ({9: 0.5, 8: 0.4}, "only 2 of the last 7 days"),
        ({d: 0.1 * d for d in range(1, 9)}, "the last day wasn't measured"),
        (dict.fromkeys(range(10), 0.5), "isn't growing steadily"),
        ({d: 0.3 + 0.02 * d for d in range(10)} | {1: 0.9}, "came down again"),
        ({0: 0.9} | {d: 0.3 + 0.02 * d for d in range(1, 10)}, "came down again"),
        ({3: 0.3, 4: 0.4, 5: 0.5, 6: 0.6, 7: 0.601, 8: 0.602, 9: 0.603}, "slowed down"),
    ],
)
def test_capacity_short_history_gives_reason(days: dict[int, float], reason: str) -> None:
    found = forecast(days, 9)
    assert isinstance(found, str) and reason in found


def test_capacity_outlives_prometheus(world: World) -> None:
    world.metrics.retention_s = 7 * DAY
    emptied = world.now + 2 * DAY
    world.disk(lambda at: 0.8 if at < emptied else 0.3 + (at - emptied) / DAY * 0.02)
    world.service().run_once()
    for _ in range(16):
        world.clock.advance(DAY)
        world.service().run_once()
    disk = world.service().find("disk")
    assert "it was higher" in disk.reason, "9 days after Prometheus forgot that level"


def test_a_day_is_stored_once_it_is_over(world: World) -> None:
    world.disk(_grows(world, full_in=10))
    world.service().run_once()
    reads = world.metrics.daily_reads
    world.run(3)
    assert world.metrics.daily_reads == reads, "nothing new to read today"
    world.run(24)
    assert world.metrics.daily_reads == reads + 1
    with world.db.connect() as conn:
        last = conn.execute(sa.text("SELECT MAX(day) FROM capacity_days")).scalar()
    assert last == world.now // DAY - 1


def test_one_disk_whatever_its_address_and_mounts(world: World) -> None:
    grow = _grows(world, full_in=20)
    moved = world.now - 3 * DAY  # the exporter's container was made again
    world.disk(lambda at: grow(at) if at < moved else None, instance="10.0.0.9:9100")
    world.disk(lambda at: grow(at) if at >= moved else None)
    world.disk(lambda at: grow(at) if at >= moved else None, "/data/copy", device="/dev/data")
    world.service().run_once()
    (disk,) = world.service().resources()
    assert (disk.host, disk.name, disk.reason) == ("", "/data", "")
    world.disk(grow, instance="10.0.0.5:9100")
    world.run(1)
    hosts = {r.host for r in world.service().resources() if r.seen_ts == world.now}
    assert hosts == {"10.0.0.4:9100", "10.0.0.5:9100"}, "two hosts are told apart"


def test_two_hosts_never_share_a_case() -> None:
    from sentinelwarden.domain.normalize import normalize  # noqa: PLC0415

    found = {
        normalize(case_service("disk", host, "/"), ())
        for host in ("", "10.0.0.4:9100", "10.0.0.5:9100", "db1:9100")
    }
    assert len(found) == 4
    assert case_service("kafka", "", "billing/orders") == "billing"
    assert title("connections", "db1:9187", "postgres") == "Database connections on db1:9187"


def test_only_known_components_are_measured(world: World) -> None:
    world.metrics.uses["memory"] = [({"service": n}, lambda at: 0.5) for n in ("api", "other")]
    world.service(components=("api",)).run_once()
    assert [r.name for r in world.service().resources()] == ["api"]


def test_an_unreadable_kind_does_not_hold_up_the_others(world: World) -> None:
    world.disk(lambda at: 0.5)
    world.metrics.broken = {"kafka", "redis"}
    assert world.service().run_once() == 1
    world.metrics.unreachable = True
    with pytest.raises(ExternalServiceError):
        world.service().run_once()


def test_what_is_gone_is_forgotten_unless_someone_decided(world: World) -> None:
    world.disk(lambda at: 0.5, "/a")
    world.disk(lambda at: 0.5, "/b")
    service = world.service()
    service.run_once()
    service.turn_on(service.find("disk", "/b").id, actor="user_ada")
    world.metrics.uses = {"redis": [({"instance": "r"}, lambda at: 0.1)]}
    world.clock.advance(8 * DAY)
    service.run_once()
    assert [(r.kind, r.name) for r in service.resources()] == [("disk", "/b"), ("redis", "redis")]


def test_an_enabled_resource_that_is_no_longer_measured_says_so(world: World) -> None:
    world.disk(lambda at: 0.5)
    world.on()
    world.disk(lambda at: 0.5, instance="10.0.0.5:9100")  # a second host joins
    world.run(3)
    oidc = FakeOIDC()
    http = make_client(world.db, world.clock, UlidIdGenerator(), KEY, oidc)
    login(http, oidc, ADA)
    page = http.get("/ui/capacity").text
    assert page.count("so it can&#39;t warn") + page.count("so it can't warn") == 1


def test_capacity_tenant_scoped(world: World) -> None:
    world.disk(_grows(world, full_in=10))
    disk = world.on()
    other = world.service("t_other")
    assert other.resources() == []
    with pytest.raises(NotFound):
        other.turn_off(disk.id, actor="user_eve")


# -- warnings --------------------------------------------------------------------------------


def test_capacity_warning_needs_two_days() -> None:
    days = {d: 0.4 + 0.02 * d for d in range(26)}
    first = next(d for d in range(5, 26) if runs_out(days, d))
    before = forecast(days, first - 1)
    assert isinstance(before, Forecast) and before.mid <= 14, "the day before said so too"
    once = dict.fromkeys(range(9), 0.5) | {9: 0.95}
    assert not runs_out(once, 9)


def test_capacity_nothing_warns_until_enabled(world: World) -> None:
    world.disk(_grows(world, full_in=3))
    world.service().run_once()
    assert world.run(72) == []
    disk = world.service().find("disk")
    world.service().turn_on(disk.id, actor="user_ada")
    assert _state(world.run(1))[0][1] == "firing"


def test_capacity_one_case_until_it_ends(world: World) -> None:
    grow, cleaned = _grows(world, full_in=20), world.now + 14 * DAY
    full = world.now + 20 * DAY
    world.disk(lambda at: grow(at) if at < cleaned else 0.3)
    world.on()
    sent = world.run(24 * 13)
    assert _state(sent) == [("RunningOut", "firing", "P3")], "once, however long it goes on"
    fired = world.service().find("disk").slow_fired_ts
    assert fired is not None and full - fired >= 7 * DAY, "the exit check of 1.3"
    (alert,) = sent
    assert alert["resource"] == "host:/data" and "Disk /data: it is running out" in alert["subject"]
    assert "full between 2026-12-2" in alert["subject"] and "growth_points_per_day=2" in str(alert)
    sent = world.run(24 * 9)
    assert _state(sent) == [("RunningOut", "resolved", "P3")]


def test_a_day_a_little_lower_does_not_end_it(world: World) -> None:
    grow, dip = _grows(world, full_in=14), world.now // DAY * DAY + 5 * DAY
    world.disk(lambda at: (grow(at) or 0) - (0.03 if dip <= at < dip + DAY else 0))
    world.on()
    assert [s for _, s, _ in _state(world.run(24 * 9))] == ["firing"]


def test_capacity_filling_now(world: World) -> None:
    start = world.now + 5 * 3600
    world.disk(lambda at: min(0.97, 0.4 + max(0, at - start) / (12 * 3600) * 0.6))
    world.on()
    sent = world.run(18)
    assert _state(sent) == [("FillingUp", "firing", "P2")]
    assert "full in about" in sent[0]["subject"] and "8" in sent[0]["subject"]
    assert world.run(24) == [], "97% full and no longer growing: it isn't over"


@pytest.mark.parametrize("seed", range(3))
def test_capacity_steady_never_warns(world: World, seed: int) -> None:
    noise = [random.Random(f"{seed}/{h}").gauss(0, 0.01) for h in range(24 * 60)]  # noqa: S311
    first = world.now - 40 * DAY

    def steady(at: int) -> float:
        hour = (at - first) // 3600 % len(noise)
        return 0.75 + 0.14 * math.sin(2 * math.pi * at / DAY) + noise[hour]

    world.disk(steady)
    world.on()
    assert world.run(24 * 14) == []


def test_filling_needs_history_and_a_new_level() -> None:
    fill: list[float | None] = [0.55 + 0.06 * i for i in range(7)]
    assert filling([*([0.5] * 80), *fill]) == pytest.approx(1.5)
    assert filling([*([0.5] * 20), *fill]) is None, "a day of history isn't enough"
    assert filling([*([0.5] * 70), 0.9, *([0.5] * 9), *fill]) is None, "it was there this week"
    assert filling([*([0.5] * 80), *fill[:-1], None]) is None


def test_turning_it_off_ends_a_warning_even_when_the_resource_is_gone(world: World) -> None:
    world.disk(_grows(world, full_in=5))
    disk = world.on()
    assert len(world.run(1)) == 1
    world.service().turn_off(disk.id, actor="user_ada")
    world.metrics.uses = {}
    assert _state(world.run(2)) == [("RunningOut", "resolved", "P3")]


def test_an_unreadable_prometheus_neither_warns_nor_ends(world: World) -> None:
    world.disk(_grows(world, full_in=5))
    world.on()
    assert len(world.run(1)) == 1
    world.metrics.unreachable = True
    world.clock.advance(3600)
    with pytest.raises(ExternalServiceError):
        world.service().run_once()
    world.metrics.unreachable = False
    assert world.run(1) == []


# -- a person --------------------------------------------------------------------------------


def test_an_administrator_turns_a_warning_on(world: World) -> None:
    seed_users(world.db, (BOB.sub, "analyst"))
    oidc = FakeOIDC()
    http = make_client(world.db, world.clock, UlidIdGenerator(), KEY, oidc)
    login(http, oidc, ADA)
    assert "Nothing measured yet" in http.get("/ui/capacity").text
    world.disk(_grows(world, full_in=10))
    world.disk(lambda at: 0.5, "/steady")
    world.metrics.unlimited = {"memory": [{"service": "api"}]}
    world.service().run_once()
    page = http.get("/ui/capacity").text
    assert "Full between" in page and "2.0 points" in page
    assert "No forecast: it isn&#39;t growing steadily" in page
    assert page.index("Disk /data") < page.index("Disk /steady"), "the earliest date first"
    assert "the container has no memory limit, so there is nothing to forecast" in page
    disk = world.service().find("disk", "/data")

    def post(action: str) -> int:
        form = {"csrf_token": http.cookies["sa_csrf"], "action": action}
        url = f"/ui/capacity/{disk.id}"
        return int(http.post(url, data=form, follow_redirects=False).status_code)

    assert post("off") == 422
    assert post("on") == 303
    world.service().run_once()
    assert "running out" in http.get("/ui/capacity").text
    uow = SqlUnitOfWork(world.db)
    with uow:
        events = _event_sink(uow, KEY, world.clock).trace_events("onboarding", TENANT)
    (decided,) = [e.payload for e in events if e.payload["action"] == "capacity_decided"]
    assert (decided["name"], decided["before"], decided["state"]) == ("/data", "proposed", "on")
    login(http, oidc, BOB)
    assert post("off") == 403
    assert "Only an administrator" in http.get("/ui/capacity").text


def test_the_command_line(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    from typer.testing import CliRunner  # noqa: PLC0415

    from sentinelwarden.entrypoints.cli import capacity as cli  # noqa: PLC0415
    from sentinelwarden.entrypoints.cli.main import app  # noqa: PLC0415

    monkeypatch.setattr(cli, "load_config_default", lambda path: "cfg")
    monkeypatch.setattr(cli, "resolve_master_key", lambda: KEY)
    monkeypatch.setattr(cli, "capacity_command", lambda cfg, key, use: use(world.service()))

    def run(*args: str) -> tuple[int, str]:
        done = CliRunner().invoke(app, ["capacity", *args])
        return done.exit_code, done.output

    assert run("list") == (0, "nothing measured yet\n")
    world.disk(_grows(world, full_in=10))
    world.disk(lambda at: 0.5, "/b")
    assert run("measure") == (0, "measured 2\n")
    assert run("on", "disk", "--by", "ada")[0] == 5, "which one?"
    assert run("on", "disk", "/data", "--by", "ada") == (0, "Disk /data: warning on\n")
    listed = run("list")[1]
    assert "80.0% used  full between 2026-12-1" in listed and "warning on" in listed
    assert run("off", "disk", "/nope", "--by", "ada")[0] == 4
    assert run("off", "disk", "/data", "--by", "ada")[0] == 0
    world.metrics.unreachable = True
    assert run("measure")[0] == 1


def test_old_days_are_swept(world: World) -> None:
    from sentinelwarden.adapters.db.repos.retention import SqlRetention  # noqa: PLC0415

    world.disk(lambda at: 0.5)
    world.service().run_once()
    before = int((world.clock.now() - timedelta(days=10)).timestamp())
    uow = SqlUnitOfWork(world.db)
    with uow:
        swept = SqlRetention(uow).purge(
            TENANT, events_before_ms=0, alerts_before_ts=0, comms_before_ts=0,
            capacity_before_ts=before,
        )  # fmt: skip
        left = uow.connection.execute(sa.text("SELECT MIN(day) FROM capacity_days")).scalar()
        uow.commit()
    assert swept["capacity_days"] > 0 and left == before // DAY
