"""WP-421 and WP-422 on both engines: the queries, the constraints, the page and the job."""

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
from sentinelwarden.config.schema import AppConfig, CapacityConfig, ToolPrometheus
from sentinelwarden.entrypoints.worker.jobs import CAPACITY_COLLECT_LEASE
from sentinelwarden.entrypoints.worker.loop import Worker
from tests.integration.test_shadow_worker import _config
from tests.unit.test_capacity import (  # noqa: F401 — the fixture, and the tests to collect
    KEY,
    World,
    test_a_limit_taken_away_takes_the_date_with_it,
    test_an_administrator_turns_a_warning_on,
    test_capacity_filling_now,
    test_capacity_one_case_until_it_ends,
    test_capacity_outlives_prometheus,
    test_capacity_tenant_scoped,
    test_old_days_are_swept,
    test_what_is_gone_is_forgotten_unless_someone_decided,
    world,
)

pytestmark = pytest.mark.integration


def test_the_worker_measures_unless_turned_off(
    world: World,  # noqa: F811 — the fixture
    tmp_path: Path,
) -> None:
    def worker(config: AppConfig) -> Worker:
        client = httpx.Client(base_url="http://prom", transport=httpx.MockTransport(world.metrics))
        return build_worker(
            config,
            master_key=KEY,
            clock=world.clock,
            ids=UlidIdGenerator(),
            transport=SyncASGITransport(FakeServiceNowHTTP().app),
            llm_provider=FakeLLMProvider(),
            engine=world.db,
            series=HttpSignalHistory(prometheus=client, loki=None),
        )

    world.disk(lambda at: 0.5)
    config = _config(tmp_path)
    assert CAPACITY_COLLECT_LEASE not in [j.name for j in worker(config).jobs], "no Prometheus"
    tools = config.tools.model_copy(update={"prometheus": ToolPrometheus(base_url="http://prom")})
    config = config.model_copy(update={"tools": tools})
    (job,) = [j for j in worker(config).jobs if j.name == CAPACITY_COLLECT_LEASE]
    assert job.run().rows == 1, "one disk measured"
    off = config.model_copy(update={"capacity": CapacityConfig(enabled=False)})
    assert CAPACITY_COLLECT_LEASE not in [j.name for j in worker(off).jobs]


def test_a_warning_that_is_on_needs_a_person(world: World) -> None:  # noqa: F811
    world.disk(lambda at: 0.5)
    world.service().run_once()
    with pytest.raises(sa.exc.IntegrityError), world.db.begin() as conn:
        conn.execute(sa.text("UPDATE capacity SET state = 'on'"))
