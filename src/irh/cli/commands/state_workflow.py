"""Public preview/explicit confirmation for the controlled State workflow."""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import typer

from irh.application.state_workflow import StateWorkflowConflict, commit_state, propose_state
from irh.domain.common import ExitCode
from irh.infrastructure.persistence.lock import WorkspaceBusyError


def _workspace(ctx: typer.Context, action: str) -> Path:
    workspace = ctx.obj.get("workspace")
    if not workspace:
        # Preserve the legacy fail-closed no-workspace entry point, not a writer.
        typer.echo(
            f"NOT_IMPLEMENTED: state {action} is unavailable without an existing workspace.",
            err=True,
        )
        raise typer.Exit(ExitCode.UNSUPPORTED)
    return Path(workspace)


def _execute(operation: Callable[[], dict[str, Any]]) -> None:
    try:
        result = operation()
    except StateWorkflowConflict as exc:
        typer.echo(json.dumps({"status": "conflict", "message": str(exc)}))
        raise typer.Exit(ExitCode.CONFLICT) from None
    except WorkspaceBusyError as exc:
        typer.echo(json.dumps({"status": "blocked", "message": str(exc)}))
        raise typer.Exit(ExitCode.REJECTED) from None
    except Exception as exc:
        typer.echo(json.dumps({"status": "rejected", "message": str(exc)}))
        raise typer.Exit(ExitCode.REJECTED) from None
    typer.echo(json.dumps(result, ensure_ascii=False, indent=2))
    if result["blockers"]:
        raise typer.Exit(ExitCode.REJECTED)


def state_propose_command(
    ctx: typer.Context,
    run_id: str = typer.Argument(...),
    review: Path | None = typer.Option(None, "--review", exists=True, dir_okay=False),
    apply: bool = typer.Option(False, "--apply"),
    expected_preview_hash: str | None = typer.Option(None, "--expected-preview-hash"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    workspace = _workspace(ctx, "propose")
    _execute(
        lambda: propose_state(
            workspace,
            run_id,
            review_path=review,
            apply=apply,
            expected_preview_hash=expected_preview_hash,
        )
    )


def state_commit_command(
    ctx: typer.Context,
    proposal_id: str = typer.Argument(...),
    apply: bool = typer.Option(False, "--apply"),
    expected_diff_hash: str | None = typer.Option(None, "--expected-diff-hash"),
    expected_base_version: int | None = typer.Option(None, "--expected-base-version", min=0),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    workspace = _workspace(ctx, "commit")
    _execute(
        lambda: commit_state(
            workspace,
            proposal_id,
            apply=apply,
            expected_diff_hash=expected_diff_hash,
            expected_base_version=expected_base_version,
        )
    )
