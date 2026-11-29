"""Unit tests for Clock implementations."""

from datetime import UTC, timedelta

from irh.ports.clock import SimulatedClock, SystemClock


def test_system_clock_returns_utc() -> None:
    clock = SystemClock()
    now = clock.now()
    assert now.tzinfo is not None
    assert now.tzinfo == UTC
    iso = clock.now_iso()
    assert "+00:00" in iso or iso.endswith("Z")


def test_simulated_clock_advance() -> None:
    clock = SimulatedClock("2026-09-01T08:00:00+00:00")
    assert clock.now_iso() == "2026-09-01T08:00:00+00:00"

    clock.advance_days(2)
    assert clock.now_iso() == "2026-09-03T08:00:00+00:00"

    clock.advance_by(timedelta(hours=4))
    assert clock.now_iso() == "2026-09-03T12:00:00+00:00"


def test_simulated_clock_set_time() -> None:
    clock = SimulatedClock()
    clock.set_time("2026-10-15T12:00:00+00:00")
    assert clock.now().month == 10
    assert clock.now().day == 15
