"""Implementation of irh scan command."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from irh.application.scan import scan_inbox
from irh.domain.common import ExitCode

console = Console(stderr=False)
err_console = Console(stderr=True)


def scan_command(
    ctx: typer.Context,
    inbox: Path | None = typer.Option(
        None, "--inbox", help="Path to inbox directory (defaults to workspace/inbox)"
    ),
    as_of: str | None = typer.Option(None, "--as-of", help="Simulation timestamp cutoff"),
    json_output: bool = typer.Option(False, "--json", help="Output in JSON format."),
) -> None:
    """Scan inbox for new or modified source materials and record coverage."""
    workspace_path = ctx.obj.get("workspace")
    if not workspace_path:
        err_console.print("[red]Error: Workspace must be specified via --workspace.[/red]")
        sys.exit(ExitCode.USAGE_ERROR)

    ws_dir = Path(workspace_path)
    as_json = json_output or ctx.obj.get("json", False)

    try:
        cov = scan_inbox(ws_dir, inbox_dir=inbox, as_of=as_of)
    except Exception as exc:
        if as_json:
            sys.stdout.write(json.dumps({"status": "error", "message": str(exc)}) + "\n")
        else:
            err_console.print(f"[red]Scan failed: {exc}[/red]")
        sys.exit(ExitCode.REJECTED)

    if as_json:
        sys.stdout.write(json.dumps(cov.model_dump(), indent=2) + "\n")
    else:
        table = Table(title=f"Scan Coverage Report ({cov.scan_id})", show_header=True)
        table.add_column("Metric", style="cyan")
        table.add_column("Value", style="bold")

        table.add_row("As Of Timestamp", cov.as_of)
        table.add_row("Enumerated Files", str(cov.enumerated_count))
        table.add_row("Successfully Ingested", f"[green]{cov.successful_count}[/green]")
        table.add_row("Failed Ingestion", f"[red]{cov.failed_count}[/red]")
        table.add_row("Unsupported Files", f"[yellow]{cov.unsupported_count}[/yellow]")
        table.add_row("Observations Created", str(cov.observations_created))

        console.print(table)

    sys.exit(ExitCode.SUCCESS)
