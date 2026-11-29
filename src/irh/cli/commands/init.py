"""Implementation of irh init command."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import typer
from rich.console import Console

from irh.application.workspace import WorkspaceInitError, init_workspace
from irh.domain.common import ExitCode, WorkspaceMode

console = Console(stderr=False)
err_console = Console(stderr=True)


def init_command(
    ctx: typer.Context,
    target: Path | None = typer.Argument(
        None,
        help="Target directory for the new workspace.",
    ),
    path: Path | None = typer.Option(
        None,
        "--path",
        "-p",
        help="Target directory for the new workspace (defaults to global --workspace if provided).",
    ),
    mode: str = typer.Option(
        "offline",
        "--mode",
        "-m",
        help="Workspace mode: 'offline' (default) or 'fixture'.",
    ),
    topic: str = typer.Option(
        "semiconductors-chips-memory",
        "--topic",
        "-t",
        help="Initial topic preset ID.",
    ),
    domain: str = typer.Option(
        "semiconductor",
        "--domain",
        "-d",
        help="Domain pack ID (from built-in resources/domains/*.toml).",
    ),
) -> None:
    """Initialize a new research workspace."""
    target_path = target or path or ctx.obj.get("workspace")
    if not target_path:
        err_console.print(
            "[red]Error: Target workspace path must be specified via argument, --path, or global --workspace.[/red]"
        )
        sys.exit(ExitCode.USAGE_ERROR)

    as_json = ctx.obj.get("json", False)

    try:
        ws_mode = WorkspaceMode(mode.lower())
    except ValueError:
        err_console.print(
            f"[red]Error: Invalid workspace mode '{mode}'. Choose 'offline' or 'fixture'.[/red]"
        )
        sys.exit(ExitCode.USAGE_ERROR)

    try:
        config = init_workspace(
            path=target_path,
            mode=ws_mode,
            topic_id=topic,
            domain=domain,
        )
    except WorkspaceInitError as exc:
        if as_json:
            sys.stdout.write(json.dumps({"status": "error", "message": str(exc)}) + "\n")
        else:
            err_console.print(f"[red]Initialization failed: {exc}[/red]")
        sys.exit(ExitCode.USAGE_ERROR)
    except Exception as exc:
        if as_json:
            sys.stdout.write(json.dumps({"status": "error", "message": str(exc)}) + "\n")
        else:
            err_console.print(f"[red]Unexpected error during initialization: {exc}[/red]")
        sys.exit(ExitCode.UNEXPECTED_ERROR)

    if as_json:
        sys.stdout.write(json.dumps({"status": "ok", "workspace": config.model_dump()}) + "\n")
    else:
        console.print(f"[green]Successfully initialized workspace at {target_path}[/green]")
        console.print(f"  Workspace ID: [bold]{config.workspace_id}[/bold]")
        console.print(f"  Mode:         [cyan]{config.mode.value}[/cyan]")
        console.print(f"  Topic:        {config.topic_id}")
        console.print(f"  Domain:       {config.domain}")
        console.print(f"  Policy:       {config.policy_name}")
