"""Record and inspect evidence-linked research failure attributions."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import NoReturn

import typer
from pydantic import ValidationError

from irh.application.failure_attribution import (
    FailureAttributionError,
    FailureAttributionLedger,
)
from irh.contracts.failure_attribution import FailureAttributionRequest, FailureCategory
from irh.domain.common import ExitCode


def failure_record_command(ctx: typer.Context, request_file: Path) -> None:
    """Append one Failure Record from a validated JSON request."""

    try:
        request = FailureAttributionRequest.model_validate_json(
            request_file.read_text(encoding="utf-8")
        )
    except (OSError, ValidationError) as exc:
        _fail(ctx, f"Failure attribution request is invalid: {exc}")
    ledger = _open_ledger(ctx)
    try:
        record = ledger.record(request)
    except FailureAttributionError as exc:
        _fail(ctx, str(exc))
    finally:
        ledger.close()
    if _json_enabled(ctx):
        _write_json({"status": "ok", "record": record.model_dump(mode="json")})
    else:
        category = (
            record.primary_cause.category.value
            if record.primary_cause is not None
            else FailureCategory.UNATTRIBUTED.value
        )
        typer.echo(f"failure_id={record.failure_id} revision={record.revision} category={category}")


def failure_show_command(
    ctx: typer.Context,
    run_id: str,
    category: str | None = typer.Option(None, "--category"),
    include_history: bool = typer.Option(False, "--history"),
) -> None:
    """Show current Failure Records, Run outcome, and recomputed denominator."""

    try:
        selected_category = FailureCategory(category) if category is not None else None
    except ValueError:
        _fail(ctx, f"Unknown failure category '{category}'.")
    ledger = _open_ledger(ctx)
    try:
        view = ledger.read_run(
            run_id,
            category=selected_category,
            include_history=include_history,
        )
    except FailureAttributionError as exc:
        _fail(ctx, str(exc))
    finally:
        ledger.close()
    payload = {"status": "ok", **view.model_dump(mode="json")}
    if _json_enabled(ctx):
        _write_json(payload)
    else:
        typer.echo(
            f"run_id={view.run_id} resolution={view.run_resolution or 'UNKNOWN'} "
            f"failure_denominator={view.summary.denominator} "
            f"unattributed={view.summary.unattributed_count}"
        )
        for record in view.records:
            primary = (
                record.primary_cause.category.value
                if record.primary_cause is not None
                else FailureCategory.UNATTRIBUTED.value
            )
            typer.echo(f"{record.failure_id} revision={record.revision} primary={primary}")


def _open_ledger(ctx: typer.Context) -> FailureAttributionLedger:
    workspace = ctx.obj.get("workspace")
    if not workspace:
        _fail(ctx, "Workspace must be specified via --workspace.")
    return FailureAttributionLedger(Path(workspace))


def _json_enabled(ctx: typer.Context) -> bool:
    return bool(ctx.obj.get("json", False))


def _write_json(value: object) -> None:
    sys.stdout.write(json.dumps(value, indent=2, ensure_ascii=False) + "\n")


def _fail(ctx: typer.Context, message: str) -> NoReturn:
    if _json_enabled(ctx):
        _write_json({"status": "rejected", "message": message})
    else:
        typer.echo(f"Error: {message}", err=True)
    raise typer.Exit(ExitCode.REJECTED)
