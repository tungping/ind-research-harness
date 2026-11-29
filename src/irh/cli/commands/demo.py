"""CLI command for running the deterministic multi-day semiconductor demo scenario."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import typer
from rich.console import Console

from irh.application.demo import run_multi_day_demo
from irh.domain.common import ExitCode

console = Console(stderr=False)
err_console = Console(stderr=True)


def demo_command(
    ctx: typer.Context,
    scenario: str = typer.Option("chips-memory", "--scenario", help="Demo scenario name"),
    out: Path = typer.Option(..., "--out", help="Target directory for the demo workspace"),
    as_json: bool = typer.Option(False, "--json", help="Output JSON format"),
) -> None:
    """Run deterministic end-to-end multi-day semiconductor demo scenario."""
    is_json = as_json or ctx.obj.get("json", False)

    try:
        result = run_multi_day_demo(out_dir=out, scenario=scenario)
    except Exception as exc:
        err_console.print(f"[red]Demo execution failed: {exc}[/red]")
        sys.exit(ExitCode.REJECTED)

    if is_json:
        sys.stdout.write(json.dumps(result.model_dump(mode="json"), indent=2) + "\n")
    else:
        console.print("[bold green]Multi-Day Semiconductor Cognition Demo Completed[/bold green]")
        console.print(f"  • Scenario: [cyan]{result.scenario}[/cyan]")
        console.print(f"  • Target Workspace: [cyan]{result.target_workspace}[/cyan]")
        console.print(f"  • Virtual Days Simulated: {result.total_days}")
        console.print(f"  • Final Canonical State Version: {result.final_state_version}")
        console.print("\n[bold]Simulation Timeline:[/bold]")
        for step in result.steps:
            console.print(f"  Day {step.day} ({step.virtual_date}): [bold]{step.headline}[/bold]")
            console.print(f"    - Action: {step.action_taken}")
            if step.report_path:
                console.print(f"    - Report: {step.report_path}")
            for notice in step.notices:
                console.print(f"    - Notice: [yellow]{notice}[/yellow]")

    sys.exit(ExitCode.SUCCESS)
