"""CLI commands for 'irh auth' (v0.5 Dual-Track CLI Subscription & API/Ollama Login Center)."""

from __future__ import annotations

import getpass
import json
import sys
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from irh import __version__
from irh.application.auth_manager import (
    DEFAULT_OLLAMA_BASE_URL,
    HTTP_API_PROVIDERS,
    build_auth_status_overview,
    configure_api_endpoint,
    configure_ollama_endpoint,
    launch_cli_provider_login,
    mask_api_key,
    remove_endpoint_credentials,
)
from irh.domain.common import ExitCode

console = Console(stderr=False)
err_console = Console(stderr=True)


def auth_status_command(
    ctx: typer.Context,
    as_json: bool = typer.Option(False, "--json", help="Output JSON format."),
) -> None:
    """Show authentication readiness across CLI subscriptions (codex/opencode/cline) and HTTP endpoints (openrouter/api/ollama)."""
    workspace_path: Path | None = ctx.obj.get("workspace")
    is_json = as_json or ctx.obj.get("json", False)

    overview = build_auth_status_overview(workspace_path=workspace_path)
    if is_json:
        sys.stdout.write(json.dumps(overview, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
        raise typer.Exit(ExitCode.SUCCESS)

    table = Table(
        title=f"IRH v{__version__} Dual-Track Authentication Status (CLI Subscriptions + API/Ollama)"
    )
    table.add_column("Provider", style="cyan", no_wrap=True)
    table.add_column("Track", style="magenta", no_wrap=True)
    table.add_column("Auth Status", no_wrap=True)
    table.add_column("Default Model", style="green")
    table.add_column("Endpoint / Binary", style="dim")
    table.add_column("Credential", style="yellow")

    for prov, rep in overview["providers"].items():
        auth = rep["auth_status"]
        auth_fmt = (
            f"[green]{auth}[/green]"
            if auth == "CONFIGURED"
            else f"[yellow]{auth}[/yellow]"
            if auth == "UNVERIFIED"
            else f"[red]{auth}[/red]"
        )
        endpoint_str = (
            str(rep.get("base_url") or "-")
            if rep.get("track") == "http_endpoint"
            else str(rep.get("binary_path") or "-")
        )
        table.add_row(
            prov,
            str(rep.get("track", "")),
            auth_fmt,
            str(rep.get("default_model") or "-"),
            endpoint_str,
            str(rep.get("masked_key") or "-"),
        )

    console.print(table)
    console.print(f"[dim]Credentials File (0600):[/dim] {overview['credentials_path']}")
    raise typer.Exit(ExitCode.SUCCESS)


def _prompt_api_key_tty(provider_name: str) -> str:
    """Read an API key securely from an interactive terminal (hidden input, submits on Enter)."""
    try:
        return getpass.getpass(f"API key for '{provider_name}': ").strip()
    except (EOFError, KeyboardInterrupt) as exc:
        err_console.print("[yellow]Cancelled.[/yellow]")
        raise typer.Exit(ExitCode.USAGE_ERROR) from exc


def auth_set_key_command(
    ctx: typer.Context,
    api_key: str | None = typer.Argument(
        None,
        help="API key for HTTP endpoint (stored with 0600 permissions; prefer --stdin or prompt)",
    ),
    provider: str = typer.Option(
        "api",
        "--provider",
        "-p",
        help=f"Target provider ({', '.join(HTTP_API_PROVIDERS)})",
    ),
    base_url: str | None = typer.Option(
        None,
        "--base-url",
        "-u",
        help="Override provider Base URL (defaults to provider official endpoint)",
    ),
    model: str | None = typer.Option(
        None,
        "--model",
        "-m",
        help="Optional default model ID to register under target provider",
    ),
    role: str | None = typer.Option(
        None,
        "--role",
        "-r",
        help="Optionally bind this API model immediately to 'executor', 'reviewer', or 'both'",
    ),
    read_stdin: bool = typer.Option(
        False,
        "--stdin",
        help="Read API key from piped stdin, or prompt with hidden input in an interactive TTY.",
    ),
    as_json: bool = typer.Option(False, "--json", help="Output JSON format."),
) -> None:
    """Save an HTTP API key & base URL (in ~/.config/irh/credentials.json, mode 0600)."""
    workspace_path: Path | None = ctx.obj.get("workspace")
    is_json = as_json or ctx.obj.get("json", False)

    p_low = provider.strip().lower()
    if p_low not in HTTP_API_PROVIDERS:
        err_console.print(
            f"[red]Auth error: Unsupported API provider '{provider}'. Expected one of: {', '.join(HTTP_API_PROVIDERS)}.[/red]"
        )
        raise typer.Exit(ExitCode.USAGE_ERROR)

    if read_stdin:
        if sys.stdin.isatty():
            resolved_key = _prompt_api_key_tty(p_low)
        else:
            resolved_key = sys.stdin.read().strip()
    elif api_key is not None:
        err_console.print(
            "[yellow]Warning: Passing API key as a CLI argument exposes it in shell history and process listings. Prefer --stdin or interactive prompt.[/yellow]"
        )
        resolved_key = api_key.strip()
    elif sys.stdin.isatty():
        resolved_key = _prompt_api_key_tty(p_low)
    else:
        err_console.print(
            "[red]Auth error: No API key provided. Pass --stdin or run interactively in a TTY.[/red]"
        )
        raise typer.Exit(ExitCode.USAGE_ERROR)

    if not resolved_key:
        err_console.print("[red]Auth error: API key must not be empty.[/red]")
        raise typer.Exit(ExitCode.USAGE_ERROR)

    try:
        cred = configure_api_endpoint(
            resolved_key,
            provider=provider,
            base_url=base_url,
            default_model=model,
            workspace_path=workspace_path,
            activate_role=role,
        )
    except ValueError as exc:
        err_console.print(f"[red]Auth error: {exc}[/red]")
        raise typer.Exit(ExitCode.USAGE_ERROR) from exc

    masked_display = (
        "public (free-only)"
        if (cred.provider == "opencode" and cred.api_key == "public")
        else mask_api_key(cred.api_key)
    )
    payload = {
        "status": "configured",
        "provider": cred.provider,
        "base_url": cred.base_url,
        "masked_key": masked_display,
        "default_model": cred.default_model,
        "activated_role": role,
    }
    if is_json:
        sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    else:
        model_part = f", model=[green]{cred.default_model}[/green]" if cred.default_model else ""
        console.print(
            f"[bold green]✔ Configured '{cred.provider}' endpoint[/bold green] "
            f"(url=[cyan]{cred.base_url}[/cyan], key=[yellow]{masked_display}[/yellow]{model_part})"
        )
    raise typer.Exit(ExitCode.SUCCESS)


def auth_ollama_command(
    ctx: typer.Context,
    model: str = typer.Argument(
        "qwen2.5:14b",
        help="Local Ollama model name (e.g. qwen2.5:14b, deepseek-r1:14b, llama3.3)",
    ),
    base_url: str = typer.Option(
        DEFAULT_OLLAMA_BASE_URL,
        "--base-url",
        "-u",
        help="Local Ollama OpenAI-compatible endpoint URL",
    ),
    role: str | None = typer.Option(
        None,
        "--role",
        "-r",
        help="Optionally bind this Ollama model immediately to 'executor', 'reviewer', or 'both'",
    ),
    as_json: bool = typer.Option(False, "--json", help="Output JSON format."),
) -> None:
    """Configure local Ollama endpoint (no API key needed) and register a local model."""
    workspace_path: Path | None = ctx.obj.get("workspace")
    is_json = as_json or ctx.obj.get("json", False)

    try:
        cred = configure_ollama_endpoint(
            model,
            base_url=base_url,
            workspace_path=workspace_path,
            activate_role=role,
        )
    except ValueError as exc:
        err_console.print(f"[red]Ollama config error: {exc}[/red]")
        raise typer.Exit(ExitCode.USAGE_ERROR) from exc

    payload = {
        "status": "configured",
        "provider": "ollama",
        "base_url": cred.base_url,
        "default_model": cred.default_model,
        "activated_role": role,
    }
    if is_json:
        sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    else:
        console.print(
            f"[bold green]✔ Configured local 'ollama' endpoint[/bold green] "
            f"(url=[cyan]{cred.base_url}[/cyan], model=[green]{cred.default_model}[/green])"
        )
    raise typer.Exit(ExitCode.SUCCESS)


def auth_login_command(
    provider: str = typer.Argument(
        ...,
        help="CLI subscription provider to log into interactively ('codex', 'opencode', or 'cline')",
    ),
) -> None:
    """Launch the official interactive login flow for a local CLI provider ('codex', 'opencode', or 'cline')."""
    try:
        code, cmd_str = launch_cli_provider_login(provider)
    except Exception as exc:
        err_console.print(f"[red]Login error: {exc}[/red]")
        raise typer.Exit(ExitCode.REJECTED) from exc

    if code != 0:
        err_console.print(f"[yellow]Login command '{cmd_str}' exited with code {code}.[/yellow]")
        raise typer.Exit(ExitCode.REJECTED)
    console.print(f"[bold green]✔ Login completed for '{provider}'.[/bold green]")
    raise typer.Exit(ExitCode.SUCCESS)


def auth_logout_command(
    ctx: typer.Context,
    provider: str = typer.Argument(
        ...,
        help="HTTP provider to clear stored credentials for ('api', 'ollama', 'opencode', 'cline', or 'codex')",
    ),
    as_json: bool = typer.Option(False, "--json", help="Output JSON format."),
) -> None:
    """Remove stored HTTP API or Ollama credentials from ~/.config/irh/credentials.json."""
    is_json = as_json or ctx.obj.get("json", False)
    removed = remove_endpoint_credentials(provider)
    if is_json:
        sys.stdout.write(
            json.dumps(
                {"status": "removed" if removed else "not_found", "provider": provider.lower()}
            )
            + "\n"
        )
    else:
        if removed:
            console.print(f"[yellow]Removed stored credentials for '{provider.lower()}'.[/yellow]")
        else:
            console.print(f"[dim]No stored credentials found for '{provider.lower()}'.[/dim]")
    raise typer.Exit(ExitCode.SUCCESS)
