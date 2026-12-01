"""CLI commands for 'irh config' (v0.5 Dual-Role Model & Workspace Configuration)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from irh import __version__
from irh.application.cli_config import (
    VALID_CONFIG_KEYS,
    get_user_config_path,
    get_workspace_config_override_path,
    load_effective_cli_config,
    set_cli_config_value,
    unset_cli_config_value,
)
from irh.domain.common import ExitCode

console = Console(stderr=False)
err_console = Console(stderr=True)


def _safe_is_file(path: Path | None) -> bool:
    if path is None:
        return False
    try:
        return path.is_file()
    except OSError:
        return False


def _lookup_key(cfg_dict: dict[str, object], key: str) -> object:
    if "." in key:
        sec, field_name = key.split(".", 1)
        sec_obj = cfg_dict.get(sec)
        if isinstance(sec_obj, dict):
            return sec_obj.get(field_name)
        return None
    return cfg_dict.get(key)


def config_show_command(
    ctx: typer.Context,
    as_json: bool = typer.Option(False, "--json", help="Output JSON format."),
) -> None:
    """Show effective CLI configuration (Executor & Reviewer profiles, default workspace)."""
    workspace_path: Path | None = ctx.obj.get("workspace")
    is_json = as_json or ctx.obj.get("json", False)

    cfg = load_effective_cli_config(workspace_path=workspace_path)
    user_file = get_user_config_path()
    ws_file = get_workspace_config_override_path(workspace_path) if workspace_path else None

    payload = {
        "user_config_path": str(user_file),
        "user_config_exists": _safe_is_file(user_file),
        "workspace_config_path": str(ws_file) if ws_file else None,
        "workspace_config_exists": _safe_is_file(ws_file),
        "effective": cfg.model_dump(mode="json"),
    }

    if is_json:
        sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
        raise typer.Exit(ExitCode.SUCCESS)

    table = Table(title=f"IRH v{__version__} Effective CLI Configuration")
    table.add_column("Key", style="cyan", no_wrap=True)
    table.add_column("Effective Value", style="green")
    table.add_column("Role / Description", style="dim")

    eff = cfg.model_dump(mode="json")
    descriptions = {
        "executor.provider": "Primary Research Executor CLI provider",
        "executor.model": "Primary Research Executor model ID",
        "executor.reasoning_effort": "Optional reasoning effort override for Executor",
        "reviewer.provider": "Independent Blind/Compare Reviewer CLI provider",
        "reviewer.model": "Independent Blind/Compare Reviewer model ID",
        "reviewer.reasoning_effort": "Optional reasoning effort override for Reviewer",
        "default_workspace": "Fallback workspace when outside a workspace directory",
        "tui.lang": "Persistent TUI display language ('zh' or 'en')",
        "tui.live_on_startup": "Automatically enable LIVE execution when launching TUI",
        "tui.default_max_calls": "Default session RealCallLedger budget when LIVE is enabled",
        "tui.confirm_commit": "Prompt with StateDiff preview before committing to State",
        "tui.auto_search_when_empty": "Automatically run web news search when workspace is empty",
        "tui.timeout_seconds": "Default provider invocation timeout in seconds",
        "security.llm_scope_classifier": "Enable optional ledgered LLM classifier for ambiguous inputs (LIVE mode only)",
        "security.block_unsandboxed_cli": "Fail closed instead of degrading when a CLI provider lacks OS sandboxing",
    }
    for key in VALID_CONFIG_KEYS:
        val = _lookup_key(eff, key)
        table.add_row(key, str(val) if val is not None else "(none)", descriptions.get(key, ""))

    console.print(table)
    console.print(f"[dim]User Config:[/dim] {user_file}")
    if ws_file:
        console.print(f"[dim]Workspace Override:[/dim] {ws_file}")
    raise typer.Exit(ExitCode.SUCCESS)


def config_get_command(
    ctx: typer.Context,
    key: str = typer.Argument(..., help=f"Config key ({', '.join(VALID_CONFIG_KEYS)})"),
    as_json: bool = typer.Option(False, "--json", help="Output JSON format."),
) -> None:
    """Get a single effective CLI configuration value."""
    workspace_path: Path | None = ctx.obj.get("workspace")
    is_json = as_json or ctx.obj.get("json", False)

    if key not in VALID_CONFIG_KEYS:
        err_console.print(
            f"[red]Unknown config key '{key}'. Valid keys: {', '.join(VALID_CONFIG_KEYS)}[/red]"
        )
        raise typer.Exit(ExitCode.USAGE_ERROR)

    cfg = load_effective_cli_config(workspace_path=workspace_path)
    val = _lookup_key(cfg.model_dump(mode="json"), key)
    if is_json:
        sys.stdout.write(
            json.dumps({"key": key, "value": val}, ensure_ascii=False, sort_keys=True) + "\n"
        )
    else:
        sys.stdout.write(f"{val if val is not None else ''}\n")
    raise typer.Exit(ExitCode.SUCCESS)


def config_set_command(
    ctx: typer.Context,
    key: str = typer.Argument(..., help=f"Config key ({', '.join(VALID_CONFIG_KEYS)})"),
    value: str = typer.Argument(..., help="New value to persist"),
    scope: str = typer.Option(
        "user",
        "--scope",
        "-s",
        help="Persistence scope: 'user' (~/.config/irh/config.json) or 'workspace'",
    ),
    as_json: bool = typer.Option(False, "--json", help="Output JSON format."),
) -> None:
    """Set a persistent CLI configuration value for Executor, Reviewer, or default workspace."""
    workspace_path: Path | None = ctx.obj.get("workspace")
    is_json = as_json or ctx.obj.get("json", False)

    try:
        updated = set_cli_config_value(key, value, workspace_path=workspace_path, scope=scope)
    except ValueError as exc:
        err_console.print(f"[red]Config error: {exc}[/red]")
        raise typer.Exit(ExitCode.USAGE_ERROR) from exc

    new_val = _lookup_key(updated.model_dump(mode="json"), key)
    if is_json:
        sys.stdout.write(
            json.dumps(
                {
                    "status": "updated",
                    "scope": scope,
                    "key": key,
                    "value": new_val,
                    "effective": updated.model_dump(mode="json"),
                },
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
            + "\n"
        )
    else:
        console.print(
            f"[green]Updated[/green] [bold]{key}[/bold] = [cyan]{new_val}[/cyan] ({scope})"
        )
    raise typer.Exit(ExitCode.SUCCESS)


def config_unset_command(
    ctx: typer.Context,
    key: str = typer.Argument(..., help=f"Config key ({', '.join(VALID_CONFIG_KEYS)})"),
    scope: str = typer.Option(
        "user",
        "--scope",
        "-s",
        help="Persistence scope: 'user' or 'workspace'",
    ),
    as_json: bool = typer.Option(False, "--json", help="Output JSON format."),
) -> None:
    """Unset a CLI configuration key so it reverts to its default value."""
    workspace_path: Path | None = ctx.obj.get("workspace")
    is_json = as_json or ctx.obj.get("json", False)

    try:
        updated = unset_cli_config_value(key, workspace_path=workspace_path, scope=scope)
    except ValueError as exc:
        err_console.print(f"[red]Config error: {exc}[/red]")
        raise typer.Exit(ExitCode.USAGE_ERROR) from exc

    new_val = _lookup_key(updated.model_dump(mode="json"), key)
    if is_json:
        sys.stdout.write(
            json.dumps(
                {
                    "status": "unset",
                    "scope": scope,
                    "key": key,
                    "effective_value": new_val,
                },
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
            + "\n"
        )
    else:
        console.print(
            f"[yellow]Reset[/yellow] [bold]{key}[/bold] -> effective value is now [cyan]{new_val}[/cyan]"
        )
    raise typer.Exit(ExitCode.SUCCESS)
