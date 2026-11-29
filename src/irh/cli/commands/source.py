"""CLI commands for W2 public-source policy and controlled fixture probes."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import typer
from rich.console import Console
from rich.table import Table

from irh.application.automation_service import AutomationStateService
from irh.application.network_route import (
    NetworkProfileBinding,
    ProfiledHttpPort,
    build_profiled_http_port,
)
from irh.application.retrieval import SourceRetriever
from irh.application.source_replacement import replace_source
from irh.contracts.automation import (
    FetchResultClass,
    RedirectPolicy,
    RobotsPolicy,
    SourceDefinition,
    SourceType,
)
from irh.contracts.retrieval import RetrievalPolicy, validate_contact_user_agent
from irh.domain.common import ExitCode
from irh.infrastructure.artifacts.store import ArtifactStore
from irh.infrastructure.persistence.automation_repository import (
    SqlAlchemyAutomationRepository,
)
from irh.infrastructure.persistence.lock import WorkspaceBusyError
from irh.infrastructure.retrieval.http import (
    FixtureDnsResolver,
    FixtureHttpPort,
    HttpxHttpPort,
    SystemDnsResolver,
)
from irh.ports.automation import (
    AutomationConflictError,
    AutomationNotFoundError,
    AutomationRepositoryBusyError,
    AutomationRepositoryError,
)

console = Console(stderr=False)
err_console = Console(stderr=True)
SCHEMA_VERSION = "mvp-0.2"


def source_replace_command(
    ctx: typer.Context,
    source_id: str = typer.Argument(...),
    manifest: Path = typer.Option(..., "--manifest", exists=True, dir_okay=False),
    apply: bool = typer.Option(False, "--apply"),
    expected_old_policy_hash: str | None = typer.Option(None, "--expected-old-policy-hash"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Preview a workspace-global replacement; explicitly apply with the old hash."""
    try:
        source = SourceDefinition.model_validate_json(manifest.read_text(encoding="utf-8"))
        result = replace_source(
            _workspace(ctx),
            source_id,
            source,
            apply=apply,
            expected_old_policy_hash=expected_old_policy_hash,
        )
    except AutomationConflictError as exc:
        _emit({"status": "conflict", "message": str(exc)}, as_json=True)
        raise typer.Exit(ExitCode.CONFLICT) from None
    except (AutomationRepositoryBusyError, WorkspaceBusyError) as exc:
        _emit({"status": "blocked", "message": str(exc)}, as_json=True)
        raise typer.Exit(ExitCode.REJECTED) from None
    except Exception as exc:
        _emit({"status": "rejected", "message": str(exc)}, as_json=True)
        raise typer.Exit(ExitCode.REJECTED) from None
    if _is_json(ctx, as_json):
        _emit(result.model_dump(mode="json"), as_json=True)
    else:
        console.print_json(result.model_dump_json(indent=2))
    raise typer.Exit(ExitCode.SUCCESS)


def _workspace(ctx: typer.Context) -> Path:
    workspace = ctx.obj.get("workspace")
    if not workspace:
        err_console.print("[red]Workspace must be specified via --workspace.[/red]")
        raise typer.Exit(ExitCode.USAGE_ERROR)
    return Path(workspace)


def _is_json(ctx: typer.Context, as_json: bool) -> bool:
    return as_json or bool(ctx.obj.get("json", False))


def _emit(value: object, *, as_json: bool) -> None:
    if as_json:
        if isinstance(value, dict) and "schema_version" not in value:
            value = {"schema_version": SCHEMA_VERSION, **value}
        sys.stdout.write(json.dumps(value, indent=2, ensure_ascii=False) + "\n")


def source_add_command(
    ctx: typer.Context,
    source_id: str = typer.Argument(..., help="Stable source policy ID."),
    seed_url: str = typer.Option(..., "--url", "--seed-url", help="HTTPS source seed URL."),
    source_type: SourceType = typer.Option(..., "--type", help="rss, atom, html, or sitemap."),
    allowed_hosts: list[str] = typer.Option(
        ..., "--allowed-host", help="Exact allowed host; repeat for multiple hosts."
    ),
    schedule: str = typer.Option(
        "manual", "--schedule", help="Schedule expression stored with policy."
    ),
    timezone: str = typer.Option("UTC", "--timezone"),
    robots_policy: RobotsPolicy = typer.Option(RobotsPolicy.FAIL_CLOSED, "--robots-policy"),
    max_response_bytes: int = typer.Option(10_000_000, "--max-response-bytes", min=1),
    redirect_policy: RedirectPolicy = typer.Option(RedirectPolicy.SAME_HOST, "--redirect-policy"),
    retention_policy: str = typer.Option("default", "--retention-policy"),
    policy_version: str = typer.Option("1.0", "--policy-version"),
    max_concurrent_requests: int = typer.Option(1, "--max-concurrent-requests", min=1),
    minimum_request_interval_seconds: float = typer.Option(
        0.0, "--minimum-request-interval-seconds", min=0.0
    ),
    daily_request_limit: int = typer.Option(100, "--daily-request-limit", min=1),
    allow_loopback_http_for_tests: bool = typer.Option(
        False,
        "--allow-loopback-http-for-tests",
        help="Explicit fixture-only exception; never implied by workspace mode.",
    ),
    as_json: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Register one durable source definition without probing it."""
    workspace = _workspace(ctx)
    output_json = _is_json(ctx, as_json)
    repository: SqlAlchemyAutomationRepository | None = None
    try:
        source = SourceDefinition(
            source_id=source_id,
            source_type=source_type,
            seed_url=seed_url,
            allowed_hosts=allowed_hosts,
            timezone=timezone,
            schedule=schedule,
            robots_policy=robots_policy,
            max_response_bytes=max_response_bytes,
            redirect_policy=redirect_policy,
            retention_policy=retention_policy,
            policy_version=policy_version,
            max_concurrent_requests=max_concurrent_requests,
            minimum_request_interval_seconds=minimum_request_interval_seconds,
            daily_request_limit=daily_request_limit,
            allow_loopback_http_for_tests=allow_loopback_http_for_tests,
        )
        repository = SqlAlchemyAutomationRepository(workspace)
        service = AutomationStateService(repository)
        stored = service.register_source(source)
    except AutomationConflictError as exc:
        if output_json:
            _emit({"status": "conflict", "message": str(exc)}, as_json=True)
        else:
            err_console.print(f"[red]Source add conflict: {exc}[/red]")
        raise typer.Exit(ExitCode.CONFLICT) from None
    except Exception as exc:
        if output_json:
            _emit({"status": "rejected", "message": str(exc)}, as_json=True)
        else:
            err_console.print(f"[red]Source add rejected: {exc}[/red]")
        raise typer.Exit(ExitCode.REJECTED) from None
    finally:
        if repository is not None:
            repository.close()

    if output_json:
        _emit({"status": "ok", "source": stored.model_dump(mode="json")}, as_json=True)
    else:
        console.print(f"[green]Source registered:[/green] {stored.source_id}")
    raise typer.Exit(ExitCode.SUCCESS)


def source_list_command(
    ctx: typer.Context,
    enabled_only: bool = typer.Option(False, "--enabled-only"),
    as_json: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """List source definitions in stable source-id order."""
    workspace = _workspace(ctx)
    output_json = _is_json(ctx, as_json)
    repository: SqlAlchemyAutomationRepository | None = None
    try:
        repository = SqlAlchemyAutomationRepository(workspace)
        sources = repository.list_sources(enabled_only=enabled_only)
    except AutomationRepositoryError as exc:
        if output_json:
            _emit({"status": "rejected", "message": str(exc)}, as_json=True)
        else:
            err_console.print(f"[red]Source list rejected: {exc}[/red]")
        raise typer.Exit(ExitCode.REJECTED) from None
    finally:
        if repository is not None:
            repository.close()
    if output_json:
        _emit(
            {"status": "ok", "sources": [s.model_dump(mode="json") for s in sources]}, as_json=True
        )
    else:
        table = Table(title="Source Policies")
        table.add_column("ID")
        table.add_column("Type")
        table.add_column("Seed URL")
        table.add_column("Enabled")
        for source in sources:
            table.add_row(
                source.source_id,
                source.source_type.value,
                source.seed_url,
                "yes" if source.enabled else "no",
            )
        console.print(table)
    raise typer.Exit(ExitCode.SUCCESS)


def source_show_command(
    ctx: typer.Context,
    source_id: str = typer.Argument(...),
    as_json: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Show one source policy without network access."""
    workspace = _workspace(ctx)
    output_json = _is_json(ctx, as_json)
    repository: SqlAlchemyAutomationRepository | None = None
    try:
        repository = SqlAlchemyAutomationRepository(workspace)
        source = repository.get_source(source_id)
    except AutomationRepositoryError as exc:
        if output_json:
            _emit({"status": "rejected", "message": str(exc)}, as_json=True)
        else:
            err_console.print(f"[red]Source show rejected: {exc}[/red]")
        raise typer.Exit(ExitCode.REJECTED) from None
    finally:
        if repository is not None:
            repository.close()
    if source is None:
        if output_json:
            _emit({"status": "not_found", "source_id": source_id}, as_json=True)
        else:
            err_console.print(f"[red]Source '{source_id}' not found.[/red]")
        raise typer.Exit(ExitCode.REJECTED) from None
    if output_json:
        _emit({"status": "ok", "source": source.model_dump(mode="json")}, as_json=True)
    else:
        console.print_json(json.dumps(source.model_dump(mode="json"), ensure_ascii=False))
    raise typer.Exit(ExitCode.SUCCESS)


def _source_toggle(ctx: typer.Context, source_id: str, *, enabled: bool, as_json: bool) -> None:
    workspace = _workspace(ctx)
    output_json = _is_json(ctx, as_json)
    repository: SqlAlchemyAutomationRepository | None = None
    try:
        repository = SqlAlchemyAutomationRepository(workspace)
        current = repository.get_source(source_id)
        if current is None:
            raise AutomationNotFoundError(f"Source '{source_id}' does not exist")
        service = AutomationStateService(repository)
        updated = service.set_source_enabled(
            source_id, enabled=enabled, expected_enabled=current.enabled
        )
    except AutomationNotFoundError as exc:
        if output_json:
            _emit({"status": "not_found", "message": str(exc)}, as_json=True)
        else:
            err_console.print(f"[red]{exc}[/red]")
        raise typer.Exit(ExitCode.REJECTED) from None
    except AutomationConflictError as exc:
        if output_json:
            _emit({"status": "conflict", "message": str(exc)}, as_json=True)
        else:
            err_console.print(f"[red]Source state conflict: {exc}[/red]")
        raise typer.Exit(ExitCode.CONFLICT) from None
    except AutomationRepositoryError as exc:
        if output_json:
            _emit({"status": "rejected", "message": str(exc)}, as_json=True)
        else:
            err_console.print(f"[red]Source state update rejected: {exc}[/red]")
        raise typer.Exit(ExitCode.REJECTED) from None
    finally:
        if repository is not None:
            repository.close()
    if output_json:
        _emit({"status": "ok", "source": updated.model_dump(mode="json")}, as_json=True)
    else:
        console.print(f"[green]Source {'resumed' if enabled else 'paused'}:[/green] {source_id}")
    raise typer.Exit(ExitCode.SUCCESS)


def source_pause_command(
    ctx: typer.Context,
    source_id: str = typer.Argument(...),
    as_json: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Pause one source using an enabled-state CAS."""
    _source_toggle(ctx, source_id, enabled=False, as_json=as_json)


def source_resume_command(
    ctx: typer.Context,
    source_id: str = typer.Argument(...),
    as_json: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Resume one source using an enabled-state CAS."""
    _source_toggle(ctx, source_id, enabled=True, as_json=as_json)


def source_probe_command(
    ctx: typer.Context,
    source_id: str = typer.Argument(...),
    fixture: Path | None = typer.Option(
        None,
        "--fixture",
        help="Explicit offline HTTP fixture JSON.",
    ),
    live: bool = typer.Option(
        False,
        "--live",
        help="Explicitly enable the bounded real-network transport for an authorized gate.",
    ),
    user_agent: str | None = typer.Option(
        None,
        "--user-agent",
        help="Required with --live; include a public contact URL or email.",
    ),
    probe_id: str | None = typer.Option(None, "--probe-id", help="Stable fixture probe ID."),
    run_id: str | None = typer.Option(
        None,
        "--run-id",
        help="Optional Research Run to bind retrieval failure/recovery records to.",
    ),
    network_profile: Path | None = typer.Option(
        None,
        "--network-profile",
        help="Explicit network profile; it never enables --live by itself.",
    ),
    as_json: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Run a bounded fixture probe or an explicitly authorized live probe."""
    workspace = _workspace(ctx)
    output_json = _is_json(ctx, as_json)
    if fixture is not None and live:
        rejection = {
            "status": "rejected",
            "reason": "probe_modes_conflict",
            "message": "--fixture and --live cannot be used together.",
        }
        if output_json:
            _emit(rejection, as_json=True)
        else:
            err_console.print(f"[red]{rejection['message']}[/red]")
        raise typer.Exit(ExitCode.REJECTED) from None
    if live and (not user_agent or not user_agent.strip()):
        rejection = {
            "status": "rejected",
            "reason": "live_user_agent_required",
            "message": "--live requires a non-empty --user-agent with a public contact.",
        }
        if output_json:
            _emit(rejection, as_json=True)
        else:
            err_console.print(f"[red]{rejection['message']}[/red]")
        raise typer.Exit(ExitCode.REJECTED) from None
    if live:
        try:
            user_agent = validate_contact_user_agent(user_agent or "")
        except ValueError as exc:
            rejection = {
                "status": "rejected",
                "reason": "live_user_agent_contact_invalid",
                "message": str(exc),
            }
            if output_json:
                _emit(rejection, as_json=True)
            else:
                err_console.print(f"[red]{rejection['message']}[/red]")
            raise typer.Exit(ExitCode.REJECTED) from None
    if fixture is None and not live:
        rejection = {
            "status": "rejected",
            "reason": "real_probe_disabled",
            "message": "Source probe requires --fixture, or explicit --live authorization.",
        }
        if output_json:
            _emit(rejection, as_json=True)
        else:
            err_console.print(f"[red]{rejection['message']}[/red]")
        raise typer.Exit(ExitCode.REJECTED) from None

    repository: SqlAlchemyAutomationRepository | None = None
    port: HttpxHttpPort | FixtureHttpPort | ProfiledHttpPort | None = None
    resolver: SystemDnsResolver | FixtureDnsResolver
    mode = "live" if live else "fixture"
    profile_binding: NetworkProfileBinding | None = None
    try:
        repository = SqlAlchemyAutomationRepository(workspace)
        source = repository.get_source(source_id)
        if source is None:
            raise AutomationNotFoundError(f"Source '{source_id}' does not exist")
        if network_profile is not None:
            profile_binding = NetworkProfileBinding.from_path(network_profile)
        if live:
            assert user_agent is not None  # guarded above
            if profile_binding is None:
                port = HttpxHttpPort()
            else:
                port = build_profiled_http_port(source, profile_binding)
            resolver = SystemDnsResolver()
            policy = RetrievalPolicy(user_agent=user_agent.strip())
        else:
            if fixture is None:  # pragma: no cover - guarded above
                raise ValueError("fixture path is required when live mode is disabled")
            fixture_port, payload = FixtureHttpPort.from_file(fixture)
            if profile_binding is None:
                port = fixture_port
            else:
                port = build_profiled_http_port(
                    source,
                    profile_binding,
                    fixture_port=fixture_port,
                )
            resolver = FixtureDnsResolver.from_json(payload, source.allowed_hosts)
            policy = RetrievalPolicy(allow_insecure_loopback_http_for_tests=True)
        retriever = SourceRetriever(
            source,
            http_port=port,
            artifact_store=ArtifactStore(workspace),
            state_service=AutomationStateService(repository),
            resolver=resolver,
            policy=policy,
        )
        result = retriever.probe(probe_id=probe_id, run_id=run_id)
    except AutomationNotFoundError as exc:
        if output_json:
            _emit({"status": "not_found", "message": str(exc)}, as_json=True)
        else:
            err_console.print(f"[red]{exc}[/red]")
        raise typer.Exit(ExitCode.REJECTED) from None
    except AutomationConflictError as exc:
        if output_json:
            _emit({"status": "conflict", "message": str(exc)}, as_json=True)
        else:
            err_console.print(f"[red]Source probe conflict: {exc}[/red]")
        raise typer.Exit(ExitCode.CONFLICT) from None
    except (AutomationRepositoryError, ValueError, OSError) as exc:
        if output_json:
            _emit({"status": "rejected", "message": str(exc)}, as_json=True)
        else:
            err_console.print(f"[red]Source probe rejected: {exc}[/red]")
        raise typer.Exit(ExitCode.REJECTED) from None
    finally:
        if port is not None:
            port.close()
        if repository is not None:
            repository.close()

    route_ledger = (
        [dict(event) for event in port.events] if isinstance(port, ProfiledHttpPort) else []
    )
    for event in route_ledger:
        event["result_class"] = result.result_class.value
        if result.error_code is not None and event.get("error_code") is None:
            event["error_code"] = result.error_code

    successful = result.result_class in {FetchResultClass.SUCCESS, FetchResultClass.NO_CHANGE}
    value: dict[str, Any] = {
        "status": "ok" if successful else "rejected",
        "mode": mode,
        "network_profile": profile_binding.evidence() if profile_binding is not None else None,
        "route_ledger": route_ledger,
        "result": result.model_dump(mode="json"),
    }
    if output_json:
        _emit(value, as_json=True)
    else:
        console.print(
            f"[{'green' if successful else 'red'}]{mode.title()} probe {result.result_class.value}:[/"
            f"{'green' if successful else 'red'}] "
            f"{result.source_id}; requests={result.request_count}"
        )
    raise typer.Exit(ExitCode.SUCCESS if successful else ExitCode.REJECTED)
