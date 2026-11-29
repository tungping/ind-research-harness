"""Integration coverage for the W3 scheduler, durable queue and leases."""

from __future__ import annotations

import json
import os
import selectors
import signal
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from multiprocessing import get_context
from pathlib import Path
from threading import Barrier, Event
from typing import Any, cast

import pytest

from irh.application.automation_worker import WindowExecutionGateRejected
from irh.application.scheduler import AutomationSchedulerService
from irh.application.workspace import init_workspace
from irh.contracts.automation import (
    AutomationSchedule,
    CoalescePolicy,
    FetchTask,
    ScheduledWindow,
    ScheduleStatus,
    SourceDefinition,
    SourceType,
    WindowStatus,
)
from irh.infrastructure.persistence.automation_repository import (
    SqlAlchemyAutomationRepository,
)
from irh.ports.automation import AutomationConflictError, AutomationNotFoundError
from irh.ports.clock import SimulatedClock


def _source(source_id: str) -> SourceDefinition:
    return SourceDefinition(
        source_id=source_id,
        source_type=SourceType.RSS,
        seed_url=f"https://{source_id}.example.com/feed",
        allowed_hosts=[f"{source_id}.example.com"],
        schedule="manual",
    )


def _schedule(
    *,
    schedule_id: str = "schedule-1",
    coalesce_policy: CoalescePolicy = CoalescePolicy.LATEST,
    misfire_grace_seconds: int = 3600,
    status: ScheduleStatus = ScheduleStatus.ACTIVE,
    version: int = 1,
    timezone: str = "UTC",
    trigger_rule: str = "0 * * * *",
) -> AutomationSchedule:
    return AutomationSchedule(
        schedule_id=schedule_id,
        topic_id="topic-1",
        trigger_rule=trigger_rule,
        timezone=timezone,
        coalesce_policy=coalesce_policy,
        misfire_grace_seconds=misfire_grace_seconds,
        status=status,
        version=version,
    )


def _task(task_id: str, source_id: str, window_id: str) -> FetchTask:
    url = f"https://{source_id}.example.com/feed"
    return FetchTask(
        task_id=task_id,
        source_id=source_id,
        window_id=window_id,
        url=url,
        canonical_url=url,
    )


def _window(window_id: str, schedule_id: str = "schedule-1") -> ScheduledWindow:
    return ScheduledWindow(
        window_id=window_id,
        schedule_id=schedule_id,
        scheduled_for_utc="2026-09-13T10:00:00+00:00",
        idempotency_key=f"{window_id}-key",
        policy_version="1",
    )


def _workspace_with_sources(
    path: Path,
    *,
    source_ids: tuple[str, ...] = ("source-1",),
    schedule: AutomationSchedule | None = None,
) -> tuple[SqlAlchemyAutomationRepository, AutomationSchedule]:
    init_workspace(path)
    repository = SqlAlchemyAutomationRepository(path)
    for source_id in source_ids:
        repository.create_source(_source(source_id))
    stored_schedule = repository.create_schedule(schedule or _schedule())
    return repository, stored_schedule


def _tick_in_child(workspace: str, barrier: Any) -> None:
    """Run the same application tick in a separate OS process."""
    repository = SqlAlchemyAutomationRepository(Path(workspace))
    try:
        barrier.wait(timeout=10)
        AutomationSchedulerService(repository).tick(at="2026-09-13T10:30:00+00:00")
    finally:
        repository.close()


def test_repeated_tick_is_deterministic_and_creates_one_window_per_fire(
    tmp_path: Path,
) -> None:
    repository, _ = _workspace_with_sources(tmp_path / "workspace")
    clock = SimulatedClock("2026-09-13T10:30:00+00:00")
    service = AutomationSchedulerService(repository, clock=clock)

    try:
        first = service.tick()
        second = service.tick(at="2026-09-13T10:30:00+00:00")

        assert first[0].status == "created"
        assert first[0].due_window_count == 1
        assert first[0].created_window_count == 1
        assert second[0].status == "no_due_window"
        assert second[0].created_window_count == 0
        assert len(repository.list_windows()) == 1
        assert len(repository.list_fetch_tasks()) == 1
        assert first[0].windows[0].window_id == first[0].tasks[0].window_id
    finally:
        repository.close()


def test_latest_coalesce_records_catch_up_count_and_none_preserves_each_window(
    tmp_path: Path,
) -> None:
    latest_repository, _ = _workspace_with_sources(
        tmp_path / "latest",
        schedule=_schedule(misfire_grace_seconds=10_800),
    )
    latest_clock = SimulatedClock("2026-09-13T10:30:00+00:00")
    latest_service = AutomationSchedulerService(latest_repository, clock=latest_clock)

    try:
        first = latest_service.tick()
        assert first[0].due_window_count == 3
        assert first[0].coalesced_window_count == 2
        assert first[0].created_window_count == 1
        assert first[0].windows[0].trigger_source.value == "catch_up"
        assert first[0].windows[0].coverage == {
            "planned_window_count": 3,
            "coalesced_window_count": 2,
            "source_count": 1,
            "task_count": 1,
        }

        latest_clock.set_time("2026-09-13T13:30:00+00:00")
        resumed = latest_service.tick()
        assert resumed[0].due_window_count == 3
        assert resumed[0].coalesced_window_count == 2
        assert resumed[0].created_window_count == 1
        assert len(latest_repository.list_windows()) == 2
    finally:
        latest_repository.close()

    none_repository, _ = _workspace_with_sources(
        tmp_path / "none",
        schedule=_schedule(
            schedule_id="schedule-none",
            coalesce_policy=CoalescePolicy.NONE,
            misfire_grace_seconds=10_800,
        ),
    )
    none_service = AutomationSchedulerService(
        none_repository,
        clock=SimulatedClock("2026-09-13T10:30:00+00:00"),
    )
    try:
        result = none_service.tick()
        assert result[0].due_window_count == 3
        assert result[0].coalesced_window_count == 0
        assert result[0].created_window_count == 3
        assert len(result[0].windows) == 3
        assert len(none_repository.list_windows(schedule_id="schedule-none")) == 3
        assert len(none_repository.list_fetch_tasks()) == 3
    finally:
        none_repository.close()


def test_paused_schedule_and_wall_clock_rollback_do_not_create_new_windows(
    tmp_path: Path,
) -> None:
    rollback_repository, _ = _workspace_with_sources(
        tmp_path / "rollback",
        schedule=_schedule(misfire_grace_seconds=7200),
    )
    clock = SimulatedClock("2026-09-13T10:30:00+00:00")
    service = AutomationSchedulerService(rollback_repository, clock=clock)
    try:
        assert service.tick()[0].created_window_count == 1
        clock.set_time("2026-09-13T09:30:00+00:00")
        rolled_back = service.tick()
        assert rolled_back[0].status == "no_due_window"
        assert len(rollback_repository.list_windows()) == 1
    finally:
        rollback_repository.close()

    paused_repository, _ = _workspace_with_sources(
        tmp_path / "paused",
        schedule=_schedule(status=ScheduleStatus.PAUSED),
    )
    try:
        paused = AutomationSchedulerService(paused_repository).tick(
            at="2026-09-13T10:00:00+00:00",
            schedule_id="schedule-1",
        )
        assert paused[0].status == "paused"
        assert paused_repository.list_windows() == []
    finally:
        paused_repository.close()


def test_window_and_initial_tasks_are_one_atomic_idempotent_operation(
    tmp_path: Path,
) -> None:
    repository, _ = _workspace_with_sources(
        tmp_path / "workspace", source_ids=("source-1", "source-2")
    )
    window = _window("atomic-window")
    first_task = _task("atomic-task-1", "source-1", window.window_id)
    second_task = _task("atomic-task-2", "source-2", window.window_id)
    try:
        stored, stored_tasks, created = repository.ensure_window_with_tasks(window, [first_task])
        assert created is True
        assert stored == window
        assert stored_tasks == [first_task]

        retried, retried_tasks, retried_created = repository.ensure_window_with_tasks(
            window, [first_task, second_task]
        )
        assert retried == window
        assert retried_created is False
        assert retried_tasks == [first_task, second_task]
        assert len(repository.list_fetch_tasks(window_id=window.window_id)) == 2

        bad_window = _window("atomic-window-fail")
        valid_task = _task("atomic-task-valid", "source-1", bad_window.window_id)
        missing_task = _task("atomic-task-missing", "missing-source", bad_window.window_id)
        with pytest.raises(AutomationNotFoundError, match="missing-source"):
            repository.ensure_window_with_tasks(bad_window, [valid_task, missing_task])
        assert repository.get_window(bad_window.window_id) is None
        assert repository.get_fetch_task(valid_task.task_id) is None
        assert repository.get_fetch_task(missing_task.task_id) is None

        duplicate_source_task = _task("atomic-task-duplicate-source", "source-1", window.window_id)
        with pytest.raises(AutomationConflictError, match="at most one initial task per source"):
            repository.ensure_window_with_tasks(window, [first_task, duplicate_source_task])
    finally:
        repository.close()


def test_same_window_and_tasks_have_one_concurrent_creator(tmp_path: Path) -> None:
    setup_repository, _ = _workspace_with_sources(tmp_path / "workspace")
    window = _window("concurrent-window")
    task = _task("concurrent-task", "source-1", window.window_id)
    setup_repository.close()
    barrier = Barrier(2)

    def ensure_from_connection(_: int) -> bool:
        repository = SqlAlchemyAutomationRepository(tmp_path / "workspace")
        try:
            barrier.wait(timeout=10)
            return repository.ensure_window_with_tasks(window, [task])[2]
        finally:
            repository.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(ensure_from_connection, (1, 2)))

    assert sorted(outcomes) == [False, True]
    final_repository = SqlAlchemyAutomationRepository(tmp_path / "workspace")
    try:
        assert len(final_repository.list_windows()) == 1
        assert len(final_repository.list_fetch_tasks()) == 1
    finally:
        final_repository.close()


def test_two_os_processes_materialize_one_durable_window(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    repository, _ = _workspace_with_sources(workspace)
    repository.close()
    context = get_context("fork")
    barrier = context.Barrier(2)
    processes = [
        context.Process(target=_tick_in_child, args=(str(workspace), barrier)) for _ in range(2)
    ]
    for process in processes:
        process.start()
    for process in processes:
        process.join(timeout=15)
        assert process.exitcode == 0

    final_repository = SqlAlchemyAutomationRepository(workspace)
    try:
        assert len(final_repository.list_windows()) == 1
        assert len(final_repository.list_fetch_tasks()) == 1
    finally:
        final_repository.close()


def test_window_lifecycle_uses_status_cas_and_is_retry_safe(tmp_path: Path) -> None:
    repository, _ = _workspace_with_sources(tmp_path / "workspace")
    window = _window("lifecycle-window")
    repository.create_window(window)
    try:
        running = repository.start_window(window.window_id, started_at="2026-09-13T10:01:00+00:00")
        assert running.status is WindowStatus.RUNNING
        assert (
            repository.start_window(window.window_id, started_at="2026-09-13T10:01:00+00:00")
            == running
        )
        with pytest.raises(AutomationConflictError, match="status CAS"):
            repository.start_window(window.window_id, started_at="2026-09-13T10:02:00+00:00")

        completed = repository.finish_window(
            window.window_id,
            status="completed",
            ended_at="2026-09-13T10:03:00+00:00",
            coverage={"success_count": 1},
        )
        assert completed.status is WindowStatus.COMPLETED
        assert (
            repository.finish_window(
                window.window_id,
                status="completed",
                ended_at="2026-09-13T10:03:00+00:00",
                coverage={"success_count": 1},
            )
            == completed
        )
        with pytest.raises(AutomationConflictError, match="status CAS"):
            repository.finish_window(
                window.window_id,
                status="failed",
                ended_at="2026-09-13T10:04:00+00:00",
                coverage={"success_count": 0},
            )
    finally:
        repository.close()


def test_queue_claim_competes_atomically_and_rejects_stale_owner_or_version(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    repository, _ = _workspace_with_sources(workspace)
    window = _window("lease-window")
    repository.create_window(window)
    repository.create_fetch_task(_task("lease-task", "source-1", window.window_id))
    repository.close()

    barrier = Barrier(2)

    def claim(owner: str) -> list[FetchTask]:
        connection = SqlAlchemyAutomationRepository(workspace)
        try:
            barrier.wait(timeout=10)
            return connection.claim_fetch_tasks(
                owner=owner,
                now="2026-09-13T10:00:00+00:00",
                lease_seconds=60,
                limit=1,
            )
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(claim, ("owner-a", "owner-b")))
    winners = [tasks[0] for tasks in results if tasks]
    losers = [tasks for tasks in results if not tasks]
    assert len(winners) == 1
    assert len(losers) == 1
    claimed = winners[0]
    assert claimed.lease_version == 1
    assert claimed.attempt_count == 1

    owner_a = SqlAlchemyAutomationRepository(workspace)
    owner_b = SqlAlchemyAutomationRepository(workspace)
    try:
        with pytest.raises(AutomationConflictError, match="lease CAS"):
            owner_a.renew_fetch_task(
                claimed.task_id,
                owner="wrong-owner",
                lease_version=claimed.lease_version,
                now="2026-09-13T10:00:00+00:00",
                lease_until="2026-09-13T10:05:00+00:00",
            )
        with pytest.raises(AutomationConflictError, match="completion CAS"):
            owner_b.complete_fetch_task(
                claimed.task_id,
                owner="owner-b" if claimed.lease_owner == "owner-a" else "owner-a",
                lease_version=claimed.lease_version,
                now="2026-09-13T10:00:00+00:00",
            )

        assert owner_a.reclaim_expired_leases(now="2026-09-13T10:02:00+00:00") == 1
        reclaimed = owner_b.claim_fetch_tasks(
            owner="owner-b",
            now="2026-09-13T10:02:00+00:00",
            lease_seconds=60,
            limit=1,
        )[0]
        assert reclaimed.lease_version == 2
        assert reclaimed.attempt_count == 2
        with pytest.raises(AutomationConflictError, match="completion CAS"):
            owner_a.complete_fetch_task(
                reclaimed.task_id,
                owner="owner-a",
                lease_version=1,
                now="2026-09-13T10:02:00+00:00",
            )
        renewed = owner_b.renew_fetch_task(
            reclaimed.task_id,
            owner="owner-b",
            lease_version=reclaimed.lease_version,
            now="2026-09-13T10:02:00+00:00",
            lease_until="2026-09-13T10:05:00+00:00",
        )
        assert renewed.lease_until == "2026-09-13T10:05:00+00:00"
        completed = owner_b.complete_fetch_task(
            reclaimed.task_id,
            owner="owner-b",
            lease_version=reclaimed.lease_version,
            now="2026-09-13T10:02:00+00:00",
        )
        assert completed.state.value == "completed"
        with pytest.raises(AutomationConflictError, match="completion CAS"):
            owner_b.complete_fetch_task(
                reclaimed.task_id,
                owner="owner-b",
                lease_version=reclaimed.lease_version,
                now="2026-09-13T10:02:00+00:00",
            )
    finally:
        owner_a.close()
        owner_b.close()


def test_lease_renewal_requires_live_lease_and_strictly_later_expiry(
    tmp_path: Path,
) -> None:
    repository, _ = _workspace_with_sources(tmp_path / "workspace")
    window = _window("renew-window")
    repository.create_window(window)
    repository.create_fetch_task(_task("renew-task", "source-1", window.window_id))
    claimed = repository.claim_fetch_tasks(
        owner="owner-a",
        now="2026-09-13T10:00:00+00:00",
        lease_seconds=60,
        limit=1,
    )[0]

    def assert_rejected(*, owner: str, lease_version: int, now: str, lease_until: str) -> None:
        before = repository.get_fetch_task(claimed.task_id)
        assert before is not None
        with pytest.raises(AutomationConflictError, match="lease CAS"):
            repository.renew_fetch_task(
                claimed.task_id,
                owner=owner,
                lease_version=lease_version,
                now=now,
                lease_until=lease_until,
            )
        assert repository.get_fetch_task(claimed.task_id) == before

    try:
        assert_rejected(
            owner="owner-a",
            lease_version=claimed.lease_version,
            now="2026-09-13T10:00:00+00:00",
            lease_until="2026-09-13T10:01:00+00:00",
        )
        assert_rejected(
            owner="owner-a",
            lease_version=claimed.lease_version,
            now="2026-09-13T10:00:00+00:00",
            lease_until="2026-09-13T10:00:30+00:00",
        )
        assert_rejected(
            owner="owner-a",
            lease_version=claimed.lease_version,
            now="2026-09-13T10:00:00+00:00",
            lease_until="2026-09-13T09:59:00+00:00",
        )
        assert_rejected(
            owner="owner-a",
            lease_version=claimed.lease_version,
            now="2026-09-13T10:01:00+00:00",
            lease_until="2026-09-13T10:05:00+00:00",
        )
        assert_rejected(
            owner="owner-a",
            lease_version=claimed.lease_version,
            now="2026-09-13T10:02:00+00:00",
            lease_until="2026-09-13T10:05:00+00:00",
        )
        assert_rejected(
            owner="wrong-owner",
            lease_version=claimed.lease_version,
            now="2026-09-13T10:00:00+00:00",
            lease_until="2026-09-13T10:05:00+00:00",
        )
        assert_rejected(
            owner="owner-a",
            lease_version=claimed.lease_version + 1,
            now="2026-09-13T10:00:00+00:00",
            lease_until="2026-09-13T10:05:00+00:00",
        )

        renewed = repository.renew_fetch_task(
            claimed.task_id,
            owner="owner-a",
            lease_version=claimed.lease_version,
            now="2026-09-13T10:00:00+00:00",
            lease_until="2026-09-13T10:05:00+00:00",
        )
        assert renewed.lease_until == "2026-09-13T10:05:00+00:00"
        assert renewed.lease_version == claimed.lease_version
        assert renewed.attempt_count == claimed.attempt_count
    finally:
        repository.close()


def test_completion_is_live_lease_cas_and_fails_closed_after_terminal_state(
    tmp_path: Path,
) -> None:
    repository, _ = _workspace_with_sources(
        tmp_path / "workspace", source_ids=("source-1", "source-2")
    )
    window = _window("complete-window")
    repository.create_window(window)
    repository.create_fetch_task(_task("complete-task", "source-1", window.window_id))
    repository.create_fetch_task(_task("queued-task", "source-2", window.window_id))
    claimed = repository.claim_fetch_tasks(
        owner="owner-a",
        now="2026-09-13T10:00:00+00:00",
        lease_seconds=60,
        limit=1,
    )[0]

    def assert_rejected(
        task_id: str,
        *,
        owner: str,
        lease_version: int,
        now: str,
    ) -> None:
        before = repository.get_fetch_task(task_id)
        assert before is not None
        with pytest.raises(AutomationConflictError, match="completion CAS"):
            repository.complete_fetch_task(
                task_id,
                owner=owner,
                lease_version=lease_version,
                now=now,
            )
        assert repository.get_fetch_task(task_id) == before

    try:
        assert_rejected(
            claimed.task_id,
            owner="wrong-owner",
            lease_version=claimed.lease_version,
            now="2026-09-13T10:00:00+00:00",
        )
        assert_rejected(
            claimed.task_id,
            owner="owner-a",
            lease_version=claimed.lease_version + 1,
            now="2026-09-13T10:00:00+00:00",
        )

        completed = repository.complete_fetch_task(
            claimed.task_id,
            owner="owner-a",
            lease_version=claimed.lease_version,
            now="2026-09-13T10:00:00+00:00",
        )
        assert completed.state.value == "completed"
        assert_rejected(
            claimed.task_id,
            owner="owner-a",
            lease_version=claimed.lease_version,
            now="2026-09-13T10:00:00+00:00",
        )
        assert_rejected(
            "queued-task",
            owner="owner-a",
            lease_version=1,
            now="2026-09-13T10:00:00+00:00",
        )

        expired_window = _window("expired-complete-window").model_copy(
            update={"scheduled_for_utc": "2026-09-13T11:00:00+00:00"}
        )
        repository.create_window(expired_window)
        repository.create_fetch_task(
            _task("expired-complete-task", "source-1", expired_window.window_id)
        )
        expired = repository.claim_fetch_tasks(
            owner="owner-expired",
            now="2026-09-13T10:00:00+00:00",
            lease_seconds=60,
            limit=1,
        )[0]
        assert_rejected(
            expired.task_id,
            owner="owner-expired",
            lease_version=expired.lease_version,
            now="2026-09-13T10:01:00+00:00",
        )
        assert_rejected(
            expired.task_id,
            owner="owner-expired",
            lease_version=expired.lease_version,
            now="2026-09-13T10:02:00+00:00",
        )
    finally:
        repository.close()


def test_serve_stops_without_claiming_and_releases_current_owner_leases(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    repository, _ = _workspace_with_sources(workspace)
    window = _window("serve-window")
    repository.create_window(window)
    repository.create_fetch_task(_task("serve-task", "source-1", window.window_id))
    claimed = repository.claim_fetch_tasks(
        owner="serve-owner",
        now="2026-09-13T10:00:00+00:00",
        lease_seconds=300,
        limit=1,
    )[0]
    service = AutomationSchedulerService(
        repository,
        clock=SimulatedClock("2026-09-13T10:30:00+00:00"),
    )
    stop_event = Event()
    stop_event.set()

    class FakeScheduler:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs
            self.jobs: list[dict[str, Any]] = []
            self.started = False
            self.shutdown_called = False

        def add_job(self, func: Any, **kwargs: Any) -> None:
            self.jobs.append({"func": func, **kwargs})

        def start(self) -> None:
            self.started = True

        def shutdown(self, *, wait: bool) -> None:
            assert wait is False
            self.shutdown_called = True

    fake: FakeScheduler | None = None

    def factory(**kwargs: Any) -> FakeScheduler:
        nonlocal fake
        fake = FakeScheduler(**kwargs)
        return fake

    try:
        result = service.serve(
            owner="serve-owner",
            stop_event=stop_event,
            scheduler_factory=factory,
            poll_interval_seconds=0,
            jitter_seconds=0,
        )
        assert fake is not None
        assert fake.started is True
        assert fake.shutdown_called is True
        assert fake.kwargs == {"timezone": UTC}
        assert len(fake.jobs) == 1
        assert fake.jobs[0]["max_instances"] == 1
        assert fake.jobs[0]["coalesce"] is True
        assert result.stopped is True
        assert result.tick_count == 0
        assert result.released_lease_count == 1
        released = repository.get_fetch_task(claimed.task_id)
        assert released is not None
        assert released.state.value == "queued"
        assert released.lease_owner is None
    finally:
        repository.close()


def test_serve_subprocess_exits_cleanly_on_sigterm(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    init_workspace(workspace)
    environment = os.environ.copy()
    environment["PYTHONPATH"] = os.pathsep.join(
        [str(Path(__file__).resolve().parents[2] / "src"), environment.get("PYTHONPATH", "")]
    )
    process = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "from irh.cli.main import app; app()",
            "-w",
            str(workspace),
            "automation",
            "serve",
            "--json",
        ],
        cwd=str(Path(__file__).resolve().parents[2]),
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stderr is not None
        selector = selectors.DefaultSelector()
        selector.register(process.stderr, selectors.EVENT_READ)
        ready_events = selector.select(timeout=10)
        selector.close()
        assert ready_events, "serve process did not emit a readiness event"
        ready_line = process.stderr.readline()
        assert json.loads(ready_line) == {"event": "ready", "mode": "serve"}

        process.send_signal(signal.SIGTERM)
        stdout, stderr = process.communicate(timeout=10)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)

    assert process.returncode == 0, stderr
    assert json.loads(stdout)["status"] == "stopped"
    assert "stop_requested" in stderr


def test_serve_stops_cleanly_when_window_gate_rejects(tmp_path: Path) -> None:
    repository, _ = _workspace_with_sources(tmp_path / "workspace")
    service = AutomationSchedulerService(
        repository,
        clock=SimulatedClock("2026-09-13T10:00:00+00:00"),
    )
    stop_event = Event()
    observations: list[str] = []

    class FakeScheduler:
        def add_job(self, func: Any, **kwargs: Any) -> None:
            del func, kwargs

        def start(self) -> None:
            pass

        def shutdown(self, *, wait: bool) -> None:
            assert wait is False

    class GateRejectingWorker:
        def run_once(self, *, limit: int) -> None:
            del limit
            raise WindowExecutionGateRejected("late window")

    try:
        result = service.serve(
            owner="serve-gate-owner",
            stop_event=stop_event,
            scheduler_factory=lambda **kwargs: FakeScheduler(),
            worker=GateRejectingWorker(),  # type: ignore[arg-type]
            reject_catch_up_windows=True,
            expected_window_schedule_id="schedule-1",
            expected_window_utc=(
                "2030-09-13T10:00:00+00:00",
                "2030-09-14T10:00:00+00:00",
                "2030-09-15T10:00:00+00:00",
                "2030-09-16T10:00:00+00:00",
            ),
            runtime_observation_sink=lambda event, **fields: observations.append(
                f"{event}:{fields.get('error_message', '')}"
            ),
            poll_interval_seconds=0,
        )
        assert result.stopped is True
        assert result.worker_run_count == 0
        assert any(item.startswith("window_execution_gate_rejected:") for item in observations)
    finally:
        repository.close()


def test_serve_reaches_frozen_measurement_end_and_returns_cleanly(tmp_path: Path) -> None:
    repository, _ = _workspace_with_sources(tmp_path / "workspace")
    current = datetime(2026, 9, 13, 10, 0, 0, tzinfo=UTC)

    class AdvancingClock:
        def now(self) -> datetime:
            nonlocal current
            value = current
            current += timedelta(seconds=1)
            return value

        def now_iso(self) -> str:
            return self.now().isoformat()

    service = AutomationSchedulerService(repository, clock=AdvancingClock())
    observations: list[str] = []

    class FakeScheduler:
        def add_job(self, func: Any, **kwargs: Any) -> None:
            del func, kwargs

        def start(self) -> None:
            pass

        def shutdown(self, *, wait: bool) -> None:
            assert wait is False

    try:
        result = service.serve(
            owner="serve-end-owner",
            stop_event=Event(),
            scheduler_factory=lambda **kwargs: FakeScheduler(),
            runtime_observation_sink=lambda event, **fields: observations.append(event),
            poll_interval_seconds=0,
            measurement_end_utc="2026-09-13T10:00:02+00:00",
        )
        assert result.stopped is True
        assert "measurement_end_reached" in observations
    finally:
        repository.close()


def test_serve_stops_cleanly_on_missing_expected_window_without_restart_loop(
    tmp_path: Path,
) -> None:
    repository, _ = _workspace_with_sources(tmp_path / "workspace")
    service = AutomationSchedulerService(
        repository,
        clock=SimulatedClock("2026-09-13T10:30:00+00:00"),
    )
    observations: list[str] = []

    class FakeScheduler:
        def add_job(self, func: Any, **kwargs: Any) -> None:
            del func, kwargs

        def start(self) -> None:
            pass

        def shutdown(self, *, wait: bool) -> None:
            assert wait is False

    try:
        result = service.serve(
            owner="serve-deadline-owner",
            stop_event=Event(),
            scheduler_factory=lambda **kwargs: FakeScheduler(),
            expected_window_schedule_id="schedule-1",
            expected_window_utc=(
                "2026-09-13T10:00:00+00:00",
                "2026-09-13T11:00:00+00:00",
                "2026-09-13T12:00:00+00:00",
                "2026-09-13T13:00:00+00:00",
            ),
            runtime_observation_sink=lambda event, **fields: observations.append(event),
            poll_interval_seconds=0,
        )
        assert result.stopped is True
        assert result.stop_reason == "window_deadline_missed"
        assert observations.count("expected_window_deadline_missed") == 1
        assert observations.count("scheduler_shutdown") == 1
    finally:
        repository.close()


def test_status_reports_durable_state_and_expired_lease_count(tmp_path: Path) -> None:
    repository, _ = _workspace_with_sources(tmp_path / "workspace")
    window = _window("status-window")
    repository.create_window(window)
    repository.create_fetch_task(_task("status-task", "source-1", window.window_id))
    repository.claim_fetch_tasks(
        owner="status-owner",
        now="2026-09-13T10:00:00+00:00",
        lease_seconds=60,
        limit=1,
    )
    try:
        status = cast(dict[str, Any], repository.automation_status(now="2026-09-13T10:02:00+00:00"))
        assert status["schedules"] == {"total": 1, "by_status": {"active": 1}}
        assert status["windows"] == {"total": 1, "by_status": {"planned": 1}}
        assert status["queue"]["by_state"] == {"leased": 1}
        assert status["queue"]["active_owners"] == ["status-owner"]
        assert status["queue"]["expired_leases"] == 1
    finally:
        repository.close()
