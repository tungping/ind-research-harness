"""CLI commands for W3 scheduling, queue leases and runtime status."""

from __future__ import annotations

import json
import os
import signal
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from typing import Any, NoReturn

import typer
from rich.console import Console
from rich.table import Table

from irh.application.automation_worker import (
    AutomationWorker,
    OfflineFixtureRetrieverFactory,
)
from irh.application.live_network import (
    DirectLiveRetrieverFactory,
    LiveNetworkRetrieverFactory,
)
from irh.application.live_network_w8_v2_samsung_overlay import (
    SAMSUNG_OVERLAY_INPUT_BINDING,
    LiveNetworkRetrieverFactoryV2SamsungOverlayProxyHostname,
)
from irh.application.live_network_w8_v2_skhynix import (
    V2_INPUT_BINDING,
    LiveNetworkRetrieverFactoryV2Skhynix,
)
from irh.application.live_network_w8_v2_skhynix_proxy_hostname import (
    PROXY_HOSTNAME_INPUT_BINDING,
    LiveNetworkRetrieverFactoryV2SkhynixProxyHostname,
)
from irh.application.recovery import DaemonLifecycleService
from irh.application.route_budget import PersistentRouteBudgetLedger
from irh.application.runtime_observation import RuntimeObservationLog
from irh.application.scheduler import AutomationSchedulerService, SchedulerServiceError
from irh.application.w8_evidence import export_w8_evidence
from irh.application.workspace import load_workspace_config
from irh.contracts.automation import (
    AutomationMode,
    AutomationSchedule,
    CoalescePolicy,
    ScheduleStatus,
)
from irh.domain.common import ExitCode
from irh.infrastructure.executors.call_ledger import is_real_execution_opted_in
from irh.infrastructure.persistence.automation_repository import (
    SqlAlchemyAutomationRepository,
)
from irh.infrastructure.persistence.lock import (
    WorkspaceBusyError,
    workspace_lock,
    workspace_owner_lock,
)
from irh.infrastructure.scheduling import ScheduleTriggerError
from irh.ports.automation import (
    AutomationConflictError,
    AutomationNotFoundError,
    AutomationRepositoryBusyError,
    AutomationRepositoryError,
)

console = Console(stderr=False)
err_console = Console(stderr=True)
SCHEMA_VERSION = "mvp-0.2"
_EXPECTED_WINDOW_CONTRACTS: dict[str, tuple[str, int, int]] = {
    "mvp-0.2-w8-preparation-1-window-v1": ("preparation", 1, 6),
    "mvp-0.2-w8-short-v5-4-window-v1": ("measurement", 4, 120),
    "mvp-0.2-w8-short-54h-three-window-v1": ("measurement", 3, 120),
    "mvp-0.2-w8-preparation-1-window-v2-skhynix": ("preparation", 1, 6),
    "mvp-0.2-w8-short-54h-three-window-v2-skhynix": ("measurement", 3, 120),
    "mvp-0.2-w8-preparation-1-window-v2-samsung-overlay": ("preparation", 1, 6),
    "mvp-0.2-w8-short-54h-three-window-v2-samsung-overlay": ("measurement", 3, 120),
}


def _workspace(ctx: typer.Context) -> Path:
    workspace = ctx.obj.get("workspace")
    if not workspace:
        _error_output(
            {
                "status": "usage_error",
                "message": "Workspace must be specified via --workspace.",
            },
            as_json=bool(ctx.obj.get("json", False)),
            exit_code=ExitCode.USAGE_ERROR,
        )
    return Path(workspace)


def _is_json(ctx: typer.Context, as_json: bool) -> bool:
    return as_json or bool(ctx.obj.get("json", False))


def _emit(value: object, *, as_json: bool) -> None:
    if as_json:
        if isinstance(value, dict) and "schema_version" not in value:
            value = {"schema_version": SCHEMA_VERSION, **value}
        sys.stdout.write(json.dumps(value, indent=2, ensure_ascii=False) + "\n")


def _error_output(value: dict[str, object], *, as_json: bool, exit_code: ExitCode) -> NoReturn:
    if as_json:
        _emit(value, as_json=True)
    else:
        err_console.print(f"[red]{value.get('message', value.get('status', 'rejected'))}[/red]")
    raise typer.Exit(exit_code)


def _install_serve_signal_handlers(
    stop_event: Event, *, output_json: bool
) -> dict[signal.Signals, Any]:
    """Install testable graceful-stop handlers and return previous handlers."""
    previous_handlers: dict[signal.Signals, Any] = {}

    def request_stop(signum: int, _frame: Any) -> None:
        stop_event.set()
        if output_json:
            sys.stderr.write(json.dumps({"event": "stop_requested", "signal": signum}) + "\n")

    for signum in (signal.SIGINT, signal.SIGTERM):
        previous_handlers[signum] = signal.getsignal(signum)
        signal.signal(signum, request_stop)
    return previous_handlers


def _restore_serve_signal_handlers(previous_handlers: dict[signal.Signals, Any]) -> None:
    for signum, handler in previous_handlers.items():
        signal.signal(signum, handler)


def _repository(workspace: Path) -> SqlAlchemyAutomationRepository:
    return SqlAlchemyAutomationRepository(workspace)


def _canonical_expected_window_utc(values: list[str]) -> list[str]:
    canonical: list[str] = []
    for value in values:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"expected window instant is not ISO-8601: {value}") from exc
        if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
            raise ValueError(f"expected window instant must be explicit UTC: {value}")
        canonical.append(parsed.astimezone(UTC).isoformat(timespec="seconds"))
    if len(set(canonical)) != len(canonical):
        raise ValueError("expected window instants must be unique")
    return canonical


def automation_schedule_add_command(
    ctx: typer.Context,
    schedule_id: str = typer.Argument(..., help="Stable schedule ID."),
    topic_id: str = typer.Option(..., "--topic", "--topic-id", help="Existing topic ID."),
    trigger_rule: str = typer.Option(
        ..., "--trigger", "--trigger-rule", help="Five-field cron rule."
    ),
    timezone: str = typer.Option("UTC", "--timezone", help="IANA display/schedule timezone."),
    coalesce_policy: CoalescePolicy = typer.Option(CoalescePolicy.LATEST, "--coalesce"),
    misfire_grace_seconds: int = typer.Option(3600, "--misfire-grace-seconds", min=0),
    mode: AutomationMode = typer.Option(AutomationMode.SHADOW, "--mode"),
    as_json: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Register one validated durable automation schedule."""
    workspace = _workspace(ctx)
    output_json = _is_json(ctx, as_json)
    repository: SqlAlchemyAutomationRepository | None = None
    try:
        schedule = AutomationSchedule(
            schedule_id=schedule_id,
            topic_id=topic_id,
            trigger_rule=trigger_rule,
            timezone=timezone,
            coalesce_policy=coalesce_policy,
            misfire_grace_seconds=misfire_grace_seconds,
            mode=mode,
        )
        repository = _repository(workspace)
        configured_topic = load_workspace_config(workspace).topic_id
        if topic_id != configured_topic:
            raise SchedulerServiceError(
                f"Topic '{topic_id}' is not configured in workspace (expected '{configured_topic}')"
            )
        service = AutomationSchedulerService(repository)
        with workspace_lock(workspace, timeout=0.05):
            stored = repository.create_schedule(service.validate_schedule(schedule))
    except AutomationConflictError as exc:
        _error_output(
            {"status": "conflict", "message": str(exc)},
            as_json=output_json,
            exit_code=ExitCode.CONFLICT,
        )
    except WorkspaceBusyError as exc:
        _error_output(
            {"status": "busy", "message": str(exc)},
            as_json=output_json,
            exit_code=ExitCode.WORKSPACE_BUSY,
        )
    except AutomationRepositoryBusyError as exc:
        _error_output(
            {"status": "busy", "message": str(exc)},
            as_json=output_json,
            exit_code=ExitCode.WORKSPACE_BUSY,
        )
    except (
        AutomationRepositoryError,
        ScheduleTriggerError,
        SchedulerServiceError,
        ValueError,
    ) as exc:
        _error_output(
            {"status": "rejected", "message": str(exc)},
            as_json=output_json,
            exit_code=ExitCode.REJECTED,
        )
    finally:
        if repository is not None:
            repository.close()
    if output_json:
        _emit({"status": "ok", "schedule": stored.model_dump(mode="json")}, as_json=True)
    else:
        console.print(f"[green]Schedule registered:[/green] {stored.schedule_id}")
    raise typer.Exit(ExitCode.SUCCESS)


def automation_schedule_list_command(
    ctx: typer.Context,
    active_only: bool = typer.Option(False, "--active-only"),
    as_json: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """List durable schedules in stable ID order."""
    workspace = _workspace(ctx)
    output_json = _is_json(ctx, as_json)
    repository: SqlAlchemyAutomationRepository | None = None
    try:
        repository = _repository(workspace)
        schedules = repository.list_schedules(active_only=active_only)
    except AutomationRepositoryBusyError as exc:
        _error_output(
            {"status": "busy", "message": str(exc)},
            as_json=output_json,
            exit_code=ExitCode.WORKSPACE_BUSY,
        )
    except AutomationRepositoryError as exc:
        _error_output(
            {"status": "rejected", "message": str(exc)},
            as_json=output_json,
            exit_code=ExitCode.REJECTED,
        )
    finally:
        if repository is not None:
            repository.close()
    if output_json:
        _emit(
            {
                "status": "ok",
                "schedules": [schedule.model_dump(mode="json") for schedule in schedules],
            },
            as_json=True,
        )
    else:
        table = Table(title="Automation Schedules")
        for column in ("ID", "Trigger", "Timezone", "Coalesce", "Status", "Version"):
            table.add_column(column)
        for schedule in schedules:
            table.add_row(
                schedule.schedule_id,
                schedule.trigger_rule,
                schedule.timezone,
                schedule.coalesce_policy.value,
                schedule.status.value,
                str(schedule.version),
            )
        console.print(table)
    raise typer.Exit(ExitCode.SUCCESS)


def automation_schedule_show_command(
    ctx: typer.Context,
    schedule_id: str = typer.Argument(...),
    as_json: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Show one durable schedule without creating a trigger job."""
    workspace = _workspace(ctx)
    output_json = _is_json(ctx, as_json)
    repository: SqlAlchemyAutomationRepository | None = None
    try:
        repository = _repository(workspace)
        schedule = repository.get_schedule(schedule_id)
    except AutomationRepositoryBusyError as exc:
        _error_output(
            {"status": "busy", "message": str(exc)},
            as_json=output_json,
            exit_code=ExitCode.WORKSPACE_BUSY,
        )
    except AutomationRepositoryError as exc:
        _error_output(
            {"status": "rejected", "message": str(exc)},
            as_json=output_json,
            exit_code=ExitCode.REJECTED,
        )
    finally:
        if repository is not None:
            repository.close()
    if schedule is None:
        _error_output(
            {"status": "not_found", "schedule_id": schedule_id},
            as_json=output_json,
            exit_code=ExitCode.REJECTED,
        )
    if output_json:
        _emit({"status": "ok", "schedule": schedule.model_dump(mode="json")}, as_json=True)
    else:
        console.print_json(json.dumps(schedule.model_dump(mode="json"), ensure_ascii=False))
    raise typer.Exit(ExitCode.SUCCESS)


def _toggle_schedule(
    ctx: typer.Context, schedule_id: str, *, status: ScheduleStatus, as_json: bool
) -> None:
    workspace = _workspace(ctx)
    output_json = _is_json(ctx, as_json)
    repository: SqlAlchemyAutomationRepository | None = None
    try:
        repository = _repository(workspace)
        with workspace_lock(workspace, timeout=0.05):
            current = repository.get_schedule(schedule_id)
            if current is None:
                raise AutomationNotFoundError(f"Schedule '{schedule_id}' does not exist")
            service = AutomationSchedulerService(repository)
            candidate = current.model_copy(
                update={"status": status, "version": current.version + 1}
            )
            updated = service.validate_schedule(candidate)
            updated = service.repository.update_schedule(updated, expected_version=current.version)
    except AutomationNotFoundError as exc:
        _error_output(
            {"status": "not_found", "message": str(exc)},
            as_json=output_json,
            exit_code=ExitCode.REJECTED,
        )
    except AutomationConflictError as exc:
        _error_output(
            {"status": "conflict", "message": str(exc)},
            as_json=output_json,
            exit_code=ExitCode.CONFLICT,
        )
    except WorkspaceBusyError as exc:
        _error_output(
            {"status": "busy", "message": str(exc)},
            as_json=output_json,
            exit_code=ExitCode.WORKSPACE_BUSY,
        )
    except AutomationRepositoryBusyError as exc:
        _error_output(
            {"status": "busy", "message": str(exc)},
            as_json=output_json,
            exit_code=ExitCode.WORKSPACE_BUSY,
        )
    except (
        AutomationRepositoryError,
        ScheduleTriggerError,
        SchedulerServiceError,
        ValueError,
    ) as exc:
        _error_output(
            {"status": "rejected", "message": str(exc)},
            as_json=output_json,
            exit_code=ExitCode.REJECTED,
        )
    finally:
        if repository is not None:
            repository.close()
    if output_json:
        _emit({"status": "ok", "schedule": updated.model_dump(mode="json")}, as_json=True)
    else:
        console.print(f"[green]Schedule {status.value}:[/green] {schedule_id}")
    raise typer.Exit(ExitCode.SUCCESS)


def automation_schedule_pause_command(
    ctx: typer.Context,
    schedule_id: str = typer.Argument(...),
    as_json: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Pause one schedule with a version CAS."""
    _toggle_schedule(ctx, schedule_id, status=ScheduleStatus.PAUSED, as_json=as_json)


def automation_schedule_resume_command(
    ctx: typer.Context,
    schedule_id: str = typer.Argument(...),
    as_json: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Resume one schedule with a version CAS."""
    _toggle_schedule(ctx, schedule_id, status=ScheduleStatus.ACTIVE, as_json=as_json)


def automation_tick_command(
    ctx: typer.Context,
    at: str = typer.Option(..., "--at", help="Explicit aware UTC or offset ISO-8601 time."),
    schedule_id: str | None = typer.Option(
        None, "--schedule-id", help="Only evaluate one schedule."
    ),
    as_json: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Create due windows and initial queue tasks deterministically."""
    workspace = _workspace(ctx)
    output_json = _is_json(ctx, as_json)
    repository: SqlAlchemyAutomationRepository | None = None
    try:
        repository = _repository(workspace)
        with workspace_lock(workspace, timeout=0.05):
            results = AutomationSchedulerService(repository).tick(at=at, schedule_id=schedule_id)
    except AutomationNotFoundError as exc:
        _error_output(
            {"status": "not_found", "message": str(exc)},
            as_json=output_json,
            exit_code=ExitCode.REJECTED,
        )
    except WorkspaceBusyError as exc:
        _error_output(
            {"status": "busy", "message": str(exc)},
            as_json=output_json,
            exit_code=ExitCode.WORKSPACE_BUSY,
        )
    except AutomationRepositoryBusyError as exc:
        _error_output(
            {"status": "busy", "message": str(exc)},
            as_json=output_json,
            exit_code=ExitCode.WORKSPACE_BUSY,
        )
    except (
        AutomationRepositoryError,
        SchedulerServiceError,
        ScheduleTriggerError,
        ValueError,
    ) as exc:
        _error_output(
            {"status": "rejected", "message": str(exc)},
            as_json=output_json,
            exit_code=ExitCode.REJECTED,
        )
    finally:
        if repository is not None:
            repository.close()
    value = {"status": "ok", "results": [result.model_dump() for result in results]}
    if output_json:
        _emit(value, as_json=True)
    else:
        console.print(f"[green]Automation tick complete:[/green] schedules={len(results)}")
    raise typer.Exit(ExitCode.SUCCESS)


def automation_status_command(
    ctx: typer.Context,
    as_json: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Show durable schedules, windows and queue/lease state."""
    workspace = _workspace(ctx)
    output_json = _is_json(ctx, as_json)
    repository: SqlAlchemyAutomationRepository | None = None
    try:
        repository = _repository(workspace)
        status = AutomationSchedulerService(repository).status()
    except AutomationRepositoryBusyError as exc:
        _error_output(
            {"status": "busy", "message": str(exc)},
            as_json=output_json,
            exit_code=ExitCode.WORKSPACE_BUSY,
        )
    except AutomationRepositoryError as exc:
        _error_output(
            {"status": "rejected", "message": str(exc)},
            as_json=output_json,
            exit_code=ExitCode.REJECTED,
        )
    finally:
        if repository is not None:
            repository.close()
    if output_json:
        _emit({"status": "ok", "automation": status}, as_json=True)
    else:
        console.print_json(json.dumps(status, ensure_ascii=False))
    raise typer.Exit(ExitCode.SUCCESS)


def automation_serve_command(
    ctx: typer.Context,
    once: bool = typer.Option(False, "--once", help="Run one deterministic tick and exit."),
    fixture: Path | None = typer.Option(
        None,
        "--fixture",
        help="Optional offline HTTP fixture consumed by the production worker.",
    ),
    direct_live: bool = typer.Option(
        False,
        "--direct-live",
        help="Use direct HTTPS full-snapshot retrieval for workspace sources (requires IRH_REAL_EXECUTION=1).",
    ),
    robots_allow_404: bool | None = typer.Option(
        None,
        "--robots-allow-404/--no-robots-allow-404",
        help="Allow crawling per RFC 9309 when robots.txt returns HTTP 404/410 (defaults to enabled with --direct-live, disabled otherwise).",
    ),
    robots_retry_5xx: bool | None = typer.Option(
        None,
        "--robots-retry-5xx/--no-robots-retry-5xx",
        help="Treat HTTP 5xx/429/transport errors on robots.txt as retryable (defaults to enabled with --direct-live, disabled otherwise).",
    ),
    source_config: Path | None = typer.Option(
        None,
        "--source-config",
        help="Frozen W7/W8 source config; must be paired with --network-profile for live I/O.",
    ),
    network_profile: Path | None = typer.Option(
        None,
        "--network-profile",
        help="Frozen real network profile; must be paired with --source-config for live I/O.",
    ),
    input_binding: str | None = typer.Option(
        None,
        "--input-binding",
        help="Explicit versioned source-input binding; omitted keeps the v1 default.",
    ),
    poll_interval_seconds: float = typer.Option(0.5, "--poll-interval-seconds", min=0.0),
    jitter_seconds: float = typer.Option(0.0, "--jitter-seconds", min=0.0),
    route_budget_ledger: Path | None = typer.Option(
        None,
        "--route-budget-ledger",
        help="Persistent SQLite ledger for fail-closed live route-leg accounting.",
    ),
    route_budget_run_id: str | None = typer.Option(
        None,
        "--route-budget-run-id",
        help="Immutable route-budget run identity.",
    ),
    route_budget_phase: str | None = typer.Option(
        None,
        "--route-budget-phase",
        help="Route-budget phase: preparation or measurement.",
    ),
    route_budget_max_legs: int | None = typer.Option(
        None,
        "--route-budget-max-legs",
        min=1,
        help="Maximum counted route legs for this run.",
    ),
    require_route_budget: bool = typer.Option(
        False,
        "--require-route-budget",
        help="Reject live serve unless all persistent route-budget options are present.",
    ),
    runtime_observation_log: Path | None = typer.Option(
        None,
        "--runtime-observation-log",
        help="Append-only JSONL log for scheduler and window-boundary evidence.",
    ),
    reject_catch_up_windows: bool = typer.Option(
        False,
        "--reject-catch-up-windows",
        help="Stop before retrieval when scheduler persistence creates a catch-up window.",
    ),
    expected_window_schedule_id: str | None = typer.Option(
        None,
        "--expected-window-schedule-id",
        help="Frozen schedule identity for measured windows.",
    ),
    expected_window_utc: list[str] = typer.Option(
        [],
        "--expected-window-utc",
        help="Frozen expected window instant in UTC; repeat once per measured window.",
    ),
    expected_window_contract: str | None = typer.Option(
        None,
        "--expected-window-contract",
        help="Named frozen expected-window contract; arbitrary counts are not accepted.",
    ),
    expected_window_count: int | None = typer.Option(
        None,
        "--expected-window-count",
        min=1,
        help="Expected count bound to the named frozen window contract.",
    ),
    window_start_deadline_seconds: int = typer.Option(
        600,
        "--window-start-deadline-seconds",
        min=1,
        help="Maximum allowed delay from a frozen scheduled instant before retrieval.",
    ),
    measurement_end_utc: str | None = typer.Option(
        None,
        "--measurement-end-utc",
        help="Frozen exclusive UTC instant after which the measured runner stops and closes.",
    ),
    as_json: bool = typer.Option(False, "--json", "--json-log", help="Emit structured JSON."),
) -> None:
    """Run the foreground scheduler with offline default or explicit live route."""
    workspace = _workspace(ctx)
    output_json = _is_json(ctx, as_json)
    paired_live_inputs = source_config is not None or network_profile is not None
    if paired_live_inputs and (source_config is None or network_profile is None):
        _error_output(
            {
                "status": "rejected",
                "reason": "live_inputs_must_be_paired",
                "message": "--source-config and --network-profile must be supplied together.",
            },
            as_json=output_json,
            exit_code=ExitCode.REJECTED,
        )
    if input_binding is not None and input_binding not in {
        V2_INPUT_BINDING,
        PROXY_HOSTNAME_INPUT_BINDING,
        SAMSUNG_OVERLAY_INPUT_BINDING,
    }:
        _error_output(
            {
                "status": "rejected",
                "reason": "unknown_input_binding",
                "message": f"Unknown exact input binding: {input_binding}",
            },
            as_json=output_json,
            exit_code=ExitCode.REJECTED,
        )
    if input_binding is not None and not paired_live_inputs:
        _error_output(
            {
                "status": "rejected",
                "reason": "input_binding_requires_live_inputs",
                "message": "An explicit input binding requires source and network profile inputs.",
            },
            as_json=output_json,
            exit_code=ExitCode.REJECTED,
        )
    if fixture is not None and paired_live_inputs:
        _error_output(
            {
                "status": "rejected",
                "reason": "serve_modes_conflict",
                "message": "--fixture cannot be combined with live source/profile inputs.",
            },
            as_json=output_json,
            exit_code=ExitCode.REJECTED,
        )
    if direct_live and (fixture is not None or paired_live_inputs):
        _error_output(
            {
                "status": "rejected",
                "reason": "serve_modes_conflict",
                "message": "--direct-live cannot be combined with --fixture or frozen --source-config/--network-profile inputs.",
            },
            as_json=output_json,
            exit_code=ExitCode.REJECTED,
        )
    if direct_live and not is_real_execution_opted_in():
        _error_output(
            {
                "status": "rejected",
                "reason": "real_execution_not_opted_in",
                "message": "--direct-live requires IRH_REAL_EXECUTION=1.",
            },
            as_json=output_json,
            exit_code=ExitCode.REJECTED,
        )
    try:
        expected_window_utc = _canonical_expected_window_utc(expected_window_utc)
    except ValueError as exc:
        _error_output(
            {
                "status": "rejected",
                "reason": "expected_window_utc_invalid",
                "message": str(exc),
            },
            as_json=output_json,
            exit_code=ExitCode.REJECTED,
        )
    if measurement_end_utc is not None:
        try:
            measurement_end_utc = _canonical_expected_window_utc([measurement_end_utc])[0]
        except ValueError as exc:
            _error_output(
                {
                    "status": "rejected",
                    "reason": "measurement_end_utc_invalid",
                    "message": str(exc),
                },
                as_json=output_json,
                exit_code=ExitCode.REJECTED,
            )
    budget_values = (
        route_budget_ledger,
        route_budget_run_id,
        route_budget_phase,
        route_budget_max_legs,
    )
    if any(value is not None for value in budget_values) and not all(
        value is not None for value in budget_values
    ):
        _error_output(
            {
                "status": "rejected",
                "reason": "route_budget_inputs_incomplete",
                "message": "All route-budget options must be supplied together.",
            },
            as_json=output_json,
            exit_code=ExitCode.REJECTED,
        )
    if require_route_budget and not all(value is not None for value in budget_values):
        _error_output(
            {
                "status": "rejected",
                "reason": "route_budget_required",
                "message": "Live serve requires a complete persistent route-budget ledger.",
            },
            as_json=output_json,
            exit_code=ExitCode.REJECTED,
        )
    if require_route_budget and route_budget_phase == "measurement" and measurement_end_utc is None:
        _error_output(
            {
                "status": "rejected",
                "reason": "measurement_end_required",
                "message": "Measured live serve requires a frozen measurement end instant.",
            },
            as_json=output_json,
            exit_code=ExitCode.REJECTED,
        )
    if any(value is not None for value in budget_values) and not paired_live_inputs:
        _error_output(
            {
                "status": "rejected",
                "reason": "route_budget_requires_live_inputs",
                "message": "Route-budget accounting is only valid with live source/profile inputs.",
            },
            as_json=output_json,
            exit_code=ExitCode.REJECTED,
        )
    if bool(expected_window_utc) != bool(expected_window_schedule_id):
        _error_output(
            {
                "status": "rejected",
                "reason": "expected_window_contract_incomplete",
                "message": "Expected window schedule ID and UTC instants must be supplied together.",
            },
            as_json=output_json,
            exit_code=ExitCode.REJECTED,
        )
    if expected_window_contract is None:
        if expected_window_count is not None:
            _error_output(
                {
                    "status": "rejected",
                    "reason": "expected_window_contract_incomplete",
                    "message": "--expected-window-count requires --expected-window-contract.",
                },
                as_json=output_json,
                exit_code=ExitCode.REJECTED,
            )
        expected_window_count = 1 if route_budget_phase == "preparation" else 4
    else:
        contract = _EXPECTED_WINDOW_CONTRACTS.get(expected_window_contract)
        if contract is None:
            _error_output(
                {
                    "status": "rejected",
                    "reason": "expected_window_contract_unknown",
                    "message": f"Unknown expected-window contract: {expected_window_contract}",
                },
                as_json=output_json,
                exit_code=ExitCode.REJECTED,
            )
        contract_phase, contract_count, contract_max_legs = contract
        if route_budget_phase != contract_phase:
            _error_output(
                {
                    "status": "rejected",
                    "reason": "expected_window_contract_phase_mismatch",
                    "message": (
                        f"Contract {expected_window_contract} requires route-budget phase "
                        f"{contract_phase}."
                    ),
                },
                as_json=output_json,
                exit_code=ExitCode.REJECTED,
            )
        if expected_window_count is not None and expected_window_count != contract_count:
            _error_output(
                {
                    "status": "rejected",
                    "reason": "expected_window_contract_count_mismatch",
                    "message": (
                        f"Contract {expected_window_contract} requires "
                        f"{contract_count} expected windows."
                    ),
                },
                as_json=output_json,
                exit_code=ExitCode.REJECTED,
            )
        if once:
            _error_output(
                {
                    "status": "rejected",
                    "reason": "expected_window_contract_requires_automatic_serve",
                    "message": "Named expected-window contracts cannot use --once.",
                },
                as_json=output_json,
                exit_code=ExitCode.REJECTED,
            )
        if not reject_catch_up_windows:
            _error_output(
                {
                    "status": "rejected",
                    "reason": "expected_window_contract_requires_reject_catch_up",
                    "message": "Named expected-window contracts require --reject-catch-up-windows.",
                },
                as_json=output_json,
                exit_code=ExitCode.REJECTED,
            )
        if not require_route_budget:
            _error_output(
                {
                    "status": "rejected",
                    "reason": "expected_window_contract_requires_route_budget",
                    "message": "Named expected-window contracts require --require-route-budget.",
                },
                as_json=output_json,
                exit_code=ExitCode.REJECTED,
            )
        if route_budget_max_legs != contract_max_legs:
            _error_output(
                {
                    "status": "rejected",
                    "reason": "expected_window_contract_route_budget_mismatch",
                    "message": (
                        f"Contract {expected_window_contract} requires "
                        f"--route-budget-max-legs {contract_max_legs}."
                    ),
                },
                as_json=output_json,
                exit_code=ExitCode.REJECTED,
            )
        if measurement_end_utc is None:
            _error_output(
                {
                    "status": "rejected",
                    "reason": "expected_window_contract_requires_measurement_end",
                    "message": "Named expected-window contracts require --measurement-end-utc.",
                },
                as_json=output_json,
                exit_code=ExitCode.REJECTED,
            )
        expected_window_count = contract_count
    if reject_catch_up_windows and (
        expected_window_schedule_id is None or len(expected_window_utc) != expected_window_count
    ):
        _error_output(
            {
                "status": "rejected",
                "reason": "expected_window_contract_required",
                "message": (
                    f"The fail-closed {route_budget_phase or 'measured'} runner requires "
                    f"{expected_window_count} frozen UTC windows."
                ),
            },
            as_json=output_json,
            exit_code=ExitCode.REJECTED,
        )
    observation_log = (
        RuntimeObservationLog(runtime_observation_log)
        if runtime_observation_log is not None
        else None
    )
    budget_ledger = None
    if route_budget_ledger is not None:
        if (
            route_budget_run_id is None
            or route_budget_phase is None
            or route_budget_max_legs is None
        ):
            _error_output(
                {"status": "rejected", "reason": "route_budget_options_incomplete"},
                as_json=output_json,
                exit_code=ExitCode.REJECTED,
            )
        budget_ledger = PersistentRouteBudgetLedger(
            route_budget_ledger,
            run_id=route_budget_run_id,
            phase=route_budget_phase,
            max_legs=route_budget_max_legs,
            end_utc=measurement_end_utc,
        )
    repository: SqlAlchemyAutomationRepository | None = None
    retriever_factory: Any | None = None
    stop_event = Event()
    previous_handlers: dict[signal.Signals, Any] = {}
    owner = f"irh-automation-{os.getpid()}"
    close_route_budget = once
    fatal_route_budget_stop = False

    try:
        repository = _repository(workspace)
        service = AutomationSchedulerService(repository)
        eff_allow_404 = robots_allow_404 if robots_allow_404 is not None else direct_live
        eff_retry_5xx = robots_retry_5xx if robots_retry_5xx is not None else direct_live
        if source_config is not None and network_profile is not None:
            factory_type: (
                type[LiveNetworkRetrieverFactory]
                | type[LiveNetworkRetrieverFactoryV2Skhynix]
                | type[LiveNetworkRetrieverFactoryV2SkhynixProxyHostname]
                | type[LiveNetworkRetrieverFactoryV2SamsungOverlayProxyHostname]
            )
            if input_binding == V2_INPUT_BINDING:
                factory_type = LiveNetworkRetrieverFactoryV2Skhynix
            elif input_binding == PROXY_HOSTNAME_INPUT_BINDING:
                factory_type = LiveNetworkRetrieverFactoryV2SkhynixProxyHostname
            elif input_binding == SAMSUNG_OVERLAY_INPUT_BINDING:
                factory_type = LiveNetworkRetrieverFactoryV2SamsungOverlayProxyHostname
            else:
                factory_type = LiveNetworkRetrieverFactory
            retriever_factory = factory_type(
                workspace,
                repository=repository,
                source_config_path=source_config,
                network_profile_path=network_profile,
                clock=service.clock,
                route_budget_ledger=budget_ledger,
            )
        elif direct_live:
            retriever_factory = DirectLiveRetrieverFactory(
                workspace,
                repository=repository,
                clock=service.clock,
                robots_allow_missing_404=eff_allow_404,
                robots_retry_on_5xx=eff_retry_5xx,
            )
        else:
            retriever_factory = OfflineFixtureRetrieverFactory(
                workspace,
                repository=repository,
                fixture_path=fixture,
                clock=service.clock,
                robots_allow_missing_404=eff_allow_404,
                robots_retry_on_5xx=eff_retry_5xx,
            )
        worker = AutomationWorker(
            repository,
            retriever_factory=retriever_factory,
            owner=owner,
            clock=service.clock,
            enforce_window_start_gate=reject_catch_up_windows,
            window_start_deadline_seconds=window_start_deadline_seconds,
            expected_window_schedule_id=expected_window_schedule_id,
            expected_window_utc=expected_window_utc,
        )
        if not once:
            previous_handlers = _install_serve_signal_handlers(stop_event, output_json=output_json)
        with workspace_owner_lock(workspace, timeout=0.05):
            if once:
                results = service.tick()
                worker_summary = worker.run_once()
                if observation_log is not None:
                    observation_log.record(
                        "manual_once_tick",
                        created_window_count=sum(result.created_window_count for result in results),
                        window_ids=[
                            window.window_id for result in results for window in result.windows
                        ],
                    )
                value: dict[str, object] = {
                    "status": "ok",
                    "mode": "once",
                    "results": [result.model_dump() for result in results],
                    "worker": worker_summary.model_dump(mode="json"),
                    "retrieval": retriever_factory.evidence()
                    if hasattr(retriever_factory, "evidence")
                    else {"mode": "offline_fixture"},
                }
            else:
                if output_json:
                    sys.stderr.write(json.dumps({"event": "ready", "mode": "serve"}) + "\n")
                served = DaemonLifecycleService(
                    repository,
                    service,
                    owner=owner,
                ).run(
                    stop_event=stop_event,
                    poll_interval_seconds=poll_interval_seconds,
                    jitter_seconds=jitter_seconds,
                    worker=worker,
                    runtime_observation_sink=(
                        observation_log.record if observation_log is not None else None
                    ),
                    reject_catch_up_windows=reject_catch_up_windows,
                    expected_window_schedule_id=expected_window_schedule_id,
                    expected_window_utc=expected_window_utc,
                    window_start_deadline_seconds=window_start_deadline_seconds,
                    measurement_end_utc=measurement_end_utc,
                )
                close_route_budget = served.stop_reason != "requested"
                value = {
                    "status": "stopped",
                    "mode": "serve",
                    **served.model_dump(),
                    "retrieval": retriever_factory.evidence()
                    if hasattr(retriever_factory, "evidence")
                    else {"mode": "offline_fixture"},
                }
    except WorkspaceBusyError as exc:
        _error_output(
            {"status": "busy", "message": str(exc)},
            as_json=output_json,
            exit_code=ExitCode.WORKSPACE_BUSY,
        )
    except AutomationRepositoryBusyError as exc:
        _error_output(
            {"status": "busy", "message": str(exc)},
            as_json=output_json,
            exit_code=ExitCode.WORKSPACE_BUSY,
        )
    except (
        AutomationRepositoryError,
        SchedulerServiceError,
        ScheduleTriggerError,
        OSError,
        ValueError,
    ) as exc:
        fatal_route_budget_stop = True
        _error_output(
            {"status": "rejected", "message": str(exc)},
            as_json=output_json,
            exit_code=ExitCode.REJECTED,
        )
    except KeyboardInterrupt:
        _error_output(
            {"status": "interrupted", "message": "Automation serve interrupted"},
            as_json=output_json,
            exit_code=ExitCode.USER_INTERRUPT,
        )
    finally:
        _restore_serve_signal_handlers(previous_handlers)
        if retriever_factory is not None and hasattr(retriever_factory, "close"):
            retriever_factory.close()
        if budget_ledger is not None and (close_route_budget or fatal_route_budget_stop):
            budget_ledger.close()
            if observation_log is not None:
                observation_log.record(
                    "route_budget_closed",
                    summary=budget_ledger.summary(),
                )
        if repository is not None:
            repository.close()
    if output_json:
        _emit(value, as_json=True)
    else:
        console.print("[green]Automation serve stopped.[/green]")
    raise typer.Exit(ExitCode.SUCCESS)


def automation_evidence_command(
    ctx: typer.Context,
    schedule_id: str = typer.Option(..., "--schedule-id"),
    source_config: Path = typer.Option(..., "--source-config"),
    network_profile: Path = typer.Option(..., "--network-profile"),
    implementation_commit: str | None = typer.Option(
        None,
        "--implementation-commit",
        help="Frozen implementation commit; omitted values remain UNVERIFIED.",
    ),
    out: Path | None = typer.Option(
        None,
        "--out",
        help="Optional JSON file; exporting does not mutate the automation database.",
    ),
    as_json: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Export observed W8 status without creating windows or calling the network."""
    workspace = _workspace(ctx)
    output_json = _is_json(ctx, as_json)
    repository: SqlAlchemyAutomationRepository | None = None
    try:
        repository = _repository(workspace)
        evidence = export_w8_evidence(
            repository,
            schedule_id=schedule_id,
            source_config_path=source_config,
            network_profile_path=network_profile,
            implementation_commit=implementation_commit,
        )
        written: str | None = None
        if out is not None:
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(
                json.dumps(evidence, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            written = str(out)
    except (AutomationRepositoryError, OSError, ValueError) as exc:
        _error_output(
            {"status": "rejected", "message": str(exc)},
            as_json=output_json,
            exit_code=ExitCode.REJECTED,
        )
    finally:
        if repository is not None:
            repository.close()
    payload: dict[str, object] = {"status": "ok", "evidence": evidence}
    if written is not None:
        payload["path"] = written
    if output_json:
        _emit(payload, as_json=True)
    else:
        console.print_json(json.dumps(payload, ensure_ascii=False))
    raise typer.Exit(ExitCode.SUCCESS)
