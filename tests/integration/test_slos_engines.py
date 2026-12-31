"""WP-411 on both engines: the queries, the constraints, the page and the worker's job."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
import sqlalchemy as sa

from sentinelwarden.adapters.fakes.llm import FakeLLMProvider
from sentinelwarden.adapters.fakes.servicenow import FakeServiceNowHTTP, SyncASGITransport
from sentinelwarden.adapters.system.ids import UlidIdGenerator
from sentinelwarden.adapters.tools.signal_history import HttpSignalHistory
from sentinelwarden.bootstrap import build_worker
from sentinelwarden.config.schema import AppConfig, SlosConfig, ToolPrometheus
from sentinelwarden.entrypoints.worker.jobs import SLOS_COLLECT_LEASE
from sentinelwarden.entrypoints.worker.loop import Worker
from tests.integration.test_shadow_worker import _config
from tests.unit.test_slo_burn import (  # noqa: F401 — the fixture, and the tests to collect
    run,
    test_a_recovered_outage_does_not_alert_again,
    test_burn_alert_held_while_case_open,
    test_burn_needs_both_windows,
)
from tests.unit.test_slo_signals import (  # noqa: F401 — the fixture, and the tests to collect
    test_freshness_limit_from_measured_quiet,
    test_own_counters_are_checked_before_they_count,
    test_request_budget_counts_requests,
    wide,
)
from tests.unit.test_slos import (  # noqa: F401 — the fixture, and the tests to collect
    KEY,
    World,
    test_an_administrator_sets_a_target_on_the_page,
    test_an_outage_reduces_the_budget_by_its_length,
    test_bad_time_is_matched_to_the_cases_open_then,
    test_old_hours_are_swept,
    test_slo_collect_catches_up_once,
    test_slo_nothing_counts_until_enabled,
    test_slo_target_change_keeps_history,
    test_slo_tenant_scoped,
    world,
)

pytestmark = pytest.mark.integration


def test_the_worker_measures_and_counts_unless_turned_off(
    world: World,  # noqa: F811 — the fixture
    tmp_path: Path,
) -> None:
    def worker(config: AppConfig) -> Worker:
        return build_worker(
            config,
            master_key=KEY,
            clock=world.clock,
            ids=UlidIdGenerator(),
            transport=SyncASGITransport(FakeServiceNowHTTP().app),
            llm_provider=FakeLLMProvider(),
            engine=world.db,
            minutes=HttpSignalHistory(
                prometheus=httpx.Client(
                    base_url="http://prom", transport=httpx.MockTransport(world.prom)
                ),
                loki=None,
            ),
        )

    config = _config(tmp_path)
    assert SLOS_COLLECT_LEASE not in [j.name for j in worker(config).jobs], "no Prometheus"
    tools = config.tools.model_copy(update={"prometheus": ToolPrometheus(base_url="http://prom")})
    config = config.model_copy(update={"tools": tools})
    (job,) = [j for j in worker(config).jobs if j.name == SLOS_COLLECT_LEASE]
    assert job.run().rows == 1, "one service measured"
    off = config.model_copy(update={"slos": SlosConfig(enabled=False)})
    assert SLOS_COLLECT_LEASE not in [j.name for j in worker(off).jobs]


def test_an_enabled_target_needs_a_value_and_a_person(world: World) -> None:  # noqa: F811
    world.service().measure()
    with pytest.raises(sa.exc.IntegrityError), world.db.begin() as conn:
        conn.execute(sa.text("UPDATE slos SET state = 'enabled'"))
