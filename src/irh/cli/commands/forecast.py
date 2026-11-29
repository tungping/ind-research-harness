"""Forecast Ledger command-line interface."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import NoReturn

import typer
from pydantic import ValidationError
from rich.console import Console
from rich.table import Table

from irh.application.forecast_adjudication import (
    ForecastAdjudicationError,
    ForecastAdjudicator,
)
from irh.application.forecast_ledger import (
    ForecastLedger,
    ForecastLedgerError,
    ForecastMutationResult,
)
from irh.application.state_authority import StateAuthorityError
from irh.application.wp0_bea_pce_forecast import (
    WP0BEAPCEForecastBlocked,
    WP0BEAPCEForecastService,
)
from irh.application.wp0_fomc_forecast import (
    WP0FOMCForecastBlocked,
    WP0FOMCForecastService,
)
from irh.contracts.canonical import CanonicalRevision
from irh.contracts.diff import CommitDisposition, CommitOutcome
from irh.contracts.forecast import (
    ForecastAdjudication,
    ForecastAdjudicationRequest,
    ForecastRecordRequest,
)
from irh.domain.common import ExitCode

console = Console(stderr=False)
err_console = Console(stderr=True)


def forecast_record_command(ctx: typer.Context, request_file: Path) -> None:
    """Record one scoreable forecast from a validated JSON request."""

    request = _read_request(request_file)
    ledger = _open_ledger(ctx)
    try:
        result = ledger.record(request)
    except (ForecastLedgerError, StateAuthorityError) as exc:
        _fail(exc)
    finally:
        ledger.close()
    _emit_mutation(ctx, result)


def forecast_wp0_fomc_once_command(
    ctx: typer.Context,
    preflight_receipt: Path = typer.Option(
        ...,
        "--preflight-receipt",
        help="The one-use receipt that activated the frozen WP0 PolicyVersion 1.1.",
    ),
) -> None:
    """Create the single authorized prospective FOMC forecast."""

    workspace = ctx.obj.get("workspace")
    if workspace is None:
        err_console.print("[red]Workspace must be specified via --workspace.[/red]")
        raise typer.Exit(ExitCode.USAGE_ERROR)
    try:
        result = WP0FOMCForecastService(Path(workspace)).run_once(preflight_receipt)
    except WP0FOMCForecastBlocked as exc:
        payload = {"status": "blocked", "blocker": exc.blocker, "message": str(exc)}
        if ctx.obj.get("json", False):
            _write_json(payload)
        else:
            err_console.print(f"[yellow]{exc.blocker}: {exc}[/yellow]")
        raise typer.Exit(ExitCode.REJECTED) from None

    _write_json({"status": "ok", **result})


def forecast_wp0_bea_pce_once_command(
    ctx: typer.Context,
    preflight_receipt: Path = typer.Option(
        ...,
        "--preflight-receipt",
        help="The exact-package receipt for the single prospective BEA PCE attempt.",
    ),
) -> None:
    """Create the single authorized prospective BEA PCE forecast."""

    workspace = ctx.obj.get("workspace")
    if workspace is None:
        err_console.print("[red]Workspace must be specified via --workspace.[/red]")
        raise typer.Exit(ExitCode.USAGE_ERROR)
    try:
        result = WP0BEAPCEForecastService(Path(workspace)).run_once(preflight_receipt)
    except WP0BEAPCEForecastBlocked as exc:
        payload = {"status": "blocked", "blocker": exc.blocker, "message": str(exc)}
        if ctx.obj.get("json", False):
            _write_json(payload)
        else:
            err_console.print(f"[yellow]{exc.blocker}: {exc}[/yellow]")
        raise typer.Exit(ExitCode.REJECTED) from None

    _write_json({"status": "ok", **result})


def forecast_revise_command(
    ctx: typer.Context,
    forecast_id: str,
    request_file: Path,
    reason: str = typer.Option(..., "--reason", "-r", help="Why the forecast is revised."),
) -> None:
    """Create a new forecast Claim that supersedes an open forecast."""

    request = _read_request(request_file)
    ledger = _open_ledger(ctx)
    try:
        result = ledger.revise(forecast_id, request, reason=reason)
    except (ForecastLedgerError, StateAuthorityError) as exc:
        _fail(exc)
    finally:
        ledger.close()
    _emit_mutation(ctx, result)


def forecast_list_command(ctx: typer.Context) -> None:
    """List current scoreable forecasts."""

    ledger = _open_ledger(ctx)
    try:
        revisions = ledger.list_forecasts()
    finally:
        ledger.close()
    _emit_revisions(ctx, revisions, title="Forecast Ledger")


def forecast_unresolved_command(ctx: typer.Context) -> None:
    """List due forecasts without a resolved outcome label."""

    ledger = _open_ledger(ctx)
    try:
        revisions = ledger.unresolved()
    finally:
        ledger.close()
    _emit_revisions(ctx, revisions, title="Unresolved Forecasts")


def forecast_history_command(ctx: typer.Context, forecast_id: str) -> None:
    """Show every immutable revision/event for a forecast."""

    ledger = _open_ledger(ctx)
    try:
        revisions = ledger.get_history(forecast_id)
    except ForecastLedgerError as exc:
        _fail(exc)
    finally:
        ledger.close()
    as_json = bool(ctx.obj.get("json", False))
    if as_json:
        _write_json([revision.model_dump(mode="json") for revision in revisions])
    else:
        table = Table(title=f"Forecast History: {forecast_id}")
        table.add_column("Revision", justify="right")
        table.add_column("Validity")
        table.add_column("Ledger status")
        table.add_column("Event")
        table.add_column("Reason")
        for revision in revisions:
            data = revision.payload.get("forecast_ledger", {})
            table.add_row(
                str(revision.revision),
                revision.validity.value,
                str(data.get("status", "")),
                str(data.get("event_kind", "")),
                str(data.get("event_reason") or revision.retraction_reason or ""),
            )
        console.print(table)


def forecast_mark_due_command(
    ctx: typer.Context,
    forecast_id: str,
    idempotency_key: str = typer.Option(..., "--idempotency-key", help="Stable event key."),
    reason: str = typer.Option(..., "--reason", "-r", help="Why the forecast is marked due."),
) -> None:
    """Append a due event only after the registered horizon has ended."""

    ledger = _open_ledger(ctx)
    try:
        outcome = ledger.mark_due(
            forecast_id,
            idempotency_key=idempotency_key,
            reason=reason,
        )
    except (ForecastLedgerError, StateAuthorityError) as exc:
        _fail(exc)
    finally:
        ledger.close()
    _emit_outcome(ctx, forecast_id, outcome)


def forecast_void_command(
    ctx: typer.Context,
    forecast_id: str,
    idempotency_key: str = typer.Option(..., "--idempotency-key", help="Stable event key."),
    reason: str = typer.Option(..., "--reason", "-r", help="Why the forecast is voided."),
) -> None:
    """Void a forecast without deleting its canonical history."""

    ledger = _open_ledger(ctx)
    try:
        outcome = ledger.void(
            forecast_id,
            idempotency_key=idempotency_key,
            reason=reason,
        )
    except (ForecastLedgerError, StateAuthorityError) as exc:
        _fail(exc)
    finally:
        ledger.close()
    _emit_outcome(ctx, forecast_id, outcome)


def forecast_adjudicate_command(ctx: typer.Context, request_file: Path) -> None:
    """Append a versioned outcome label from registered evidence."""

    request = _read_adjudication_request(request_file)
    adjudicator = _open_adjudicator(ctx)
    try:
        record = adjudicator.adjudicate(request)
    except (ForecastAdjudicationError, OSError) as exc:
        _fail(exc)
    finally:
        adjudicator.close()
    _emit_adjudication(ctx, [record], title="Forecast Adjudication")


def forecast_label_history_command(ctx: typer.Context, forecast_id: str) -> None:
    """Show every retained label version for one forecast."""

    adjudicator = _open_adjudicator(ctx)
    try:
        records = adjudicator.history(forecast_id)
    finally:
        adjudicator.close()
    _emit_adjudication(ctx, records, title=f"Forecast Labels: {forecast_id}")


def forecast_resolved_command(ctx: typer.Context) -> None:
    """List current HIT/MISS/MIXED labels included in the resolved denominator."""

    adjudicator = _open_adjudicator(ctx)
    try:
        records = adjudicator.resolved_denominator()
    finally:
        adjudicator.close()
    _emit_adjudication(ctx, records, title="Resolved Forecast Denominator")


def _open_ledger(ctx: typer.Context) -> ForecastLedger:
    workspace = ctx.obj.get("workspace")
    if not workspace:
        _fail("Workspace must be specified via --workspace.")
    return ForecastLedger(Path(workspace))


def _open_adjudicator(ctx: typer.Context) -> ForecastAdjudicator:
    workspace = ctx.obj.get("workspace")
    if not workspace:
        _fail("Workspace must be specified via --workspace.")
    return ForecastAdjudicator(Path(workspace))


def _read_request(path: Path) -> ForecastRecordRequest:
    try:
        content = path.read_text(encoding="utf-8")
    except OSError as exc:
        _fail(f"Cannot read forecast request '{path}': {exc}")
    try:
        return ForecastRecordRequest.model_validate_json(content)
    except ValidationError as exc:
        _fail(f"Forecast request is invalid: {exc}")


def _read_adjudication_request(path: Path) -> ForecastAdjudicationRequest:
    try:
        content = path.read_text(encoding="utf-8")
    except OSError as exc:
        _fail(f"Cannot read adjudication request '{path}': {exc}")
    try:
        return ForecastAdjudicationRequest.model_validate_json(content)
    except ValidationError as exc:
        _fail(f"Forecast adjudication request is invalid: {exc}")


def _emit_adjudication(
    ctx: typer.Context,
    records: list[ForecastAdjudication],
    *,
    title: str,
) -> None:
    if ctx.obj.get("json", False):
        _write_json([record.model_dump(mode="json") for record in records])
        return
    table = Table(title=f"{title} ({len(records)})")
    table.add_column("Forecast ID")
    table.add_column("Label version", justify="right")
    table.add_column("Label")
    table.add_column("Adjudicated at")
    table.add_column("Evidence")
    for record in records:
        table.add_row(
            record.forecast_id,
            str(record.label_version),
            record.label.value,
            record.adjudicated_at.isoformat(),
            str(len(record.evidence)),
        )
    console.print(table)


def _emit_mutation(ctx: typer.Context, result: ForecastMutationResult) -> None:
    _emit(
        ctx,
        {
            "forecast_id": result.forecast_id,
            "outcome": result.outcome.model_dump(mode="json"),
        },
        result.outcome,
    )


def _emit_outcome(ctx: typer.Context, forecast_id: str, outcome: CommitOutcome) -> None:
    _emit(
        ctx,
        {"forecast_id": forecast_id, "outcome": outcome.model_dump(mode="json")},
        outcome,
    )


def _emit(ctx: typer.Context, result: dict[str, object], outcome: CommitOutcome) -> None:
    if ctx.obj.get("json", False):
        _write_json(result)
    else:
        console.print(f"Forecast: {result['forecast_id']}")
        console.print(f"Result: {outcome.disposition.value}")
        if outcome.commit_id:
            console.print(f"Commit: {outcome.commit_id}")
    if outcome.disposition == CommitDisposition.CONFLICT:
        raise typer.Exit(ExitCode.CONFLICT)
    if outcome.disposition == CommitDisposition.REJECTED:
        raise typer.Exit(ExitCode.REJECTED)


def _emit_revisions(
    ctx: typer.Context,
    revisions: list[CanonicalRevision],
    *,
    title: str,
) -> None:
    if ctx.obj.get("json", False):
        _write_json([revision.model_dump(mode="json") for revision in revisions])
        return
    table = Table(title=f"{title} ({len(revisions)})")
    table.add_column("Forecast ID")
    table.add_column("Revision", justify="right")
    table.add_column("Status")
    table.add_column("Horizon end")
    table.add_column("Statement")
    for revision in revisions:
        data = revision.payload["forecast_ledger"]
        table.add_row(
            revision.object_id,
            str(revision.revision),
            data["status"],
            data["terms"]["horizon_end"],
            str(revision.payload.get("statement", "")),
        )
    console.print(table)


def _write_json(value: object) -> None:
    sys.stdout.write(json.dumps(value, indent=2, ensure_ascii=False) + "\n")


def _fail(error: Exception | str) -> NoReturn:
    err_console.print(f"[red]Error: {error}[/red]")
    raise typer.Exit(ExitCode.REJECTED)
