"""CLI command for 'irh export' (v0.5 Porcelain Markdown Research Briefing Exporter)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import typer
from rich.console import Console

from irh.application.markdown_exporter import export_workspace_markdown_briefing
from irh.domain.common import ExitCode

console = Console(stderr=False)
err_console = Console(stderr=True)


def export_command(
    ctx: typer.Context,
    out: Path | None = typer.Option(
        None,
        "--out",
        "-o",
        help="Output Markdown file path (defaults to <workspace_parent>/<ws_name>_briefing.md, or stdout with --stdout).",
    ),
    stdout: bool = typer.Option(
        False,
        "--stdout",
        help="Print the Markdown briefing directly to stdout instead of writing a file.",
    ),
    as_json: bool = typer.Option(
        False, "--json", help="Output metadata + Markdown in JSON format."
    ),
) -> None:
    """Export the workspace's active Theses, Claims, Evidence quotes, Links, and Forecasts as a Markdown briefing."""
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

    ws_dir = Path(workspace_path).resolve()
    target_out: Path | None = None
    if not stdout:
        target_out = (
            out.expanduser().resolve()
            if out is not None
            else (ws_dir.parent / f"{ws_dir.name}_briefing.md")
        )

    try:
        res = export_workspace_markdown_briefing(ws_dir, out_path=target_out)
    except Exception as exc:
        if is_json:
            sys.stdout.write(json.dumps({"status": "ERROR", "error": str(exc)}) + "\n")
        else:
            err_console.print(f"[red]Export failed: {exc}[/red]")
        raise typer.Exit(ExitCode.REJECTED) from exc

    if is_json:
        sys.stdout.write(json.dumps(res, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    elif stdout:
        sys.stdout.write(res["markdown"])
    else:
        console.print(
            f"[bold green]✔ Exported Markdown Research Briefing[/bold green] "
            f"(State v{res['state_version']}, {res['byte_size']} bytes) -> [cyan]{res['output_path']}[/cyan]"
        )
    raise typer.Exit(ExitCode.SUCCESS)
