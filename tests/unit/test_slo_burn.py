"""WP-412 (ADR-0037 §5): alerts when an error budget is used too fast.

The queries themselves were checked with ``promtool test rules``. Here
``Burning`` answers them from the same simulated outages by evaluating what
each one asks: the share of bad minutes in its two windows.
"""

from __future__ import annotations

import re
from datetime import timedelta
from typing import Any

import pytest
import sqlalchemy as sa

from sentinelwarden.app.detector_eval import SOURCE
from sentinelwarden.app.slos import Slo
from sentinelwarden.bootstrap import detector_evaluator_for
from sentinelwarden.config.schema import SlosConfig, ToolPrometheus
from sentinelwarden.domain.slo import BURN_FOR_S, Signal, burn_alerts
from tests.unit.api_support import TENANT
from tests.unit.test_slos import DAY, KEY, World, _in, world  # noqa: F401 — the fixture
from tests.unit.test_triage_service import _shadow_config

pytestmark = pytest.mark.unit

_PART = re.compile(r"(avg|count)_over_time\(.*?\[(\d+)m:(\d+)m\]\) (>|>=) ([\d.]+)\)")


class Burning:
    """The burn queries answered over the simulated system."""

    def __init__(self, world: World) -> None:  # noqa: F811
        self.world = world

    def _good(self, seconds: int, step: int) -> list[bool]:
        prom, now = self.world.prom, self.world.now
        found = []
        for at in range(now - seconds + step, now + 1, step):
            if not _in(prom.exporters_down, at):
                found.append(not _in(prom.containers["api"], at))
        return found

    def instant(self, _engine: str, expr: str) -> list[dict[str, str]]:
        since = re.fullmatch(r"min_over_time\(.*\[(\d+)m:1m\]\) < 1", expr)
        if since:
            return [] if all(self._good(int(since.group(1)) * 60, 60)) else [{}]
        parts = _PART.findall(expr)
        assert len(parts) == 4, expr
        for kind, minutes, step, _, limit in parts:
            good = self._good(int(minutes) * 60, int(step) * 60)
            if kind == "count" and len(good) < float(limit):
                return []
            if kind == "avg" and not (good and 1 - sum(good) / len(good) > float(limit)):
                return []
        return [{}]


@pytest.fixture
def run(world: World, ids: Any) -> Any:  # noqa: F811
    config = _shadow_config()
    config = config.model_copy(
        update={
            "tenant": config.tenant.model_copy(update={"id": TENANT}),
            "tools": config.tools.model_copy(
                update={"prometheus": ToolPrometheus(base_url="http://prom")}
            ),
        }
    )

    def go(minutes: int, *, mode: str = "internal") -> tuple[int, dict[str, Any]]:
        """Evaluate once a minute; the alerts sent, and the final state by level."""
        slos = SlosConfig(burn_alerts=mode)  # type: ignore[arg-type]
        evaluator = detector_evaluator_for(
            config.model_copy(update={"slos": slos}),
            world.db,
            world.clock,
            ids=ids,
            master_key=KEY,
            query=Burning(world),
        )
        sent = 0
        for _ in range(minutes):
            world.pass_time(minutes=1)
            sent += evaluator.run_once()
        return sent, {k.rsplit(".", 1)[1]: v for k, v in evaluator.state().items()}

    return go


def _case(world: World, case_id: str, *, severity: str = "P1", service: str = "api") -> None:  # noqa: F811
    with world.db.begin() as conn:
        conn.execute(
            sa.text(
                "INSERT INTO cases (id, tenant_id, fingerprint, origin, status, severity, "
                "service, opened_ts, last_alert_ts, trace_id) VALUES "
                "(:id, :t, :id, 'alert', 'triaged', :sev, :svc, :o, :o, :id)"
            ),
            {"id": case_id, "t": TENANT, "sev": severity, "svc": service, "o": world.now},
        )


def _resolve(world: World, case_id: str) -> None:  # noqa: F811
    with world.db.begin() as conn:
        conn.execute(
            sa.text("UPDATE cases SET status = 'resolved', resolved_ts = :r WHERE id = :id"),
            {"r": world.now, "id": case_id},
        )


def _down(world: World, minutes: int, *, after: int = 0) -> None:  # noqa: F811
    start = world.now + after * 60
    world.prom.containers["api"].append((start, start + minutes * 60))


def _enabled(world: World, target: str = "99.5") -> Slo:  # noqa: F811
    return world.enabled(target)


def test_burn_needs_both_windows(world: World, run: Any) -> None:  # noqa: F811
    _enabled(world)
    _down(world, 30)
    sent, state = run(4)
    assert sent == 0 and state["fast"]["fired"] is None, "not before it held for 5 minutes"
    sent, state = run(12)
    assert sent >= 1 and state["fast"]["fired"] is not None
    with world.db.connect() as conn:
        sources = conn.execute(sa.text("SELECT DISTINCT source FROM webhook_inbox")).scalars()
        assert list(sources) == [SOURCE], "it enters as any detector's alert does"
    run(14)
    _, state = run(10)  # the hour still holds the outage, the last 5 minutes don't
    assert state["fast"]["fired"] is None, "it ends soon after the failure does"


def test_burn_alert_held_while_case_open(world: World, run: Any) -> None:  # noqa: F811
    _enabled(world)
    _down(world, 60)
    run(3)
    _case(world, "case_down")  # what the container-down detector opens
    sent, state = run(50)
    assert sent == 0 and state["fast"]["held"] == "case_down"


@pytest.mark.parametrize(
    ("severity", "service"), [("P3", "api"), ("P1", "billing")], ids=["minor", "elsewhere"]
)
def test_another_case_does_not_hold_it(
    world: World,  # noqa: F811
    run: Any,
    severity: str,
    service: str,
) -> None:
    _enabled(world)
    _case(world, "case_x", severity=severity, service=service)
    _down(world, 60)
    assert run(20)[0] >= 1


def test_a_recovered_outage_does_not_alert_again(world: World, run: Any) -> None:  # noqa: F811
    _enabled(world)
    _down(world, 45)
    run(3)
    _case(world, "case_down")
    run(45)
    _resolve(world, "case_down")
    sent, state = run(180)  # still inside the 6-hour windows
    assert sent == 0 and state["slow"]["held"] == "case_down"


def test_burn_fires_after_case_if_still_burning(world: World, run: Any) -> None:  # noqa: F811
    _enabled(world)
    _down(world, 120)
    run(3)
    _case(world, "case_down")
    run(20)
    _resolve(world, "case_down")  # closed too early: it is still down
    assert run(5)[0] >= 1


def test_burn_impossible_alert_left_out() -> None:
    def left_out(target_bp: int) -> dict[str, str]:
        found = burn_alerts(Signal("running", "api"), target_bp, since=0, now=30 * DAY)
        return {a.level.name: a.left_out for a in found if a.detector is None}

    assert left_out(9950) == {}
    assert list(left_out(9000)) == ["fast"] and "10.0 times" in left_out(9000)["fast"]
    assert list(left_out(8000)) == ["fast", "medium"]
    young = burn_alerts(Signal("running", "api"), 9950, since=0, now=DAY)
    assert [a.level.name for a in young if a.detector is None] == ["slow"], (
        "the time before it existed would read as an outage"
    )


def test_burn_sparse_window_is_silent(world: World, run: Any) -> None:  # noqa: F811
    _enabled(world)
    start = world.now - 3600
    world.prom.exporters_down.append((start, start + 3600))
    _down(world, 20)
    _, state = run(20)
    assert state["fast"]["since"] is None, "20 known minutes of 60 aren't enough"


def test_who_evaluates_the_burn_alerts(world: World, run: Any) -> None:  # noqa: F811
    slo = _enabled(world)
    _down(world, 60)
    assert run(20, mode="exported") == (0, {}) and run(20, mode="off") == (0, {})
    assert run(10)[0] >= 1
    world.service().turn_off(slo.id, actor="user_ada")
    sent, state = run(1)
    assert sent >= 1 and state == {}, "turned off while firing: it resolves"


def test_the_exported_rules_are_the_same_alerts(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import yaml  # noqa: PLC0415

    from sentinelwarden import bootstrap  # noqa: PLC0415
    from sentinelwarden.domain.errors import ConfigError  # noqa: PLC0415

    _enabled(world)
    monkeypatch.setattr(bootstrap, "slo_command", lambda cfg, key, use: use(world.service()))
    config = _shadow_config()
    with pytest.raises(ConfigError, match="exported"):
        bootstrap.slo_rules(config, KEY)
    config = config.model_copy(update={"slos": SlosConfig(burn_alerts="exported")})
    (group,) = yaml.safe_load(bootstrap.slo_rules(config, KEY))["groups"]
    assert [r["labels"]["detector"].rsplit(".", 1)[1] for r in group["rules"]] == [
        "fast", "medium", "slow",
    ]  # fmt: skip
    assert {r["for"] for r in group["rules"]} == {f"{BURN_FOR_S // 60}m"}
    assert {r["labels"]["service"] for r in group["rules"]} == {"api"}


def test_the_page_shows_each_alert(world: World, run: Any) -> None:  # noqa: F811
    from sentinelwarden.adapters.fakes.oidc import FakeOIDC  # noqa: PLC0415
    from sentinelwarden.adapters.system.ids import UlidIdGenerator  # noqa: PLC0415
    from tests.unit.api_support import ADA, login, make_client  # noqa: PLC0415

    slo = _enabled(world, "90")
    _down(world, 300)
    run(3)
    _case(world, "case_down")
    run(int(timedelta(hours=4) / timedelta(minutes=1)))
    oidc = FakeOIDC()

    def page(**extra: Any) -> str:
        http = make_client(world.db, world.clock, UlidIdGenerator(), KEY, oidc, **extra)
        login(http, oidc, ADA)
        return str(http.get(f"/ui/slos/{slo.id}").text)

    shown = page()
    assert "a total outage uses this budget only 10.0 times too fast" in shown
    assert 'waiting behind <a href="/ui/cases/case_down">' in shown
    assert "sentinelwarden slo rules" in page(burn_alerts="exported")
    assert "Turned off for every target" in page(burn_alerts="off")
