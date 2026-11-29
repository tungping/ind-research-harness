"""CLI command for restoring a workspace from a backup snapshot."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import typer
from rich.console import Console

from irh.application.restore import RestoreError, restore_workspace
from irh.domain.common import ExitCode

console = Console(stderr=False)
err_console = Console(stderr=True)


def restore_command(
    ctx: typer.Context,
    from_dir: Path = typer.Option(..., "--from", help="Backup directory to restore from"),
    as_json: bool = typer.Option(False, "--json", help="Output JSON format"),
) -> None:
    """Restore workspace from an atomic backup snapshot into an empty directory."""
    workspace_path: Path | None = ctx.obj.get("workspace")
    is_json = as_json or ctx.obj.get("json", False)

    if workspace_path is None:
        err_console.print(
            "[red]Target workspace path not specified. Use --workspace or IRH_WORKSPACE.[/red]"
        )
        sys.exit(ExitCode.USAGE_ERROR)

    try:
        result = restore_workspace(backup_dir=from_dir, target_dir=workspace_path)
    except RestoreError as exc:
        err_console.print(f"[red]Restore rejected: {exc}[/red]")
        sys.exit(ExitCode.REJECTED)
    except Exception as exc:
        err_console.print(f"[red]Unexpected restore error: {exc}[/red]")
        sys.exit(ExitCode.UNEXPECTED_ERROR)

    if is_json:
        sys.stdout.write(json.dumps(result.model_dump(mode="json"), indent=2) + "\n")
    else:
        console.print(
            f"[green]Workspace restored successfully into:[/green] {result.restored_path}"
        )
        console.print(f"  • Restored from backup ID: {result.backup_id}")
        console.print(f"  • SQLite integrity check: [green]{result.database_check}[/green]")
        console.print(f"  • Foreign key violations: [green]{result.foreign_key_violations}[/green]")
        console.print(f"  • Artifacts verified & restored: {result.artifacts_restored}")
        console.print(f"  • Config files restored: {result.config_files_restored}")

    sys.exit(ExitCode.SUCCESS)
