"""CLI command for 'irh status' (v0.5 Porcelain Workspace & Epistemic State Overview)."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from irh import __version__
from irh.application.workspace_status import build_workspace_status
from irh.domain.common import ExitCode

console = Console(stderr=False)
err_console = Console(stderr=True)


def status_command(
    ctx: typer.Context,
    as_json: bool = typer.Option(False, "--json", help="Output JSON format."),
) -> None:
    """Show read-only workspace status, Canonical State version, runs, forecasts, and active model roles."""
    workspace_path: Path | None = ctx.obj.get("workspace")
    resolution_source: str = ctx.obj.get("workspace_source", "explicit")
    is_json = as_json or ctx.obj.get("json", False)

    if workspace_path is None:
        msg = (
            "No active IRH workspace found. Pass --workspace <path>, cd into an initialized "
            "workspace directory, or set 'irh config set default_workspace <path>'."
        )
        if is_json:
            sys.stdout.write(
                json.dumps({"status": "NO_WORKSPACE", "error": msg}, ensure_ascii=False) + "\n"
            )
        else:
            err_console.print(f"[yellow]{msg}[/yellow]")
        raise typer.Exit(ExitCode.USAGE_ERROR)

    try:
        overview = build_workspace_status(Path(workspace_path), resolution_source=resolution_source)
    except (ValueError, OSError, sqlite3.Error) as exc:
        if is_json:
            sys.stdout.write(
                json.dumps({"status": "ERROR", "error": str(exc)}, ensure_ascii=False) + "\n"
            )
        else:
            err_console.print(f"[red]Status error: {exc}[/red]")
        raise typer.Exit(ExitCode.USAGE_ERROR) from exc

    if is_json:
        sys.stdout.write(json.dumps(overview, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
        raise typer.Exit(ExitCode.SUCCESS)

    ws_info = overview["workspace"]
    st_info = overview["state"]
    mat_info = overview["materials"]
    run_info = overview["runs"]
    fc_info = overview["forecasts"]
    mod_info = overview["models"]

    header_text = (
        f"[bold cyan]Workspace:[/bold cyan] {ws_info['path']} "
        f"[dim](resolved via {ws_info['resolution_source']})[/dim]\n"
        f"[bold cyan]Topic ID:[/bold cyan]  {ws_info['topic_id']}  |  "
        f"[bold cyan]Mode:[/bold cyan] {ws_info['mode']}  |  "
        f"[bold cyan]Policy:[/bold cyan] {ws_info['active_policy_id']}"
    )
    console.print(
        Panel(header_text, title=f"IRH v{__version__} Workspace Status", border_style="cyan")
    )

    grid = Table(show_header=True, header_style="bold")
    grid.add_column("Domain", style="cyan", no_wrap=True)
    grid.add_column("Summary Metrics", style="white")

    by_kind = st_info["active_by_kind"]
    val_cnt = st_info["validity_counts"]
    grid.add_row(
        "Canonical State",
        f"[bold green]v{st_info['state_version']}[/bold green] ({st_info['commit_count']} commits) | "
        f"Active: [bold]{by_kind.get('THESIS', 0)}[/bold] Theses, "
        f"[bold]{by_kind.get('CLAIM', 0)}[/bold] Claims, "
        f"[bold]{by_kind.get('EVIDENCE', 0)}[/bold] Evidences, "
        f"[bold]{by_kind.get('FALSIFIER', 0)}[/bold] Falsifiers | "
        f"Retracted: {val_cnt.get('RETRACTED', 0)}, Superseded: {val_cnt.get('SUPERSEDED', 0)}",
    )
    grid.add_row(
        "Materials & CAS",
        f"{mat_info['sources']} Sources | {mat_info['snapshots']} Snapshots | "
        f"{mat_info['cas_artifacts']} CAS Artifacts",
    )
    grid.add_row(
        "Research Runs",
        f"{run_info['total']} Total | [green]{run_info['committed']} Committed[/green] | "
        f"[yellow]{run_info['waiting_review']} Waiting Review[/yellow] | "
        f"[red]{run_info['rejected']} Rejected[/red]",
    )
    grid.add_row(
        "Forecast Ledger",
        f"{fc_info['total']} Total | [yellow]{fc_info['unresolved']} Unresolved[/yellow] | "
        f"[green]{fc_info['resolved']} Resolved[/green]",
    )
    exec_cfg = mod_info["executor"]
    rev_cfg = mod_info["reviewer"]
    opt_in_badge = (
        "[green]ENABLED (IRH_REAL_EXECUTION=1)[/green]"
        if mod_info["real_execution_opted_in"]
        else "[dim]OFFLINE_ONLY (IRH_REAL_EXECUTION unset)[/dim]"
    )
    grid.add_row(
        "Model Roles",
        f"Executor: [cyan]{exec_cfg['provider']}:{exec_cfg['model']}[/cyan] | "
        f"Reviewer: [magenta]{rev_cfg['provider']}:{rev_cfg['model']}[/magenta] | "
        f"Live Gate: {opt_in_badge}",
    )

    console.print(grid)
    raise typer.Exit(ExitCode.SUCCESS)
