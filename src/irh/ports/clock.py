"""Clock port and implementations."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Protocol, runtime_checkable


@runtime_checkable
class Clock(Protocol):
    """Protocol for reading time, allowing deterministic clock control."""

    def now(self) -> datetime:
        """Return the current timezone-aware UTC datetime."""
        ...

    def now_iso(self) -> str:
        """Return current time formatted as ISO 8601 string."""
        ...


class SystemClock:
    """System real-time clock returning UTC timestamps."""

    def now(self) -> datetime:
        return datetime.now(UTC)

    def now_iso(self) -> str:
        return self.now().isoformat()


class SimulatedClock:
    """Deterministic simulated clock for fixtures and testing."""

    def __init__(self, current_time: datetime | str | None = None) -> None:
        if current_time is None:
            self._current = datetime(2026, 9, 1, 0, 0, 0, tzinfo=UTC)
        elif isinstance(current_time, str):
            dt = datetime.fromisoformat(current_time)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            self._current = dt
        else:
            if current_time.tzinfo is None:
                current_time = current_time.replace(tzinfo=UTC)
            self._current = current_time

    def now(self) -> datetime:
        return self._current

    def now_iso(self) -> str:
        return self._current.isoformat()

    def set_time(self, new_time: datetime | str) -> None:
        if isinstance(new_time, str):
            dt = datetime.fromisoformat(new_time)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            self._current = dt
        else:
            if new_time.tzinfo is None:
                new_time = new_time.replace(tzinfo=UTC)
            self._current = new_time

    def advance_by(self, delta: timedelta) -> datetime:
        self._current += delta
        return self._current

    def advance_days(self, days: int = 1) -> datetime:
        return self.advance_by(timedelta(days=days))
