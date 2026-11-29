"""W5 recovery, incident, outbox and service-template CLI commands."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import typer

from irh.application.recovery import FileOutboxNotifier, NotificationDeliveryError
from irh.application.service_templates import ServicePlatform, write_service_template
from irh.cli.commands.automation import _is_json, _workspace
from irh.contracts.automation import NotificationEvent
from irh.domain.common import ExitCode
from irh.infrastructure.persistence.automation_repository import (
    SqlAlchemyAutomationRepository,
)
from irh.ports.automation import (
    AutomationConflictError,
    AutomationNotFoundError,
    AutomationRepositoryBusyError,
    AutomationRepositoryError,
)
from irh.ports.clock import SystemClock


def _emit(value: object, *, as_json: bool) -> None:
    if as_json:
        if isinstance(value, dict) and "schema_version" not in value:
            value = {"schema_version": "mvp-0.2", **value}
        sys.stdout.write(json.dumps(value, indent=2, ensure_ascii=False) + "\n")


def automation_incidents_list_command(
    ctx: typer.Context,
    recovery_status: str | None = typer.Option(None, "--status"),
    as_json: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """List durable incidents without deleting or resolving failures."""
    workspace = _workspace(ctx)
    output_json = _is_json(ctx, as_json)
    repository: SqlAlchemyAutomationRepository | None = None
    try:
        repository = SqlAlchemyAutomationRepository(workspace)
        incidents = repository.list_incidents(recovery_status=recovery_status)
    except AutomationRepositoryBusyError as exc:
        _emit({"status": "busy", "message": str(exc)}, as_json=output_json)
        raise typer.Exit(ExitCode.WORKSPACE_BUSY) from None
    except AutomationRepositoryError as exc:
        _emit({"status": "rejected", "message": str(exc)}, as_json=output_json)
        raise typer.Exit(ExitCode.REJECTED) from None
    finally:
        if repository is not None:
            repository.close()
    _emit(
        {
            "status": "ok",
            "incidents": [incident.model_dump(mode="json") for incident in incidents],
        },
        as_json=output_json,
    )
    if not output_json:
        typer.echo(f"incidents={len(incidents)}")
    raise typer.Exit(ExitCode.SUCCESS)


def automation_incident_ack_command(
    ctx: typer.Context,
    incident_id: str = typer.Argument(...),
    acknowledged_by: str | None = typer.Option(None, "--by"),
    as_json: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Acknowledge one incident while preserving its recovery status."""
    workspace = _workspace(ctx)
    output_json = _is_json(ctx, as_json)
    repository: SqlAlchemyAutomationRepository | None = None
    try:
        repository = SqlAlchemyAutomationRepository(workspace)
        incident = repository.acknowledge_incident(
            incident_id,
            acknowledged_at=SystemClock().now_iso(),
            acknowledged_by=acknowledged_by,
        )
    except AutomationNotFoundError as exc:
        _emit({"status": "not_found", "message": str(exc)}, as_json=output_json)
        raise typer.Exit(ExitCode.REJECTED) from None
    except AutomationConflictError as exc:
        _emit({"status": "conflict", "message": str(exc)}, as_json=output_json)
        raise typer.Exit(ExitCode.CONFLICT) from None
    except AutomationRepositoryBusyError as exc:
        _emit({"status": "busy", "message": str(exc)}, as_json=output_json)
        raise typer.Exit(ExitCode.WORKSPACE_BUSY) from None
    except AutomationRepositoryError as exc:
        _emit({"status": "rejected", "message": str(exc)}, as_json=output_json)
        raise typer.Exit(ExitCode.REJECTED) from None
    finally:
        if repository is not None:
            repository.close()
    _emit({"status": "ok", "incident": incident.model_dump(mode="json")}, as_json=output_json)
    if not output_json:
        typer.echo(f"acknowledged={incident.incident_id}")
    raise typer.Exit(ExitCode.SUCCESS)


def automation_outbox_list_command(
    ctx: typer.Context,
    delivery_state: str | None = typer.Option(None, "--state"),
    as_json: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """List local notification events and their delivery attempts."""
    workspace = _workspace(ctx)
    output_json = _is_json(ctx, as_json)
    repository: SqlAlchemyAutomationRepository | None = None
    try:
        repository = SqlAlchemyAutomationRepository(workspace)
        states = {delivery_state} if delivery_state else None
        events = repository.list_notifications(delivery_states=states)
    except AutomationRepositoryBusyError as exc:
        _emit({"status": "busy", "message": str(exc)}, as_json=output_json)
        raise typer.Exit(ExitCode.WORKSPACE_BUSY) from None
    except AutomationRepositoryError as exc:
        _emit({"status": "rejected", "message": str(exc)}, as_json=output_json)
        raise typer.Exit(ExitCode.REJECTED) from None
    finally:
        if repository is not None:
            repository.close()
    _emit(
        {"status": "ok", "events": [event.model_dump(mode="json") for event in events]},
        as_json=output_json,
    )
    if not output_json:
        typer.echo(f"events={len(events)}")
    raise typer.Exit(ExitCode.SUCCESS)


def automation_outbox_retry_command(
    ctx: typer.Context,
    event_id: str | None = typer.Argument(None),
    force: bool = typer.Option(
        False, "--force", help="Ignore next_attempt_at for this local retry."
    ),
    as_json: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Retry pending/failed local file deliveries only."""
    workspace = _workspace(ctx)
    output_json = _is_json(ctx, as_json)
    repository: SqlAlchemyAutomationRepository | None = None
    try:
        repository = SqlAlchemyAutomationRepository(workspace)
        notifier = FileOutboxNotifier(workspace, repository)
        selected: list[NotificationEvent | None] = []
        if event_id is not None:
            event = repository.get_notification(event_id)
            if event is None:
                raise AutomationNotFoundError(f"Notification event '{event_id}' does not exist")
            selected.append(event)
        else:
            selected.extend(repository.list_notifications(delivery_states={"pending", "failed"}))
        events = [event for event in selected if event is not None]
        results = [notifier.deliver(event, force=force) for event in events]
    except AutomationNotFoundError as exc:
        _emit({"status": "not_found", "message": str(exc)}, as_json=output_json)
        raise typer.Exit(ExitCode.REJECTED) from None
    except NotificationDeliveryError as exc:
        _emit({"status": "rejected", "message": str(exc)}, as_json=output_json)
        raise typer.Exit(ExitCode.REJECTED) from None
    except AutomationRepositoryBusyError as exc:
        _emit({"status": "busy", "message": str(exc)}, as_json=output_json)
        raise typer.Exit(ExitCode.WORKSPACE_BUSY) from None
    except AutomationRepositoryError as exc:
        _emit({"status": "rejected", "message": str(exc)}, as_json=output_json)
        raise typer.Exit(ExitCode.REJECTED) from None
    finally:
        if repository is not None:
            repository.close()
    failed = [event for event in results if event.delivery_state.value == "failed"]
    status = "partial" if failed else "ok"
    _emit(
        {
            "status": status,
            "attempted_count": len(results),
            "failed_count": len(failed),
            "events": [event.model_dump(mode="json") for event in results],
        },
        as_json=output_json,
    )
    if not output_json:
        typer.echo(f"outbox_retry={len(results)} failed={len(failed)}")
    raise typer.Exit(ExitCode.REJECTED if failed else ExitCode.SUCCESS)


def automation_metrics_command(
    ctx: typer.Context,
    from_date: str | None = typer.Option(None, "--from"),
    to_date: str | None = typer.Option(None, "--to"),
    as_json: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Read metrics with an explicit range filter and preserved denominators."""
    workspace = _workspace(ctx)
    output_json = _is_json(ctx, as_json)
    if from_date is not None and to_date is not None and from_date > to_date:
        _emit(
            {"status": "rejected", "message": "--from must not be later than --to"},
            as_json=output_json,
        )
        raise typer.Exit(ExitCode.REJECTED)
    repository: SqlAlchemyAutomationRepository | None = None
    try:
        repository = SqlAlchemyAutomationRepository(workspace)
        metrics = repository.list_metrics()
    except AutomationRepositoryBusyError as exc:
        _emit({"status": "busy", "message": str(exc)}, as_json=output_json)
        raise typer.Exit(ExitCode.WORKSPACE_BUSY) from None
    except AutomationRepositoryError as exc:
        _emit({"status": "rejected", "message": str(exc)}, as_json=output_json)
        raise typer.Exit(ExitCode.REJECTED) from None
    finally:
        if repository is not None:
            repository.close()
    selected = [
        metric
        for metric in metrics
        if (from_date is None or metric.window_or_range >= from_date)
        and (to_date is None or metric.window_or_range <= to_date)
    ]
    _emit(
        {"status": "ok", "metrics": [metric.model_dump(mode="json") for metric in selected]},
        as_json=output_json,
    )
    if not output_json:
        typer.echo(f"metrics={len(selected)}")
    raise typer.Exit(ExitCode.SUCCESS)


def automation_service_render_command(
    ctx: typer.Context,
    platform: ServicePlatform = typer.Option(..., "--platform"),
    out: Path = typer.Option(..., "--out"),
    as_json: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Generate a portable user-service template without installing it."""
    output_json = _is_json(ctx, as_json)
    try:
        written = write_service_template(platform, out)
    except (OSError, ValueError) as exc:
        _emit({"status": "rejected", "message": str(exc)}, as_json=output_json)
        raise typer.Exit(ExitCode.REJECTED) from None
    _emit(
        {
            "status": "ok",
            "platform": platform.value,
            "path": str(written),
            "installed": False,
            "started": False,
        },
        as_json=output_json,
    )
    if not output_json:
        typer.echo(f"rendered={written}")
    raise typer.Exit(ExitCode.SUCCESS)
