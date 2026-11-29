"""APScheduler trigger adapter for the W3 in-process scheduler boundary.

APScheduler is deliberately used only to calculate/emit trigger callbacks.
The adapter never configures a job store: durable windows and queue state stay
in IRH's SQLite repository.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from importlib import import_module
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from irh.contracts.automation import AutomationSchedule


class ScheduleTriggerError(ValueError):
    """Raised when a persisted schedule cannot be represented safely."""


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ScheduleTriggerError("schedule time must include an explicit timezone")
    return value.astimezone(UTC).replace(microsecond=0)


class APSchedulerTriggerAdapter:
    """Build bounded APScheduler CronTriggers and return canonical UTC fires."""

    def build_trigger(self, schedule: AutomationSchedule) -> Any:
        """Build one stateless CronTrigger from the durable schedule contract."""
        try:
            timezone = ZoneInfo(schedule.timezone)
            cron_trigger_type = import_module("apscheduler.triggers.cron").CronTrigger
            return cron_trigger_type.from_crontab(
                schedule.trigger_rule,
                timezone=timezone,
            )
        except (
            TypeError,
            ValueError,
            ImportError,
            AttributeError,
            ZoneInfoNotFoundError,
        ) as exc:
            raise ScheduleTriggerError(
                f"Invalid trigger rule for schedule '{schedule.schedule_id}': {exc}"
            ) from exc

    @staticmethod
    def _is_valid_local_fire(candidate: datetime, timezone: ZoneInfo) -> bool:
        """Reject a CronTrigger wall time that falls in a spring-forward gap.

        APScheduler 3.x can represent a nonexistent local wall time with the
        pre-transition offset (for example, 02:00 EST on the New York spring
        transition).  Round-tripping through UTC makes that discrepancy
        observable.  Fall-back folds intentionally remain distinct because
        their UTC instants are different and therefore need separate durable
        windows.
        """
        round_tripped = candidate.astimezone(UTC).astimezone(timezone)
        wall_time = (
            candidate.year,
            candidate.month,
            candidate.day,
            candidate.hour,
            candidate.minute,
            candidate.second,
            candidate.microsecond,
        )
        return wall_time == (
            round_tripped.year,
            round_tripped.month,
            round_tripped.day,
            round_tripped.hour,
            round_tripped.minute,
            round_tripped.second,
            round_tripped.microsecond,
        )

    def iter_fire_times(
        self,
        schedule: AutomationSchedule,
        *,
        after: datetime | None,
        through: datetime,
        limit: int = 10_000,
    ) -> list[datetime]:
        """Return unique UTC fire times after ``after`` and through ``through``.

        A first evaluation has no durable previous fire time, so the schedule's
        misfire grace is the explicit bounded look-back.  Subsequent
        evaluations start strictly after the last window of the current policy
        version.  This keeps initial catch-up finite and makes wall-clock
        rollback harmless.
        """
        if limit < 1:
            raise ValueError("fire-time limit must be positive")
        through_utc = _as_utc(through)
        after_utc = _as_utc(after) if after is not None else None
        timezone = ZoneInfo(schedule.timezone)
        trigger = self.build_trigger(schedule)

        if after_utc is None:
            start_utc = through_utc - timedelta(seconds=schedule.misfire_grace_seconds)
            previous: Any = None
            cursor = start_utc.astimezone(timezone)
        else:
            previous = after_utc.astimezone(timezone)
            cursor = previous

        result: list[datetime] = []
        seen: set[datetime] = set()
        last_candidate_utc: datetime | None = None
        candidate_count = 0
        # A cron expression has at most a small number of nonexistent local
        # candidates around a DST gap.  Keep a separate bound so a malformed
        # or monkeypatched trigger cannot make the evaluation unbounded.
        candidate_limit = max(limit * 2, limit + 16)
        while candidate_count < candidate_limit:
            next_fire = trigger.get_next_fire_time(previous, cursor)
            if next_fire is None:
                break
            next_utc = _as_utc(next_fire)
            candidate_count += 1
            if last_candidate_utc is not None and next_utc <= last_candidate_utc:
                raise ScheduleTriggerError(
                    f"Schedule '{schedule.schedule_id}' trigger did not advance in UTC"
                )
            last_candidate_utc = next_utc
            previous = next_fire
            # APScheduler normally advances strictly.  The explicit fallback
            # also prevents a custom trigger/fold representation from looping.
            cursor = next_fire
            if next_utc > through_utc:
                break
            if not self._is_valid_local_fire(next_fire, timezone):
                # A nonexistent spring-forward wall time is not a real
                # occurrence.  Continue to the next CronTrigger candidate.
                continue
            if after_utc is None or next_utc > after_utc:
                if next_utc not in seen:
                    if len(result) >= limit:
                        raise ScheduleTriggerError(
                            f"Schedule '{schedule.schedule_id}' exceeded the catch-up window limit"
                        )
                    seen.add(next_utc)
                    result.append(next_utc)

        if candidate_count >= candidate_limit:
            raise ScheduleTriggerError(
                f"Schedule '{schedule.schedule_id}' exceeded the catch-up evaluation limit"
            )
        return result

    def fire_times(
        self,
        schedule: AutomationSchedule,
        *,
        after: datetime | None,
        through: datetime,
        limit: int = 10_000,
    ) -> list[datetime]:
        """Compatibility alias used by the application service and tests."""
        return self.iter_fire_times(schedule, after=after, through=through, limit=limit)
