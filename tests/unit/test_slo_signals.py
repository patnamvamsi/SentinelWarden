"""WP-413 (ADR-0037 §1): freshness targets, and targets counted in requests.

``Metrics`` extends the simulated Prometheus with a topic's offsets, request
counters and Loki's line counts. It evaluates the queries the product sends
from raw samples, one a minute; an ``increase`` treats a fall as a restart, as
Prometheus does. The real queries were checked with ``promtool test rules``.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest

from sentinelwarden.adapters.fakes.oidc import FakeOIDC
from sentinelwarden.adapters.system.ids import UlidIdGenerator
from sentinelwarden.adapters.tools.signal_history import HttpSignalHistory
from sentinelwarden.app.slos import SloService
from sentinelwarden.bootstrap import _slos
from sentinelwarden.domain.errors import DomainValidationError, ExternalServiceError
from sentinelwarden.domain.slo import (
    MIN_REQUESTS,
    Signal,
    bad_since_query,
    burn_alerts,
    burn_id,
    classify,
    good_query,
    parse_selector,
    request_signals,
)
from tests.unit.api_support import ADA, TENANT, login, make_client
from tests.unit.test_slo_burn import _case
from tests.unit.test_slos import DAY, KEY, Prom, Span, World, _budget, _in, _ok, world  # noqa: F401

pytestmark = pytest.mark.unit

TOTAL = 'http_requests_total{service="api"}'
GOOD = 'http_requests_total{service="api",code!~"5.."}'
Rate = Callable[[int], int]


@dataclass
class Metrics(Prom):
    #: Per topic: when nothing was published. Otherwise 5 messages every 10 minutes.
    topics: dict[str, list[Span]] = field(default_factory=dict)
    #: Per counter: requests in the minute that ends at a time.
    counters: dict[str, Rate] = field(default_factory=dict)
    #: When the service restarted, and its counters with it.
    restarts: list[int] = field(default_factory=list)
    #: Per service: when it logged nothing. Otherwise a line a minute.
    logs: dict[str, list[Span]] = field(default_factory=dict)
    loki_down: bool = False
    #: The labels the discovery query finds.
    series: list[dict[str, str]] = field(default_factory=list)

    def _retained(self, at: int) -> bool:
        now = int(self.clock.now().timestamp())
        return now - self.retention_s <= at <= now and not _in(self.exporters_down, at)

    def _value(self, query: str, at: int) -> float | None:
        if query.startswith("sum(count_over_time("):
            if self.loki_down:
                return None
            named = re.search(r'service="([^"]+)"', query)
            names = [named.group(1)] if named else list(self.logs)
            lines = sum(not _in(self.logs[n], at) for n in names)
            return float(lines) or None  # no lines, no series
        if found := re.fullmatch(
            r'sum\(kafka_topic_partition_current_offset\{topic="([^"]+)"\}\)', query
        ):
            return self._offset(found.group(1), at) if self._retained(at) else None
        if found := re.fullmatch(r"count\((.+\})\)", query):
            return 1.0 if self._retained(at) else None
        if found := re.fullmatch(r"sum\(increase\((.+)\[1h\]\)\)", query):
            return self._increase(found.group(1), at)
        return super()._value(query, at)

    def _offset(self, topic: str, at: int) -> float:
        start = int(self.clock.now().timestamp()) // DAY * DAY - 40 * DAY
        silent = sum(
            max(0, min(at, b) // 600 - max(start, a) // 600) for a, b in self.topics[topic]
        )
        return 5.0 * ((at - start) // 600 - silent)

    def _increase(self, counter: str, at: int) -> float | None:
        minutes = [m for m in range(at - 3600 + 60, at + 1, 60) if self._retained(m)]
        if not minutes:
            return None
        raw, value = [], 0
        for m in minutes:  # what the counter itself reads, back to 0 at a restart
            value = 0 if any(m - 60 < r <= m for r in self.restarts) else value
            value += self.counters[counter](m)
            raw.append(value)
        rises = [b - a if b >= a else b for a, b in zip([0, *raw], raw, strict=False)]
        return sum(rises) * 1.0004  # extrapolated to the window's edges: never whole

    def __call__(self, request: httpx.Request) -> httpx.Response:
        query = request.url.params["query"]
        if request.url.path == "/loki/api/v1/query_range":
            params = request.url.params
            start, end = (int(params[k]) // 10**9 for k in ("start", "end"))
            points = [(at, self._value(query, at)) for at in range(start, end + 1, 60)]
            values = [[at, str(v)] for at, v in points if v is not None]
            return _ok("matrix", [{"metric": {}, "values": values}] if values else [])
        if request.url.path == "/api/v1/query" and not self.unreachable:
            if "kafka_topic" in query:
                return _ok("vector", [_one({"topic": t}) for t in self.topics])
            if "__name__" in query:
                return _ok("vector", [_one(s) for s in self.series])
            if query in self.counters:
                return _ok("vector", [_one({"service": "api"})])
            if query.startswith("http_"):
                return _ok("vector", [])
        return super().__call__(request)


def _one(labels: dict[str, str]) -> dict[str, Any]:
    return {"metric": labels, "value": [0, "1"]}


@dataclass
class Wide(World):
    """The simulated system with topics, requests and logs."""

    producers: dict[str, set[str]] = field(default_factory=dict)

    def service(self, tenant: str = TENANT, components: tuple[str, ...] = ()) -> SloService:
        def client() -> httpx.Client:
            return httpx.Client(base_url="http://x", transport=httpx.MockTransport(self.prom))

        reader = HttpSignalHistory(prometheus=client(), loki=client())
        return _slos(
            self.db, KEY, tenant, self.clock, UlidIdGenerator(),
            reader=lambda: reader, components=lambda: components,
            producers=lambda: self.producers,
        )  # fmt: skip

    @property
    def metrics(self) -> Metrics:
        assert isinstance(self.prom, Metrics)
        return self.prom


@pytest.fixture
def wide(world: World) -> Iterator[Wide]:  # noqa: F811 — the fixture
    yield Wide(world.db, world.clock, Metrics(world.clock))


def _requests(wide: Wide, total: Rate, failed: Rate) -> None:
    wide.metrics.counters = {TOTAL: total, GOOD: lambda at: total(at) - failed(at)}
    wide.metrics.series = [
        {"service": "api", "__name__": "http_requests_total", "code": c} for c in ("200", "503")
    ]


# -- freshness -------------------------------------------------------------------------------


def test_freshness_limit_from_measured_quiet(wide: Wide) -> None:
    wide.metrics.topics = {"orders": [], "nightly": [(0, wide.now - 3 * DAY)]}
    wide.producers = {"orders": {"api"}, "nightly": {"batch", "api"}}
    wide.service().measure()
    (view,) = wide.service().views()
    slo = view.slo
    assert (slo.service, slo.measure) == ("api", "topic:orders"), "two producers name no service"
    assert slo.limit_s is not None and slo.limit_s >= 600, "it publishes every 10 minutes"
    assert slo.proposed == "99.9%" and slo.bad == 0

    wide.service().enable(slo.id, "99.5", actor="user_ada")
    wide.service().collect()
    before = _budget(wide, slo)
    at = wide.now
    wide.metrics.topics["orders"].append((at, at + 3 * 3600))
    wide.pass_time(hours=6)
    wide.service().collect()
    after = _budget(wide, slo)
    quiet = 180 - slo.limit_s // 60  # the limit is over before a minute is bad
    assert after.bad == pytest.approx(quiet, abs=11) and after.unknown == before.unknown


def test_a_topic_normally_quiet_for_hours_gets_no_target(wide: Wide) -> None:
    now = wide.now
    wide.metrics.topics = {"daily": [(now - d * DAY, now - d * DAY + DAY - 900) for d in range(9)]}
    wide.producers = {"daily": {"batch"}}
    slos = wide.service()
    slos.measure()
    slo = slos.find("batch")
    assert slo.limit_s is None and slo.proposed is None and "normally quiet" in slo.reason
    with pytest.raises(DomainValidationError, match="normally quiet"):
        slos.enable(slo.id, "99", actor="user_ada")


def test_silence_is_bad_only_when_all_of_it_was_seen() -> None:
    topic = Signal("topic:t", "api", limit_s=180)
    offsets: list[float | None] = [1, 2, 3, 4, 4, 4, 4, None, 4, 4, 4, 4, 9]
    assert classify(topic, offsets) == [
        True, True, True, False, None, None, None, False, False, True,
    ]  # fmt: skip
    logs = Signal("logs", "api", limit_s=120)
    lines: list[float | None] = [3, None, None, None, None]
    assert classify(logs, lines, [9, 9, 9, None, 9]) == [False, None, None]


def test_log_lines_are_added_by_a_person_and_never_proposed(wide: Wide) -> None:
    wide.metrics.logs = {"api": [], "db": []}
    slos = wide.service()
    slos.measure()
    assert slos.views() == []
    slo = slos.add("api", "logs", actor="ada")
    assert slo.state == "proposed" and slo.proposed == "99.9%" and slo.limit_s
    assert slo.measured_days == pytest.approx(7, abs=0.1)
    slos.measure()
    assert slos.find("api").id == slo.id, "the daily measurement keeps it"
    slos.enable(slo.id, "99", actor="ada")
    slos.collect()
    before = _budget(wide, slo).bad
    wide.metrics.logs["api"].append((wide.now, wide.now + 7200))
    wide.pass_time(hours=4)
    slos.collect()
    assert _budget(wide, slo).bad - before == 120 - slo.limit_s // 60 + 1
    (alert, *_) = slos.burn_alerts(slos.find("api"))
    assert alert.detector is None and "log silence detector" in alert.left_out
    with pytest.raises(DomainValidationError, match="nothing measured"):
        wide.metrics.logs["mute"] = [(0, wide.now + DAY)]
        slos.add("mute", "logs", actor="ada")


def test_an_unreadable_loki_does_not_hold_up_the_measurement(
    wide: Wide, monkeypatch: pytest.MonkeyPatch
) -> None:
    wide.metrics.logs = {"api": []}
    wide.metrics.containers = {"db": []}
    slo = wide.service().add("api", "logs", actor="ada")
    real = HttpSignalHistory.values

    def flaky(self: Any, engine: Any, expr: str, **kw: Any) -> Any:
        if engine == "loki":
            raise ExternalServiceError("timed out")  # noqa: TRY003
        return real(self, engine, expr, **kw)

    monkeypatch.setattr(HttpSignalHistory, "values", flaky)
    assert wide.service().measure() == 1
    assert wide.service().find("db") and wide.service().find("api").id == slo.id


# -- requests --------------------------------------------------------------------------------


def test_request_budget_counts_requests(wide: Wide) -> None:
    outage = wide.now
    _requests(wide, lambda _: 10, lambda at: 5 if outage < at <= outage + 1200 else 0)
    slos = wide.service()
    slos.measure()
    slo = slos.find("api")
    assert (slo.measure, slo.good_query, slo.total_query) == ("requests", GOOD, TOTAL)
    assert slo.proposed == "99.9%" and slo.measured_days == pytest.approx(7, abs=0.1)
    slos.enable(slo.id, "99.9", actor="user_ada")
    slos.collect()
    before = _budget(wide, slo)
    assert before.counted and before.bad == 0
    assert before.allowed == pytest.approx(before.good / 1000)
    wide.pass_time(hours=2)
    slos.collect()
    view, (hour,), unmatched = slos.view(slo.id)
    after = view.budget
    assert after is not None and after.bad == 100, "20 minutes of 5 failures each"
    assert after.good + after.bad - before.good == 1200, "two hours of 600"
    assert (hour.start, hour.failed, hour.requests, unmatched) == (outage, 100, 600, 100)


def test_request_counter_reset_is_not_failure(wide: Wide) -> None:
    _requests(wide, lambda _: 10, lambda _: 0)
    slos = wide.service()
    slos.measure()
    slo = slos.find("api")
    slos.enable(slo.id, "99.9", actor="user_ada")
    slos.collect()
    wide.metrics.restarts.append(wide.now + 1800)
    wide.pass_time(hours=2)
    slos.collect()
    assert _budget(wide, slo).bad == 0


def test_low_traffic_does_not_alert(wide: Wide) -> None:
    _requests(wide, lambda at: at % 3600 == 0, lambda _: 0)
    slos = wide.service()
    slos.measure()
    slo = slos.find("api")
    assert slo.proposed is None and "a proposal needs 1000" in slo.reason
    found = burn_alerts(slo.signal, 9950, since=0, now=30 * DAY)
    assert len(found) == 3
    for alert in found:
        assert alert.detector is not None
        window = f"[{alert.level.long_s // 60}m]"
        assert f"(sum(increase({TOTAL}{window})) >= {MIN_REQUESTS})" in alert.detector.expr


def test_no_good_request_at_all_is_every_one_failing(wide: Wide) -> None:
    _requests(wide, lambda _: 10, lambda _: 10)
    slos = wide.service()
    slos.measure()
    slo = slos.find("api")
    assert slo.good == 0 and slo.bad > 0 and slo.proposed is None
    assert "of the requests" in slo.reason
    assert "or vector(0)" in bad_since_query(slo.signal, 9950, 600)


def test_unmeasured_hours_are_unknown_not_good(wide: Wide) -> None:
    _requests(wide, lambda _: 10, lambda _: 0)
    slos = wide.service()
    slos.measure()
    slo = slos.find("api")
    slos.enable(slo.id, "99", actor="user_ada")
    slos.collect()
    before = _budget(wide, slo)
    wide.metrics.exporters_down.append((wide.now, wide.now + 7200))
    wide.pass_time(hours=3)
    slos.collect()
    after = _budget(wide, slo)
    assert after.unknown - before.unknown == 120 and after.good == before.good + 600


def test_own_counters_are_checked_before_they_count(wide: Wide) -> None:
    fast = 'http_request_duration_seconds_bucket{service="api",le="0.5"}'
    count = 'http_request_duration_seconds_count{service="api"}'
    wide.metrics.counters = {count: lambda _: 10, fast: lambda _: 9}
    slos = wide.service()
    with pytest.raises(DomainValidationError, match="no such counter"):
        slos.add("api", "latency", good=fast.replace("0.5", "0.7"), total=count, actor="ada")
    slo = slos.add("api", "latency", good=fast, total=count, actor="ada")
    assert slo.achieved == "90%" and slo.proposed == "90%"
    slos.enable(slo.id, "90", actor="ada")
    slos.collect()
    with pytest.raises(DomainValidationError, match="turn it off first"):
        slos.add("api", "latency", good=fast, total=count, actor="ada")
    slos.turn_off(slo.id, actor="ada")
    again = slos.add("api", "latency", good=count, total=count, actor="ada")
    assert again.id != slo.id and slos.view(again.id)[0].budget is None, "it starts again"
    with pytest.raises(DomainValidationError, match="only for requests"):
        slos.add("api", "logs", good=fast, actor="ada")


@pytest.mark.parametrize(
    "text",
    [
        "", "up", "up{}", 'up{a="b"}[5m]', 'sum(up{a="b"})', 'up{a="b"} or vector(1)',
        'up{a="b"}) or (up{a="b"}', 'up{a="b\n"}', 'up{a="' + "x" * 600 + '"}',
    ],
)  # fmt: skip
def test_a_counter_is_a_name_and_labels_only(text: str) -> None:
    with pytest.raises(DomainValidationError):
        parse_selector(text)


def test_a_counter_may_match_any_way() -> None:
    text = 'app:http_total{service="a\\"b", code!~"5..|429",path=~"/x{1,2}"}'
    assert parse_selector(f" {text} ") == text


def test_known_counters_need_a_status_label() -> None:
    otel = "http_server_request_duration_seconds_count"
    found = request_signals(
        [
            {"service": "web", "__name__": otel, "http_response_status_code": "200"},
            {"service": "plain", "__name__": "http_requests_total"},
            {"service": 'x"}', "__name__": "http_requests_total", "code": "200"},
        ]
    )
    assert [g.service for g in found] == ["web"]
    assert found[0].good_query == (f'{otel}{{service="web",http_response_status_code!~"5.."}}')


# -- shared ----------------------------------------------------------------------------------


def test_a_topics_alert_is_not_mistaken_for_a_longer_names(wide: Wide) -> None:
    wide.metrics.topics = {"orders": [], "orders.v2": []}
    wide.producers = {"orders": {"api"}, "orders.v2": {"api"}}
    slos = wide.service()
    slos.measure()
    for view in slos.views():
        slos.enable(view.slo.id, "99.5", actor="user_ada")
    _case(wide, "case_x")
    from tests.unit.test_slo_burn import _resolve  # noqa: PLC0415

    _resolve(wide, "case_x")
    wide.pass_time(minutes=30)
    asked: list[str] = []
    burning = burn_id(Signal("topic:orders.v2", "api"))
    (det, *_) = [d for d in slos.burns() if d.id.startswith(burning)]

    def bad_since(expr: str) -> bool:
        asked.append(expr)
        return False

    slos.hold(det, bad_since)
    assert 'topic="orders.v2"' in asked[0]


def test_good_query_is_unknown_without_the_windows_start() -> None:
    query = good_query(Signal("topic:orders", "api", limit_s=1200))
    assert "[20m]" in query and "offset 20m" in query


def test_the_pages_word_each_kind(wide: Wide) -> None:
    outage = wide.now - 7200
    _requests(wide, lambda _: 1000, lambda at: 500 if outage < at <= outage + 600 else 0)
    wide.metrics.topics = {"orders": [], "daily": [(0, wide.now - 7200)]}
    wide.producers = {"orders": {"api"}, "daily": {"batch"}}
    wide.metrics.logs = {"api": []}
    slos = wide.service()
    slos.measure()
    logs = slos.add("api", "logs", actor="ada")
    requests, topic = slos.find("api", "requests"), slos.find("api", "topic:orders")
    slos.enable(requests.id, "99.9", actor="ada")
    slos.collect()
    oidc = FakeOIDC()
    http = make_client(wide.db, wide.clock, UlidIdGenerator(), KEY, oidc)
    login(http, oidc, ADA)
    listed = http.get("/ui/slos").text
    assert "publishes to <code>orders</code>" in listed and "requests succeed" in listed
    assert "failures" in listed
    page = http.get(f"/ui/slos/{requests.id}").text
    assert re.search(r"5,00\d of 60,0\d\d", page) and "failures in the" in page
    assert "99% allows 1 failure in 100" in page
    assert "That limit was measured" in http.get(f"/ui/slos/{topic.id}").text
    assert "not that it works" in http.get(f"/ui/slos/{logs.id}").text
    quiet = http.get(f"/ui/slos/{slos.find('batch').id}").text
    assert "No target is proposed" in quiet and "Set a target" not in quiet


def test_the_command_line_adds_a_target(wide: Wide, monkeypatch: pytest.MonkeyPatch) -> None:
    from typer.testing import CliRunner  # noqa: PLC0415

    from sentinelwarden.entrypoints.cli import slo as slo_cli  # noqa: PLC0415
    from sentinelwarden.entrypoints.cli.main import app  # noqa: PLC0415

    monkeypatch.setattr(slo_cli, "load_config_default", lambda path: "cfg")
    monkeypatch.setattr(slo_cli, "resolve_master_key", lambda: KEY)
    monkeypatch.setattr(slo_cli, "slo_command", lambda cfg, key, use: use(wide.service()))
    _requests(wide, lambda _: 10, lambda _: 0)

    def run(*args: str) -> tuple[int, str]:
        done = CliRunner().invoke(app, ["slo", *args])
        return done.exit_code, done.output

    code, out = run("add", "api", "requests", "--good", GOOD, "--total", TOTAL, "--by", "ada")
    assert (code, out) == (0, "api: requests measured, achieved 100%, proposed 99.9%\n")
    assert run("add", "api", "requests", "--good", "up", "--total", TOTAL, "--by", "ada")[0] == 5
    assert run("set", "api", "99", "--by", "ada")[0] == 0
    wide.service().collect()
    assert "failures left" in run("list")[1]
