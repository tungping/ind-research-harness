"""CLI commands for file relay export and import."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import typer
from rich.console import Console
from sqlalchemy import select

from irh.application.relay import export_research_relay, import_research_relay
from irh.application.runner import ControlledRunner
from irh.domain.common import ExitCode
from irh.infrastructure.persistence.database import create_sqlite_engine, get_session_factory
from irh.infrastructure.persistence.models import ContractModel

console = Console(stderr=False)
err_console = Console(stderr=True)


def relay_export_command(
    ctx: typer.Context,
    run_id: str = typer.Argument(..., help="Run ID to export relay package for"),
    out: Path = typer.Option(
        ..., "--out", "-o", help="Target output directory for the relay exchange"
    ),
    as_json: bool = typer.Option(False, "--json", help="Output JSON format"),
) -> None:
    """Export research contract, context and permitted materials to a relay directory."""
    workspace_path: Path = ctx.obj["workspace"]
    is_json = as_json or ctx.obj.get("json", False)

    engine = create_sqlite_engine(workspace_path / "state.sqlite3")
    session_factory = get_session_factory(engine)
    with session_factory() as session:
        c_row = (
            session.execute(select(ContractModel).where(ContractModel.run_id == run_id))
            .scalars()
            .first()
        )
        if not c_row:
            err_console.print(f"[red]No contract found for run '{run_id}'.[/red]")
            engine.dispose()
            sys.exit(ExitCode.REJECTED)
        contract_id = c_row.contract_id
    engine.dispose()

    try:
        manifest = export_research_relay(
            workspace_path=workspace_path,
            contract_id=contract_id,
            export_dir=out,
        )
    except Exception as exc:
        err_console.print(f"[red]Export failed: {exc}[/red]")
        sys.exit(ExitCode.REJECTED)

    if is_json:
        sys.stdout.write(
            json.dumps(
                {
                    "status": "ok",
                    "manifest_id": manifest.manifest_id,
                    "run_id": manifest.run_id,
                    "contract_id": manifest.contract_id,
                    "files_count": len(manifest.files),
                    "export_dir": str(out),
                },
                indent=2,
            )
            + "\n"
        )
    else:
        console.print(f"[green]Successfully exported research relay to:[/green] {out}")
        console.print(f"  • Manifest ID: {manifest.manifest_id}")
        console.print(f"  • Files packaged: {len(manifest.files)}")

    sys.exit(ExitCode.SUCCESS)


def relay_import_command(
    ctx: typer.Context,
    run_id: str = typer.Argument(..., help="Run ID to import relay package into"),
    from_dir: Path = typer.Option(
        ..., "--from", "-f", help="Directory containing returned relay package"
    ),
    as_json: bool = typer.Option(False, "--json", help="Output JSON format"),
) -> None:
    """Import and validate returned research package from a relay directory."""
    workspace_path: Path = ctx.obj["workspace"]
    is_json = as_json or ctx.obj.get("json", False)

    try:
        pkg = import_research_relay(workspace_path=workspace_path, import_dir=from_dir)
    except Exception as exc:
        err_console.print(f"[red]Relay import failed: {exc}[/red]")
        sys.exit(ExitCode.REJECTED)

    # Automatically advance run using the imported package
    runner = ControlledRunner(workspace_path)
    try:
        run = runner.execute_run(run_id=run_id, result_package=pkg)
    finally:
        runner.close()

    if is_json:
        sys.stdout.write(
            json.dumps(
                {
                    "status": "ok",
                    "run_id": run.run_id,
                    "lifecycle": run.lifecycle,
                    "stage": run.stage,
                    "resolution": run.resolution,
                    "commit_disposition": run.commit_disposition,
                },
                indent=2,
            )
            + "\n"
        )
    else:
        console.print(f"[green]Imported relay result for run {run.run_id}:[/green]")
        console.print(f"  • Lifecycle: {run.lifecycle}")
        console.print(f"  • Stage: {run.stage}")
        console.print(f"  • Resolution: {run.resolution}")

    sys.exit(ExitCode.SUCCESS)
