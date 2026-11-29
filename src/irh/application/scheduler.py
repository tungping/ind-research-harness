"""W3 scheduler, durable queue and lease application service."""

from __future__ import annotations

import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from threading import Event
from typing import TYPE_CHECKING, Any

from irh.application.automation_worker import WindowExecutionGateRejected
from irh.contracts.automation import (
    AutomationSchedule,
    CoalescePolicy,
    FetchTask,
    FetchTaskState,
    RecoveryPolicy,
    ScheduledWindow,
    ScheduleStatus,
    TriggerSource,
)
from irh.domain.common import IdFactory, WorkspaceMode
from irh.infrastructure.persistence.automation_repository import (
    SqlAlchemyAutomationRepository,
)
from irh.infrastructure.retrieval.http import canonicalize_url
from irh.infrastructure.scheduling import APSchedulerTriggerAdapter, ScheduleTriggerError
from irh.ports.automation import AutomationNotFoundError
from irh.ports.clock import Clock, SystemClock
from irh.ports.random import RandomSource, SystemRandomSource

if TYPE_CHECKING:
    from irh.application.automation_worker import AutomationWorker


class SchedulerServiceError(Exception):
    """Base error for deterministic scheduler and queue operations."""


def _utc_datetime(value: datetime | str) -> datetime:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise SchedulerServiceError("tick time must be a valid ISO-8601 value") from exc
    if value.tzinfo is None or value.utcoffset() is None:
        raise SchedulerServiceError("tick time must include an explicit timezone")
    return value.astimezone(UTC).replace(microsecond=0)


@dataclass(frozen=True)
class TickResult:
    """Stable result for one schedule evaluation."""

    schedule_id: str
    status: str
    evaluated_at: str
    due_window_count: int
    coalesced_window_count: int
    created_window_count: int
    windows: tuple[ScheduledWindow, ...] = ()
    tasks: tuple[FetchTask, ...] = ()

    def model_dump(self) -> dict[str, object]:
        return {
            "schedule_id": self.schedule_id,
            "status": self.status,
            "evaluated_at": self.evaluated_at,
            "due_window_count": self.due_window_count,
            "coalesced_window_count": self.coalesced_window_count,
            "created_window_count": self.created_window_count,
            "windows": [window.model_dump(mode="json") for window in self.windows],
            "tasks": [task.model_dump(mode="json") for task in self.tasks],
        }


@dataclass(frozen=True)
class ServeResult:
    """Summary returned after a controlled daemon stop."""

    owner: str
    stopped: bool
    released_lease_count: int
    tick_count: int
    worker_run_count: int = 0
    stop_reason: str = "requested"

    def model_dump(self) -> dict[str, object]:
        return {
            "owner": self.owner,
            "stopped": self.stopped,
            "released_lease_count": self.released_lease_count,
            "tick_count": self.tick_count,
            "worker_run_count": self.worker_run_count,
            "stop_reason": self.stop_reason,
        }


class AutomationSchedulerService:
    """Application-owned W3 scheduler and queue/lease facade.

    All durable effects are delegated to the repository.  APScheduler is only
    constructed by ``serve`` and never receives a persistent job store.
    """

    def __init__(
        self,
        repository: SqlAlchemyAutomationRepository,
        *,
        clock: Clock | None = None,
        random_source: RandomSource | None = None,
        trigger_adapter: APSchedulerTriggerAdapter | None = None,
        max_catch_up_windows: int = 10_000,
        recovery_policy: RecoveryPolicy | None = None,
    ) -> None:
        if max_catch_up_windows < 1:
            raise ValueError("max_catch_up_windows must be positive")
        self.repository = repository
        self.clock = clock or SystemClock()
        self.random_source = random_source or SystemRandomSource()
        self.trigger_adapter = trigger_adapter or APSchedulerTriggerAdapter()
        self.max_catch_up_windows = max_catch_up_windows
        self.recovery_policy = recovery_policy or RecoveryPolicy()

    def validate_schedule(self, schedule: AutomationSchedule) -> AutomationSchedule:
        """Validate the trigger before a schedule mutation is persisted."""
        schedule = AutomationSchedule.model_validate(schedule)
        self.trigger_adapter.build_trigger(schedule)
        return schedule

    def tick(
        self,
        *,
        at: datetime | str | None = None,
        schedule_id: str | None = None,
    ) -> list[TickResult]:
        """Evaluate due schedules and atomically materialize windows and tasks."""
        evaluated_at = _utc_datetime(at if at is not None else self.clock.now())
        if schedule_id is None:
            schedules = self.repository.list_schedules(active_only=True)
        else:
            schedule = self.repository.get_schedule(schedule_id)
            if schedule is None:
                raise AutomationNotFoundError(f"Schedule '{schedule_id}' does not exist")
            schedules = [schedule]
        return [self._tick_schedule(schedule, evaluated_at) for schedule in schedules]

    def _tick_schedule(self, schedule: AutomationSchedule, evaluated_at: datetime) -> TickResult:
        evaluated_iso = evaluated_at.isoformat(timespec="seconds")
        if schedule.status is ScheduleStatus.PAUSED:
            return TickResult(schedule.schedule_id, "paused", evaluated_iso, 0, 0, 0)

        schedule = self.validate_schedule(schedule)
        policy_version = str(schedule.version)
        prior_windows = [
            window
            for window in self.repository.list_windows(schedule_id=schedule.schedule_id)
            if window.policy_version == policy_version
        ]
        last_scheduled = max((window.scheduled_for_utc for window in prior_windows), default=None)
        after = _utc_datetime(last_scheduled) if last_scheduled is not None else None
        try:
            due_times = self.trigger_adapter.fire_times(
                schedule,
                after=after,
                through=evaluated_at,
                limit=self.max_catch_up_windows,
            )
        except ScheduleTriggerError as exc:
            raise SchedulerServiceError(str(exc)) from exc
        if not due_times:
            return TickResult(schedule.schedule_id, "no_due_window", evaluated_iso, 0, 0, 0)

        if schedule.coalesce_policy is CoalescePolicy.LATEST:
            selected_times = due_times[-1:]
            coalesced_count = len(due_times) - 1
        else:
            selected_times = due_times
            coalesced_count = 0

        sources = self.repository.list_sources(enabled_only=True)
        results: list[ScheduledWindow] = []
        tasks: list[FetchTask] = []
        created_count = 0
        for scheduled_for in selected_times:
            scheduled_iso = scheduled_for.isoformat(timespec="seconds")
            trigger_source = (
                TriggerSource.CATCH_UP
                if coalesced_count > 0 or len(due_times) > 1
                else TriggerSource.SCHEDULE
            )
            window_id = IdFactory.make_id(
                WorkspaceMode.FIXTURE,
                seed=f"w3-window:{schedule.schedule_id}:{scheduled_iso}:{policy_version}",
            )
            window_tasks = [
                self._task_for_source(
                    source_id=source.source_id, source_url=source.seed_url, window_id=window_id
                )
                for source in sources
            ]
            window = ScheduledWindow(
                window_id=window_id,
                schedule_id=schedule.schedule_id,
                scheduled_for_utc=scheduled_iso,
                trigger_source=trigger_source,
                coverage={
                    "planned_window_count": len(due_times),
                    "coalesced_window_count": coalesced_count,
                    "source_count": len(sources),
                    "task_count": len(window_tasks),
                },
                idempotency_key=(
                    f"w3-window:{schedule.schedule_id}:{scheduled_iso}:{policy_version}"
                ),
                policy_version=policy_version,
            )
            stored_window, stored_tasks, created = self.repository.ensure_window_with_tasks(
                window, window_tasks
            )
            results.append(stored_window)
            tasks.extend(stored_tasks)
            created_count += int(created)

        return TickResult(
            schedule_id=schedule.schedule_id,
            status="created" if created_count else "idempotent",
            evaluated_at=evaluated_iso,
            due_window_count=len(due_times),
            coalesced_window_count=coalesced_count,
            created_window_count=created_count,
            windows=tuple(results),
            tasks=tuple(tasks),
        )

    @staticmethod
    def _task_for_source(*, source_id: str, source_url: str, window_id: str) -> FetchTask:
        try:
            canonical_url = canonicalize_url(source_url)
        except Exception as exc:
            raise SchedulerServiceError(
                f"Source '{source_id}' has an invalid seed URL for queueing: {exc}"
            ) from exc
        task_id = IdFactory.make_id(
            WorkspaceMode.FIXTURE,
            seed=f"w3-task:{window_id}:{source_id}:{canonical_url}",
        )
        return FetchTask(
            task_id=task_id,
            source_id=source_id,
            window_id=window_id,
            url=source_url,
            canonical_url=canonical_url,
        )

    def claim_tasks(
        self,
        *,
        owner: str,
        lease_seconds: int = 300,
        limit: int = 1,
        now: datetime | str | None = None,
    ) -> list[FetchTask]:
        timestamp = _utc_datetime(now if now is not None else self.clock.now()).isoformat(
            timespec="seconds"
        )
        return self.repository.claim_fetch_tasks(
            owner=owner,
            now=timestamp,
            lease_seconds=lease_seconds,
            limit=limit,
            max_attempts=self.recovery_policy.max_attempts_per_task,
        )

    def renew_task(
        self,
        task_id: str,
        *,
        owner: str,
        lease_version: int,
        lease_until: datetime | str,
    ) -> FetchTask:
        now = _utc_datetime(self.clock.now()).isoformat(timespec="seconds")
        return self.repository.renew_fetch_task(
            task_id,
            owner=owner,
            lease_version=lease_version,
            now=now,
            lease_until=_utc_datetime(lease_until).isoformat(timespec="seconds"),
        )

    def complete_task(
        self,
        task_id: str,
        *,
        owner: str,
        lease_version: int,
        state: FetchTaskState = FetchTaskState.COMPLETED,
    ) -> FetchTask:
        now = _utc_datetime(self.clock.now()).isoformat(timespec="seconds")
        return self.repository.complete_fetch_task(
            task_id,
            owner=owner,
            lease_version=lease_version,
            now=now,
            state=state.value,
        )

    def release_owner(self, owner: str) -> int:
        return self.repository.release_fetch_tasks(owner=owner)

    def status(self) -> dict[str, object]:
        return self.repository.automation_status(now=self.clock.now().isoformat(timespec="seconds"))

    def serve(
        self,
        *,
        owner: str | None = None,
        stop_event: Event | None = None,
        poll_interval_seconds: float = 0.5,
        jitter_seconds: float = 0.0,
        scheduler_factory: Callable[..., Any] | None = None,
        worker: AutomationWorker | None = None,
        worker_limit: int = 10,
        runtime_observation_sink: Callable[..., None] | None = None,
        reject_catch_up_windows: bool = False,
        expected_window_schedule_id: str | None = None,
        expected_window_utc: Sequence[str] | None = None,
        window_start_deadline_seconds: int = 600,
        measurement_end_utc: datetime | str | None = None,
    ) -> ServeResult:
        """Run a foreground APScheduler loop until ``stop_event`` is set.

        When a worker is supplied, the foreground loop also consumes durable
        queue tasks through that production worker.  Without one this remains
        a scheduler-only compatibility path for callers that provide their own
        queue consumer.
        """
        if poll_interval_seconds < 0 or jitter_seconds < 0:
            raise ValueError("poll interval and jitter must be non-negative")
        if worker_limit < 1:
            raise ValueError("worker_limit must be positive")
        if window_start_deadline_seconds < 1:
            raise ValueError("window start deadline must be positive")
        expected_times = tuple(expected_window_utc or ())
        if bool(expected_times) != bool(expected_window_schedule_id):
            raise ValueError("expected window schedule and UTC instants must be supplied together")
        measurement_end = (
            _utc_datetime(measurement_end_utc) if measurement_end_utc is not None else None
        )
        if measurement_end is not None and measurement_end <= self.clock.now().astimezone(UTC):
            raise ValueError("measurement end must be in the future when serve starts")
        effective_owner = owner or f"irh-automation-{os.getpid()}"
        if not effective_owner.strip():
            raise ValueError("automation owner must not be empty")
        stop_event = stop_event or Event()
        factory = scheduler_factory or self._default_scheduler_factory
        scheduler = factory(timezone=UTC)
        tick_count = 0
        worker_run_count = 0
        stop_reason = "requested"

        def request_stop(reason: str) -> None:
            nonlocal stop_reason
            if stop_reason == "requested":
                stop_reason = reason
            stop_event.set()

        def observe(event: str, **fields: object) -> None:
            if runtime_observation_sink is not None:
                runtime_observation_sink(event, **fields)

        observe("serve_entered", owner=effective_owner)

        def run_schedule(schedule_id: str) -> None:
            nonlocal tick_count, worker_run_count
            observe("scheduler_callback_entry", schedule_id=schedule_id)
            try:
                if measurement_end is not None and self.clock.now().astimezone(UTC) >= measurement_end:
                    observe(
                        "measurement_end_reached",
                        measurement_end_utc=measurement_end.isoformat(timespec="seconds"),
                        source="scheduler_callback",
                    )
                    request_stop("measurement_end")
                    return
                results = self.tick(schedule_id=schedule_id)
                tick_count += 1
                for result in results:
                    observe(
                        "window_persistence_result",
                        schedule_id=result.schedule_id,
                        status=result.status,
                        due_window_count=result.due_window_count,
                        coalesced_window_count=result.coalesced_window_count,
                        created_window_count=result.created_window_count,
                        window_ids=[window.window_id for window in result.windows],
                        scheduled_for_utc=[
                            window.scheduled_for_utc for window in result.windows
                        ],
                    )
                    catch_up_windows = [
                        window.window_id
                        for window in result.windows
                        if window.trigger_source is TriggerSource.CATCH_UP
                    ]
                    if reject_catch_up_windows and catch_up_windows:
                        observe(
                            "catch_up_window_rejected_before_worker",
                            schedule_id=result.schedule_id,
                            window_ids=catch_up_windows,
                        )
                        request_stop("window_gate_rejected")
                        return
                if worker is not None:
                    try:
                        worker.run_once(limit=worker_limit)
                    except WindowExecutionGateRejected as exc:
                        if not reject_catch_up_windows:
                            raise
                        observe(
                            "window_execution_gate_rejected",
                            schedule_id=schedule_id,
                            error_message=str(exc)[:512],
                        )
                        request_stop("window_gate_rejected")
                        return
                    worker_run_count += 1
            except WindowExecutionGateRejected as exc:
                if not reject_catch_up_windows:
                    raise
                observe(
                    "window_execution_gate_rejected",
                    schedule_id=schedule_id,
                    error_message=str(exc)[:512],
                )
                request_stop("window_gate_rejected")
                return
            except BaseException as exc:
                observe(
                    "scheduler_callback_exception",
                    schedule_id=schedule_id,
                    error_type=type(exc).__name__,
                    error_message=str(exc)[:512],
                )
                if worker is not None:
                    request_stop("scheduler_callback_failed")
                    return
                raise
            finally:
                observe("scheduler_callback_exit", schedule_id=schedule_id)

        def check_expected_window_deadlines() -> None:
            if expected_window_schedule_id is None:
                return
            now = self.clock.now().astimezone(UTC)
            existing = self.repository.list_windows(schedule_id=expected_window_schedule_id)
            for scheduled_iso in expected_times:
                scheduled_at = _utc_datetime(scheduled_iso)
                if now <= scheduled_at + timedelta(seconds=window_start_deadline_seconds):
                    continue
                matched = [
                    window
                    for window in existing
                    if window.scheduled_for_utc == scheduled_at.isoformat(timespec="seconds")
                ]
                if matched and matched[0].trigger_source is TriggerSource.SCHEDULE:
                    continue
                observe(
                    "expected_window_deadline_missed",
                    schedule_id=expected_window_schedule_id,
                    scheduled_for_utc=scheduled_at.isoformat(timespec="seconds"),
                    matched_window_ids=[window.window_id for window in matched],
                )
                request_stop("window_deadline_missed")
                return

        try:
            for schedule in self.repository.list_schedules(active_only=True):
                trigger = self.trigger_adapter.build_trigger(schedule)
                grace = schedule.misfire_grace_seconds or None
                scheduler.add_job(
                    run_schedule,
                    trigger=trigger,
                    args=[schedule.schedule_id],
                    id=f"irh-schedule:{schedule.schedule_id}",
                    replace_existing=True,
                    coalesce=schedule.coalesce_policy is CoalescePolicy.LATEST,
                    max_instances=1,
                    misfire_grace_time=grace,
                )
                observe(
                    "scheduler_job_registered",
                    schedule_id=schedule.schedule_id,
                    trigger_rule=schedule.trigger_rule,
                    timezone=schedule.timezone,
                    misfire_grace_seconds=schedule.misfire_grace_seconds,
                )
            scheduler.start()
            next_run_times: dict[str, str | None] = {}
            get_job = getattr(scheduler, "get_job", None)
            for schedule in self.repository.list_schedules(active_only=True):
                job = (
                    get_job(f"irh-schedule:{schedule.schedule_id}")
                    if callable(get_job)
                    else None
                )
                next_run_times[schedule.schedule_id] = (
                    str(job.next_run_time) if job is not None else None
                )
            observe(
                "scheduler_ready",
                active_schedule_count=len(next_run_times),
                next_run_times=next_run_times,
                measurement_end_utc=(
                    measurement_end.isoformat(timespec="seconds")
                    if measurement_end is not None
                    else None
                ),
            )
            observe(
                "main_loop_ready",
                poll_interval_seconds=poll_interval_seconds,
                jitter_seconds=jitter_seconds,
            )
            while not stop_event.is_set():
                if measurement_end is not None:
                    now = self.clock.now().astimezone(UTC)
                    if now >= measurement_end:
                        observe(
                            "measurement_end_reached",
                            measurement_end_utc=measurement_end.isoformat(timespec="seconds"),
                        )
                        request_stop("measurement_end")
                        break
                check_expected_window_deadlines()
                if stop_event.is_set():
                    break
                if worker is not None:
                    try:
                        worker.run_once(limit=worker_limit)
                    except WindowExecutionGateRejected as exc:
                        if not reject_catch_up_windows:
                            raise
                        observe(
                            "window_execution_gate_rejected",
                            schedule_id=expected_window_schedule_id,
                            error_message=str(exc)[:512],
                        )
                        request_stop("window_gate_rejected")
                        break
                    except BaseException as exc:
                        observe(
                            "worker_exception_stop",
                            error_type=type(exc).__name__,
                            error_message=str(exc)[:512],
                        )
                        request_stop("worker_failed")
                        break
                    worker_run_count += 1
                wait_seconds = poll_interval_seconds
                if jitter_seconds:
                    wait_seconds += self.random_source.uniform(0.0, jitter_seconds)
                if measurement_end is not None:
                    remaining_seconds = (
                        measurement_end - self.clock.now().astimezone(UTC)
                    ).total_seconds()
                    wait_seconds = min(wait_seconds, max(0.0, remaining_seconds))
                stop_event.wait(wait_seconds)
        finally:
            observe("main_loop_exit", stop_requested=stop_event.is_set())
            try:
                scheduler.shutdown(wait=False)
            finally:
                observe("scheduler_shutdown", released_owner=effective_owner)
                released = self.release_owner(effective_owner)
        return ServeResult(
            owner=effective_owner,
            stopped=stop_event.is_set(),
            released_lease_count=released,
            tick_count=tick_count,
            worker_run_count=worker_run_count,
            stop_reason=stop_reason,
        )

    @staticmethod
    def _default_scheduler_factory(**kwargs: Any) -> Any:
        scheduler_type = __import__(
            "apscheduler.schedulers.background", fromlist=["BackgroundScheduler"]
        ).BackgroundScheduler
        return scheduler_type(job_defaults={"max_instances": 1}, **kwargs)


# Name used by callers that describe the long-running path as a runtime.
AutomationRuntimeService = AutomationSchedulerService
