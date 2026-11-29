"""Implementation of irh triage command."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from irh.application.triage import triage_observations
from irh.domain.common import ExitCode

console = Console(stderr=False)
err_console = Console(stderr=True)


def triage_command(
    ctx: typer.Context,
    scan: str | None = typer.Option(
        None, "--scan", "-s", help="Scan ID to triage (defaults to all untriaged)"
    ),
    json_output: bool = typer.Option(False, "--json", help="Output in JSON format."),
) -> None:
    """Triage observations from a scan into research actions using explainable rules."""
    workspace_path = ctx.obj.get("workspace")
    if not workspace_path:
        err_console.print("[red]Error: Workspace must be specified via --workspace.[/red]")
        sys.exit(ExitCode.USAGE_ERROR)

    ws_dir = Path(workspace_path)
    as_json = json_output or ctx.obj.get("json", False)

    try:
        decisions = triage_observations(ws_dir, scan_id=scan)
    except Exception as exc:
        if as_json:
            sys.stdout.write(json.dumps({"status": "error", "message": str(exc)}) + "\n")
        else:
            err_console.print(f"[red]Triage failed: {exc}[/red]")
        sys.exit(ExitCode.REJECTED)

    if as_json:
        sys.stdout.write(json.dumps([d.model_dump() for d in decisions], indent=2) + "\n")
    else:
        table = Table(
            title=f"Observation Triage Decisions ({len(decisions)} evaluated)", show_header=True
        )
        table.add_column("Observation ID", style="cyan")
        table.add_column("Action", style="bold")
        table.add_column("Rule ID", style="magenta")
        table.add_column("Reason")

        for d in decisions:
            action_style = (
                "red"
                if d.action == "research"
                else "green"
                if d.action == "analyze"
                else "cyan"
                if d.action == "record"
                else "yellow"
            )
            table.add_row(
                d.observation_id[:16] + "...",
                f"[{action_style}]{d.action.value.upper()}[/{action_style}]",
                d.rule_id,
                d.reason,
            )

        console.print(table)

    sys.exit(ExitCode.SUCCESS)
