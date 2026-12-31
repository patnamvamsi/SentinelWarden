"""What a deployment measures: its history (WP-215), and a detector's query now (WP-224)."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import Protocol

from sentinelwarden.domain.signal_detectors import Engine, Signals


class SignalHistoryReader(Protocol):
    def measure(self, components: Iterable[str], *, now: datetime, days: int) -> Signals:
        """The signals for ``components`` over the last ``days``, in fixed steps."""
        ...


class SignalQuery(Protocol):
    def instant(self, engine: Engine, expr: str) -> list[dict[str, str]]:
        """The labels of each series ``expr`` returns now (empty: the condition doesn't hold).

        Raises ``ExternalServiceError`` when the query can't run.
        """
        ...


class MinuteReader(Protocol):
    """ADR-0037: one expression's value, minute by minute (or in longer steps)."""

    def instant(self, engine: Engine, expr: str) -> list[dict[str, str]]:
        """The labels of each series ``expr`` returns now."""
        ...

    def values(
        self, engine: Engine, expr: str, *, start: int, end: int, step_s: int = 60
    ) -> list[float | None]:
        """One value per step from ``start`` to ``end`` (epoch seconds, whole steps), read
        at the step's end; ``None`` where there is no sample.

        Raises ``ExternalServiceError`` when it can't be read, never returns a gap for that.
        """
        ...


class SeriesReader(Protocol):
    """ADR-0038: one Prometheus expression, every series it returns, step by step."""

    def series(
        self, expr: str, *, start: int, end: int, step_s: int
    ) -> list[tuple[dict[str, str], list[float | None]]]:
        """Each series' labels, and its value at the end of each step from ``start`` to
        ``end`` (epoch seconds); ``None`` where there is no sample.

        Raises ``ExternalServiceError`` when it can't be read.
        """
        ...


__all__ = ["MinuteReader", "SeriesReader", "SignalHistoryReader", "SignalQuery"]
