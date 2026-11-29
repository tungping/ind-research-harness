"""Implementation of irh ingest command."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from irh.application.ingest import ingest_manifest
from irh.application.saved_content_ingest import SavedContentRejected, ingest_saved_content
from irh.domain.common import ExitCode
from irh.infrastructure.persistence.lock import WorkspaceBusyError

console = Console(stderr=False)
err_console = Console(stderr=True)


def ingest_command(
    ctx: typer.Context,
    manifest: Path = typer.Option(..., "--manifest", "-m", help="Path to source-manifest.json"),
    json_output: bool = typer.Option(False, "--json", help="Output in JSON format."),
    saved_content: bool = typer.Option(False, "--saved-content", help="Archive saved HTML/XML into acquisition staging; no research."),
) -> None:
    """Ingest local source files described by a manifest."""
    workspace_path = ctx.obj.get("workspace")
    if not workspace_path:
        err_console.print("[red]Error: Workspace must be specified via --workspace.[/red]")
        sys.exit(ExitCode.USAGE_ERROR)

    ws_dir = Path(workspace_path)
    as_json = json_output or ctx.obj.get("json", False)

    try:
        if saved_content:
            saved = ingest_saved_content(ws_dir, manifest)
            sys.stdout.write(json.dumps(saved, indent=2) + "\n")
            sys.exit(ExitCode.SUCCESS)
        res = ingest_manifest(ws_dir, manifest)
    except SavedContentRejected as exc:
        sys.stdout.write(json.dumps(exc.result, indent=2) + "\n")
        sys.exit(ExitCode.REJECTED)
    except WorkspaceBusyError as exc:
        if as_json:
            sys.stdout.write(json.dumps({"status": "busy", "message": str(exc)}) + "\n")
        else:
            err_console.print(f"[red]Workspace busy: {exc}[/red]")
        sys.exit(ExitCode.WORKSPACE_BUSY)
    except Exception as exc:
        if as_json:
            sys.stdout.write(json.dumps({"status": "error", "message": str(exc)}) + "\n")
        else:
            err_console.print(f"[red]Ingest failed: {exc}[/red]")
        sys.exit(ExitCode.REJECTED)

    if as_json:
        sys.stdout.write(json.dumps(res.model_dump(), indent=2) + "\n")
    else:
        table = Table(title=f"Manifest Ingestion Summary ({res.manifest_id})", show_header=True)
        table.add_column("Source Path", style="cyan")
        table.add_column("Status", style="bold")
        table.add_column("Observations")
        table.add_column("Error / Details")

        for itm in res.items:
            status_style = "green" if itm.status == "ok" else "red"
            table.add_row(
                itm.path,
                f"[{status_style}]{itm.status}[/{status_style}]",
                str(itm.observation_count),
                itm.error or "Extracted successfully",
            )
        console.print(table)
        console.print(
            f"Total: {res.total_sources}, Successful: [green]{res.successful_sources}[/green], "
            f"Failed: [red]{res.failed_sources}[/red], Observations: {res.total_observations}"
        )

    sys.exit(ExitCode.SUCCESS if res.failed_sources == 0 else ExitCode.REJECTED)
