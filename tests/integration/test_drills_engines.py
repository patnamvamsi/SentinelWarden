"""WP-441 (ADR-0040) on both engines."""

from __future__ import annotations

import pytest
import sqlalchemy as sa

from tests.unit.test_drills import (  # noqa: F401 — the fixture, and the tests to collect
    World,
    test_drill_cancelled_counts_for_nothing,
    test_drill_judges_the_case_with_the_expected_label,
    test_drill_nobody_noticed_fails,
    test_drill_one_at_a_time_and_never_beside_an_open_case,
    test_drill_passes_when_noticed_named_and_explained,
    test_drill_tenant_scoped,
    test_the_drills_page,
    world,
)

pytestmark = pytest.mark.integration


def test_an_ended_drill_has_an_end(world: World) -> None:  # noqa: F811 — the fixture
    world.start()
    with pytest.raises(sa.exc.IntegrityError), world.db.begin() as conn:
        conn.execute(sa.text("UPDATE drills SET state = 'ended'"))
