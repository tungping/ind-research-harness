"""Implementation of irh schema export and check commands."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import typer
from rich.console import Console

from irh.application.schema_service import check_schemas, export_schemas
from irh.domain.common import ExitCode

console = Console(stderr=False)
err_console = Console(stderr=True)


def schema_export_command(
    ctx: typer.Context,
    out: Path = typer.Option(
        Path("schemas"), "--out", "-o", help="Output directory for JSON Schemas"
    ),
) -> None:
    """Export public JSON schemas from Pydantic models."""
    as_json = ctx.obj.get("json", False)
    exported = export_schemas(out)
    if as_json:
        sys.stdout.write(json.dumps({"status": "ok", "exported": exported}) + "\n")
    else:
        console.print(f"[green]Successfully exported {len(exported)} schemas to {out}:[/green]")
        for f in exported:
            console.print(f"  • {f}")
    sys.exit(ExitCode.SUCCESS)


def schema_check_command(
    ctx: typer.Context,
    path: Path = typer.Option(
        Path("schemas"), "--path", "-p", help="Directory with schemas to check"
    ),
) -> None:
    """Verify that committed JSON Schemas match current models."""
    as_json = ctx.obj.get("json", False)
    res = check_schemas(path)
    if as_json:
        sys.stdout.write(json.dumps(res, indent=2) + "\n")
    else:
        if res["matched"]:
            console.print("[green]All schemas match current Pydantic models.[/green]")
        else:
            err_console.print("[red]Schema check failed:[/red]")
            for fn, status in res["results"].items():
                msg = (
                    "[green]MATCH[/green]"
                    if status
                    else f"[red]FAIL ({res['diffs'].get(fn)})[/red]"
                )
                err_console.print(f"  • {fn}: {msg}")

    sys.exit(ExitCode.SUCCESS if res["matched"] else ExitCode.REJECTED)
