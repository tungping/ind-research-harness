"""CLI command for atomic workspace backup."""

from __future__ import annotations

import sys
from pathlib import Path

import typer
from rich.console import Console

from irh.application.backup import BackupError, backup_workspace
from irh.domain.common import ExitCode
from irh.infrastructure.persistence.lock import WorkspaceBusyError

console = Console(stderr=False)
err_console = Console(stderr=True)


def backup_command(
    ctx: typer.Context,
    out: Path = typer.Option(..., "--out", help="Output directory for the backup snapshot"),
    as_json: bool = typer.Option(False, "--json", help="Output JSON format"),
) -> None:
    """Create an atomic consistent backup of the workspace."""
    workspace_path: Path | None = ctx.obj.get("workspace")
    is_json = as_json or ctx.obj.get("json", False)

    if workspace_path is None:
        err_console.print(
            "[red]Workspace path not specified. Use --workspace or IRH_WORKSPACE.[/red]"
        )
        sys.exit(ExitCode.USAGE_ERROR)

    try:
        manifest = backup_workspace(workspace_path=workspace_path, out_dir=out)
    except WorkspaceBusyError as exc:
        err_console.print(f"[red]Workspace busy: {exc}[/red]")
        sys.exit(ExitCode.WORKSPACE_BUSY)
    except BackupError as exc:
        err_console.print(f"[red]Backup failed: {exc}[/red]")
        sys.exit(ExitCode.REJECTED)
    except Exception as exc:
        err_console.print(f"[red]Unexpected backup error: {exc}[/red]")
        sys.exit(ExitCode.UNEXPECTED_ERROR)

    if is_json:
        sys.stdout.write(manifest.canonical_json() + "\n")
    else:
        console.print(f"[green]Backup created successfully:[/green] {manifest.backup_id}")
        console.print(f"  • Source workspace: {manifest.source_workspace_path}")
        console.print(f"  • Destination: {out}")
        console.print(f"  • Database SHA-256: {manifest.database.sha256[:16]}...")
        console.print(f"  • Artifacts copied: {len(manifest.artifacts)}")
        console.print(f"  • Config files copied: {len(manifest.config_files)}")

    sys.exit(ExitCode.SUCCESS)
