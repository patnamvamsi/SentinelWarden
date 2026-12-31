"""WP-401 on both engines: the review queries, the published-row trigger and the page.

The unit module runs on SQLite; CI's integration legs run these on each engine.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from sentinelwarden.adapters.fakes.llm import FakeLLMProvider
from sentinelwarden.adapters.fakes.servicenow import FakeServiceNowHTTP, SyncASGITransport
from sentinelwarden.bootstrap import build_worker
from sentinelwarden.config.schema import AppConfig, ReviewsConfig
from sentinelwarden.entrypoints.worker.jobs import REVIEWS_DRAFT_LEASE
from sentinelwarden.entrypoints.worker.loop import Worker
from tests.integration.test_shadow_worker import _config
from tests.unit.test_reviews import (  # noqa: F401 — the fixture, and the tests to collect
    Incident,
    incident,
    test_a_person_edits_and_publishes_on_the_page,
    test_a_reopened_case_makes_its_review_out_of_date,
    test_a_save_never_overwrites_another,
    test_published_review_is_immutable,
    test_review_drafted_on_resolution,
    test_review_survives_event_retention,
    test_review_tenant_scoped,
    test_storm_cases_link_to_each_other,
)

pytestmark = pytest.mark.integration


def test_the_worker_drafts_reviews_unless_turned_off(
    incident: Incident,  # noqa: F811 — the fixture
    tmp_path: Path,
) -> None:
    def worker(config: AppConfig) -> Worker:
        return build_worker(
            config,
            master_key=incident.key,
            clock=incident.clock,
            ids=incident.ids,
            transport=SyncASGITransport(FakeServiceNowHTTP().app),
            llm_provider=FakeLLMProvider(),
            engine=incident.db,
        )

    config = _config(tmp_path)
    incident.resolve()
    (job,) = [j for j in worker(config).jobs if j.name == REVIEWS_DRAFT_LEASE]
    assert job.run().rows == 1
    assert incident.drafted().state == "draft"
    off = config.model_copy(update={"reviews": ReviewsConfig(enabled=False)})
    assert REVIEWS_DRAFT_LEASE not in [j.name for j in worker(off).jobs]
