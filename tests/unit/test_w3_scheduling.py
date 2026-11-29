"""Unit tests for the W3 trigger and deterministic scheduling ports."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from irh.contracts.automation import AutomationSchedule
from irh.infrastructure.scheduling import APSchedulerTriggerAdapter, ScheduleTriggerError
from irh.ports.random import FixedRandomSource


def _schedule(**updates: object) -> AutomationSchedule:
    values: dict[str, object] = {
        "schedule_id": "schedule-1",
        "topic_id": "topic-1",
        "trigger_rule": "0 * * * *",
        "timezone": "UTC",
        "misfire_grace_seconds": 3600,
    }
    values.update(updates)
    return AutomationSchedule.model_validate(values)


def test_cron_fires_are_canonical_utc_and_timezone_aware() -> None:
    adapter = APSchedulerTriggerAdapter()

    utc_fires = adapter.fire_times(
        _schedule(misfire_grace_seconds=7200),
        after=None,
        through=datetime(2026, 9, 13, 10, 30, tzinfo=UTC),
    )
    assert [fire.isoformat() for fire in utc_fires] == [
        "2026-09-13T09:00:00+00:00",
        "2026-09-13T10:00:00+00:00",
    ]
    assert all(fire.tzinfo == UTC for fire in utc_fires)

    tokyo_fires = adapter.fire_times(
        _schedule(
            trigger_rule="0 9 * * *",
            timezone="Asia/Tokyo",
            misfire_grace_seconds=86_400,
        ),
        after=None,
        through=datetime(2026, 9, 13, 1, 0, tzinfo=UTC),
    )
    assert [fire.isoformat() for fire in tokyo_fires] == ["2026-09-13T00:00:00+00:00"]


def test_spring_forward_skips_nonexistent_local_wall_time() -> None:
    schedule = _schedule(
        schedule_id="spring",
        trigger_rule="0 2 * * *",
        timezone="America/New_York",
        misfire_grace_seconds=172_800,
    )

    fires = APSchedulerTriggerAdapter().fire_times(
        schedule,
        after=None,
        through=datetime(2026, 3, 9, 12, tzinfo=UTC),
    )

    assert [fire.isoformat() for fire in fires] == ["2026-03-09T06:00:00+00:00"]


def test_fall_back_preserves_both_distinct_utc_instants() -> None:
    schedule = _schedule(
        schedule_id="fall",
        trigger_rule="0 1 * * *",
        timezone="America/New_York",
        misfire_grace_seconds=172_800,
    )

    fires = APSchedulerTriggerAdapter().fire_times(
        schedule,
        after=None,
        through=datetime(2026, 11, 2, 8, tzinfo=UTC),
    )

    assert [fire.isoformat() for fire in fires] == [
        "2026-11-01T05:00:00+00:00",
        "2026-11-01T06:00:00+00:00",
        "2026-11-02T06:00:00+00:00",
    ]
    assert len(set(fires)) == len(fires)


def test_trigger_rejects_invalid_rule_and_wall_clock_rollback_is_empty() -> None:
    invalid = _schedule(schedule_id="invalid", trigger_rule="not a cron rule")
    with pytest.raises(ScheduleTriggerError, match="Invalid trigger rule"):
        APSchedulerTriggerAdapter().build_trigger(invalid)

    schedule = _schedule(schedule_id="rollback", misfire_grace_seconds=0)
    fires = APSchedulerTriggerAdapter().fire_times(
        schedule,
        after=datetime(2026, 9, 13, 10, tzinfo=UTC),
        through=datetime(2026, 9, 13, 9, tzinfo=UTC),
    )
    assert fires == []


def test_fire_time_limit_is_fail_closed() -> None:
    schedule = _schedule(misfire_grace_seconds=7200)
    with pytest.raises(ScheduleTriggerError, match="catch-up window limit"):
        APSchedulerTriggerAdapter().fire_times(
            schedule,
            after=None,
            through=datetime(2026, 9, 13, 10, 30, tzinfo=UTC),
            limit=1,
        )


def test_fixed_random_source_is_bounded_and_does_not_affect_identity() -> None:
    source = FixedRandomSource(0.25)
    assert source.uniform(0.0, 8.0) == 2.0
    assert FixedRandomSource(0.0).uniform(10.0, 20.0) == 10.0
    assert FixedRandomSource(1.0).uniform(10.0, 20.0) == 20.0
    with pytest.raises(ValueError, match="between 0 and 1"):
        FixedRandomSource(1.1)
