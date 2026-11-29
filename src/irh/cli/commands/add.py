"""CLI command for 'irh add <file_or_dir>' (v0.5 Porcelain Zero-Manifest Material Ingestion)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from irh.application.quick_add import quick_add_materials
from irh.domain.common import ExitCode

console = Console(stderr=False)
err_console = Console(stderr=True)


def add_command(
    ctx: typer.Context,
    target: str = typer.Argument(
        ...,
        help="Local file (.txt, .md, .html, .pdf, .csv, .xml), directory, or HTTP/HTTPS URL to ingest.",
    ),
    publisher: str = typer.Option(
        "Local Research Inbox",
        "--publisher",
        "-p",
        help="Publisher or source organization name.",
    ),
    published_at: str | None = typer.Option(
        None,
        "--date",
        "--published-at",
        "-d",
        help="Publication date/timestamp (e.g. 2026-10-18); defaults to file mtime date.",
    ),
    identity_key: str | None = typer.Option(
        None,
        "--identity-key",
        "-k",
        help="Stable source identity key (re-adding with same key creates a new revision).",
    ),
    title: str | None = typer.Option(
        None,
        "--title",
        "-t",
        help="Optional canonical locator / title for a single file.",
    ),
    data_period: str | None = typer.Option(
        None,
        "--period",
        help="Optional reporting period (e.g. 2026-Q3).",
    ),
    recursive: bool = typer.Option(
        True,
        "--recursive/--no-recursive",
        help="Recursively scan subdirectories when target is a directory.",
    ),
    as_json: bool = typer.Option(False, "--json", help="Output JSON format."),
) -> None:
    """Add a local file or directory of documents directly into the workspace CAS & snapshot store."""
    workspace_path: Path | None = ctx.obj.get("workspace")
    is_json = as_json or ctx.obj.get("json", False)

    if workspace_path is None:
        msg = (
            "No active IRH workspace found. Pass --workspace <path>, cd into an initialized "
            "workspace directory, or set 'irh config set default_workspace <path>'."
        )
        if is_json:
            sys.stdout.write(json.dumps({"status": "NO_WORKSPACE", "error": msg}) + "\n")
        else:
            err_console.print(f"[red]Error: {msg}[/red]")
        raise typer.Exit(ExitCode.USAGE_ERROR)

    try:
        result = quick_add_materials(
            workspace_path=Path(workspace_path),
            target_path=target,
            publisher=publisher,
            published_at=published_at,
            identity_key=identity_key,
            title=title,
            data_period=data_period,
            recursive=recursive,
        )
    except Exception as exc:
        if is_json:
            sys.stdout.write(
                json.dumps({"status": "ERROR", "error": str(exc)}, ensure_ascii=False) + "\n"
            )
        else:
            err_console.print(f"[red]Add failed: {exc}[/red]")
        raise typer.Exit(ExitCode.REJECTED) from exc

    if is_json:
        sys.stdout.write(
            json.dumps(result.model_dump(mode="json"), ensure_ascii=False, indent=2, sort_keys=True)
            + "\n"
        )
        if result.failed_sources > 0:
            raise typer.Exit(ExitCode.REJECTED)
        raise typer.Exit(ExitCode.SUCCESS)

    console.print(
        f"[bold green]Added {result.successful_sources}/{result.total_files} material(s)[/bold green] "
        f"into workspace ({result.total_observations} observations extracted)."
    )
    table = Table(show_header=True, header_style="bold")
    table.add_column("File", style="cyan")
    table.add_column("Status")
    table.add_column("Source ID", style="green")
    table.add_column("Snapshot ID", style="magenta")
    table.add_column("Observations", justify="right")

    for item in result.ingest_result.items:
        st_fmt = "[green]OK[/green]" if item.status == "ok" else f"[red]FAILED ({item.error})[/red]"
        table.add_row(
            item.path,
            st_fmt,
            str(item.source_id or "-"),
            str(item.snapshot_id or "-"),
            str(item.observation_count),
        )
    console.print(table)

    if result.failed_sources > 0:
        raise typer.Exit(ExitCode.REJECTED)
    raise typer.Exit(ExitCode.SUCCESS)
