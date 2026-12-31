"""WP-431 (ADR-0039) on both engines."""

from __future__ import annotations

import pytest

from tests.unit.test_toil import (  # noqa: F401 — the fixture, and the tests to collect
    test_repeated_fix_done_by_runbook_is_not_manual,
    test_repeated_fix_ignores_drills_and_false_alarms,
    test_repeated_fix_is_same_steps_any_cause,
    test_repeated_fix_says_what_a_runbook_needs,
    test_repeated_fix_tenant_scoped,
    test_the_last_outcome_recorded_counts,
    test_the_page_the_api_and_the_command,
    world,
)

pytestmark = pytest.mark.integration
