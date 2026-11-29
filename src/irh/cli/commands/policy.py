"""CLI for immutable workspace policy-version registration and activation."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import NoReturn

import typer
from rich.console import Console

from irh.application.policy_version import (
    PolicyVersionError,
    activate_policy_version,
    register_policy_version,
)
from irh.domain.common import ExitCode

console = Console(stderr=False)
err_console = Console(stderr=True)


def policy_register_command(
    ctx: typer.Context,
    payload: Path = typer.Option(..., "--payload", help="Exact TOML policy payload to register."),
    version: str = typer.Option(..., "--version", help="Immutable version label to register."),
) -> None:
    """Register a policy version without changing the active policy file."""
    workspace_path = _workspace_path(ctx)
    try:
        result = register_policy_version(workspace_path, payload, version)
    except PolicyVersionError as exc:
        _reject(ctx, exc)
    _emit_result(ctx, result.model_dump(mode="json"))


def policy_activate_command(
    ctx: typer.Context,
    version: str = typer.Argument(..., help="Previously registered immutable policy version."),
    preflight_receipt: Path | None = typer.Option(
        None,
        "--preflight-receipt",
        help="One-time verified preflight receipt required for policies with external access.",
    ),
) -> None:
    """Explicitly activate a previously registered policy version."""
    workspace_path = _workspace_path(ctx)
    try:
        result = activate_policy_version(
            workspace_path, version, preflight_receipt_path=preflight_receipt
        )
    except PolicyVersionError as exc:
        _reject(ctx, exc)
    _emit_result(ctx, result.model_dump(mode="json"))


def _workspace_path(ctx: typer.Context) -> Path:
    workspace_path: Path | None = ctx.obj.get("workspace")
    if workspace_path is None:
        err_console.print(
            "[red]Workspace path is required. Use --workspace or IRH_WORKSPACE.[/red]"
        )
        raise typer.Exit(code=ExitCode.USAGE_ERROR)
    return workspace_path


def _reject(ctx: typer.Context, error: PolicyVersionError) -> NoReturn:
    if ctx.obj.get("json", False):
        sys.stdout.write(json.dumps({"status": "rejected", "message": str(error)}) + "\n")
    else:
        err_console.print(f"[red]Policy operation rejected: {error}[/red]")
    raise typer.Exit(code=ExitCode.REJECTED)


def _emit_result(ctx: typer.Context, result: dict[str, object]) -> None:
    if ctx.obj.get("json", False):
        sys.stdout.write(json.dumps(result, sort_keys=True) + "\n")
        return
    action = "activated" if result["activated"] else "registered without activation"
    console.print(f"[green]Policy {result['policy_id']}@{result['version']} {action}.[/green]")
    console.print(f"  Payload SHA-256: {result['payload_sha256']}")
    console.print(
        f"  Active version: {result['active_version_before']} -> {result['active_version_after']}"
    )
