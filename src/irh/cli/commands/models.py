"""CLI commands for 'irh models' (v0.5 Provider & Model Catalog / Probe / Custom Registration)."""

from __future__ import annotations

import json
import sys
from dataclasses import asdict
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from irh.application.cli_config import (
    SUPPORTED_PROVIDERS,
    load_effective_cli_config,
    register_custom_model,
    remove_custom_model,
)
from irh.domain.common import ExitCode
from irh.infrastructure.executors.capabilities import (
    VERIFIED_CAPABILITIES,
    LiveModelEntry,
    discover_live_model_catalog,
    get_last_catalog_statuses,
    probe_provider_capability,
    split_live_model_catalog,
)

console = Console(stderr=False)
err_console = Console(stderr=True)


def _serialize_live_entry(entry: LiveModelEntry) -> dict[str, object]:
    payload: dict[str, object] = {
        "provider": entry.provider,
        "model": entry.model,
        "tier": entry.tier,
        "source": entry.source,
        "efforts": list(entry.efforts),
        "input_cost": entry.input_cost,
        "output_cost": entry.output_cost,
    }
    if entry.billing is not None:
        payload["billing"] = entry.billing
    return payload


def models_list_command(
    ctx: typer.Context,
    provider: str | None = typer.Option(
        None,
        "--provider",
        "-p",
        help="Filter by provider ('codex', 'opencode', or 'cline')",
    ),
    as_json: bool = typer.Option(False, "--json", help="Output JSON format."),
) -> None:
    """List live-synced and user-registered models split into Free and Paid tiers."""
    workspace_path: Path | None = ctx.obj.get("workspace")
    is_json = as_json or ctx.obj.get("json", False)

    if provider is not None and provider.lower() not in SUPPORTED_PROVIDERS:
        err_console.print(
            f"[red]Unsupported provider '{provider}'. Supported: {', '.join(SUPPORTED_PROVIDERS)}[/red]"
        )
        raise typer.Exit(ExitCode.USAGE_ERROR)

    cfg = load_effective_cli_config(workspace_path=workspace_path)
    providers_to_show = [provider.lower()] if provider else list(VERIFIED_CAPABILITIES.keys())
    entries = discover_live_model_catalog(
        workspace_path=workspace_path,
        providers=providers_to_show,
        include_cli_probe=True,
        force_refresh=True,
    )
    free_entries, paid_entries = split_live_model_catalog(entries)
    statuses = get_last_catalog_statuses()

    catalog: dict[str, object] = {}
    for prov in providers_to_show:
        spec = VERIFIED_CAPABILITIES[prov]
        prov_entries = [e for e in entries if e.provider == prov]
        live_list = [e.model for e in prov_entries if e.source == "live-sync"]
        custom_list = list(cfg.custom_models.get(prov, []))
        all_models = [e.model for e in prov_entries]
        catalog[prov] = {
            "provider": prov,
            "live_synced_models": live_list,
            "custom_models": custom_list,
            "all_models": all_models,
            "sandbox_mode": spec.sandbox_mode,
        }
    payload = {
        "active_roles": {
            "executor": cfg.executor.model_dump(mode="json"),
            "reviewer": cfg.reviewer.model_dump(mode="json"),
        },
        "free_models": [_serialize_live_entry(e) for e in free_entries],
        "paid_models": [_serialize_live_entry(e) for e in paid_entries],
        "providers": catalog,
        "provider_status": {p: asdict(statuses[p]) for p in providers_to_show if p in statuses},
    }

    if is_json:
        sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
        raise typer.Exit(ExitCode.SUCCESS)

    failed_provs = [
        f"{p} ({statuses[p].error or 'fetch failed'})"
        for p in providers_to_show
        if p in statuses and statuses[p].source == "error"
    ]
    if failed_provs:
        console.print(
            f"[yellow]⚠ Live remote catalog fetch failed for: {', '.join(failed_provs)} (stale local caches not mixed in).[/yellow]"
        )

    console.print(
        f"[bold]Active Roles:[/bold] "
        f"Executor=[cyan]{cfg.executor.provider}:{cfg.executor.model}[/cyan] | "
        f"Reviewer=[magenta]{cfg.reviewer.provider}:{cfg.reviewer.model}[/magenta]"
    )

    for tier_title, tier_entries in (
        (f"Free Models ({len(free_entries)})", free_entries),
        (f"Paid Models ({len(paid_entries)})", paid_entries),
    ):
        if not tier_entries:
            console.print(f"[bold]{tier_title}:[/bold] [dim](none discovered)[/dim]")
            continue
        table = Table(title=tier_title)
        table.add_column("Provider", style="cyan", no_wrap=True)
        table.add_column("Model ID", style="green")
        table.add_column("Source", style="dim")
        table.add_column("Reasoning Efforts", style="yellow")
        table.add_column("Active Role", style="bold yellow")
        for entry in tier_entries:
            roles: list[str] = []
            if cfg.executor.provider == entry.provider and cfg.executor.model == entry.model:
                roles.append("EXECUTOR")
            if cfg.reviewer.provider == entry.provider and cfg.reviewer.model == entry.model:
                roles.append("REVIEWER")
            eff_str = "/".join(entry.efforts) if entry.efforts else "-"
            source_label: str = entry.source
            if entry.billing == "subscription":
                source_label = f"{entry.source} (pass)"
            elif entry.billing == "balance":
                source_label = f"{entry.source} (balance)"
            table.add_row(entry.provider, entry.model, source_label, eff_str, ", ".join(roles))
        console.print(table)
    raise typer.Exit(ExitCode.SUCCESS)


def models_probe_command(
    ctx: typer.Context,
    provider: str | None = typer.Option(
        None,
        "--provider",
        "-p",
        help="Probe a single provider ('codex', 'opencode', or 'cline')",
    ),
    as_json: bool = typer.Option(False, "--json", help="Output JSON format."),
) -> None:
    """Probe local CLI installation, version, and authentication readiness without LLM calls."""
    workspace_path: Path | None = ctx.obj.get("workspace")
    is_json = as_json or ctx.obj.get("json", False)

    if provider is not None and provider.lower() not in SUPPORTED_PROVIDERS:
        err_console.print(
            f"[red]Unsupported provider '{provider}'. Supported: {', '.join(SUPPORTED_PROVIDERS)}[/red]"
        )
        raise typer.Exit(ExitCode.USAGE_ERROR)

    targets = [provider.lower()] if provider else list(VERIFIED_CAPABILITIES.keys())
    reports = {
        prov: asdict(
            probe_provider_capability(prov, check_auth=True, workspace_path=workspace_path)
        )
        for prov in targets
    }

    if is_json:
        sys.stdout.write(
            json.dumps({"providers": reports}, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        )
        raise typer.Exit(ExitCode.SUCCESS)

    table = Table(title="Local Provider CLI Capability Probe (Zero LLM Call)")
    table.add_column("Provider", style="cyan", no_wrap=True)
    table.add_column("Installed", no_wrap=True)
    table.add_column("Version", no_wrap=True)
    table.add_column("Auth Status", no_wrap=True)
    table.add_column("Default Model", style="green")
    table.add_column("Binary Path", style="dim")

    for prov, rep in reports.items():
        inst = "[green]YES[/green]" if rep["installed"] else "[red]NO[/red]"
        auth = rep["auth_status"]
        auth_fmt = (
            f"[green]{auth}[/green]"
            if auth == "CONFIGURED"
            else f"[yellow]{auth}[/yellow]"
            if auth == "UNVERIFIED"
            else f"[red]{auth}[/red]"
        )
        table.add_row(
            prov,
            inst,
            str(rep["detected_version"] or "-"),
            auth_fmt,
            str(rep["default_model"] or "-"),
            str(rep["binary_path"] or "-"),
        )
    console.print(table)
    raise typer.Exit(ExitCode.SUCCESS)


def models_add_command(
    ctx: typer.Context,
    provider: str = typer.Argument(..., help="Provider ('codex', 'opencode', or 'cline')"),
    model_id: str = typer.Argument(..., help="Model identifier to register in local allowlist"),
    scope: str = typer.Option(
        "user",
        "--scope",
        "-s",
        help="Persistence scope: 'user' or 'workspace'",
    ),
    as_json: bool = typer.Option(False, "--json", help="Output JSON format."),
) -> None:
    """Register a custom model ID under a supported provider so Executor, Reviewer, and QA allow it."""
    workspace_path: Path | None = ctx.obj.get("workspace")
    is_json = as_json or ctx.obj.get("json", False)

    try:
        updated = register_custom_model(
            provider, model_id, workspace_path=workspace_path, scope=scope
        )
    except ValueError as exc:
        err_console.print(f"[red]Model registration error: {exc}[/red]")
        raise typer.Exit(ExitCode.USAGE_ERROR) from exc

    p_low = provider.lower()
    if is_json:
        sys.stdout.write(
            json.dumps(
                {
                    "status": "registered",
                    "provider": p_low,
                    "model_id": model_id.strip(),
                    "scope": scope,
                    "custom_models": updated.custom_models.get(p_low, []),
                },
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
            + "\n"
        )
    else:
        console.print(
            f"[green]Registered model[/green] [bold]{model_id.strip()}[/bold] under provider [cyan]{p_low}[/cyan] ({scope})"
        )
    raise typer.Exit(ExitCode.SUCCESS)


def models_remove_command(
    ctx: typer.Context,
    provider: str = typer.Argument(..., help="Provider ('codex', 'opencode', or 'cline')"),
    model_id: str = typer.Argument(..., help="Custom model identifier to remove"),
    scope: str = typer.Option(
        "user",
        "--scope",
        "-s",
        help="Persistence scope: 'user' or 'workspace'",
    ),
    as_json: bool = typer.Option(False, "--json", help="Output JSON format."),
) -> None:
    """Remove a custom model ID from the user or workspace allowlist."""
    workspace_path: Path | None = ctx.obj.get("workspace")
    is_json = as_json or ctx.obj.get("json", False)

    try:
        updated = remove_custom_model(
            provider, model_id, workspace_path=workspace_path, scope=scope
        )
    except ValueError as exc:
        err_console.print(f"[red]Model removal error: {exc}[/red]")
        raise typer.Exit(ExitCode.USAGE_ERROR) from exc

    p_low = provider.lower()
    if is_json:
        sys.stdout.write(
            json.dumps(
                {
                    "status": "removed",
                    "provider": p_low,
                    "model_id": model_id.strip(),
                    "scope": scope,
                    "custom_models": updated.custom_models.get(p_low, []),
                },
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
            + "\n"
        )
    else:
        console.print(
            f"[yellow]Removed custom model[/yellow] [bold]{model_id.strip()}[/bold] from provider [cyan]{p_low}[/cyan] ({scope})"
        )
    raise typer.Exit(ExitCode.SUCCESS)
