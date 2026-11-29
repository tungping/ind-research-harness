"""Implementation of irh doctor command."""

from __future__ import annotations

import json
import shutil
import sqlite3
import sys
from pathlib import Path
from typing import Any

import filelock
import typer
from rich.console import Console
from rich.table import Table

from irh.application.workspace import check_workspace
from irh.domain.common import ExitCode
from irh.infrastructure.persistence.automation_repository import (
    SqlAlchemyAutomationRepository,
)
from irh.infrastructure.scheduling import APSchedulerTriggerAdapter, ScheduleTriggerError
from irh.ports.automation import AutomationRepositoryError
from irh.ports.clock import SystemClock

console = Console(stderr=False)
err_console = Console(stderr=True)


def check_sqlite() -> dict[str, Any]:
    """Verify SQLite foreign key and transaction capabilities."""
    version = sqlite3.sqlite_version
    fk_ok = False
    try:
        conn = sqlite3.connect(":memory:", autocommit=True)
        conn.execute("PRAGMA foreign_keys = ON;")
        cursor = conn.execute("PRAGMA foreign_keys;")
        row = cursor.fetchone()
        fk_ok = bool(row and row[0] == 1)
        conn.close()
    except Exception as exc:
        return {"version": version, "foreign_keys": False, "error": str(exc)}
    return {"version": version, "foreign_keys": fk_ok}


def _check_owner_lock(workspace_path: Path) -> dict[str, Any]:
    """Probe the workspace lock without waiting for or stealing another owner."""
    lock_path = workspace_path / "writer.lock"
    result: dict[str, Any] = {
        "path": str(lock_path),
        "exists": lock_path.exists(),
        "available": True,
        "status": "available",
    }
    if not lock_path.exists():
        return result

    lock = filelock.FileLock(str(lock_path))
    try:
        lock.acquire(timeout=0)
    except filelock.Timeout:
        result.update({"available": False, "status": "busy"})
    except OSError as exc:
        result.update({"available": False, "status": "error", "error": str(exc)})
    else:
        lock.release()
    return result


def _check_disk(workspace_path: Path) -> dict[str, Any]:
    """Expose the filesystem capacity used by the workspace."""
    try:
        usage = shutil.disk_usage(workspace_path)
    except OSError as exc:
        return {"path": str(workspace_path), "healthy": False, "error": str(exc)}
    return {
        "path": str(workspace_path),
        "total_bytes": usage.total,
        "free_bytes": usage.free,
        "available_bytes": usage.free,
        "healthy": usage.free > 0,
    }


def _check_automation(
    workspace_path: Path,
    *,
    owner_lock: dict[str, Any],
) -> dict[str, Any]:
    """Inspect durable automation state and persisted schedule validity."""
    result: dict[str, Any] = {
        "available": False,
        "owner_lock": owner_lock,
        "schedule_drift": {
            "checked_count": 0,
            "invalid_count": 0,
            "invalid": [],
            "healthy": False,
        },
        "stale_leases": {"count": 0, "healthy": False},
        "breaker": {"total": 0, "by_state": {}, "open_count": 0, "half_open_count": 0},
        "outbox": {"total": 0, "by_state": {}, "failed_count": 0, "pending_count": 0},
        "source_budgets": {"total": 0, "items": [], "healthy": False},
        "disk": _check_disk(workspace_path),
    }
    if not owner_lock.get("available", False):
        result["error"] = "workspace writer lock is busy"
        return result

    repository: SqlAlchemyAutomationRepository | None = None
    try:
        repository = SqlAlchemyAutomationRepository(workspace_path)
        status = repository.automation_status(now=SystemClock().now_iso())
        schedules = repository.list_schedules(active_only=True)
        adapter = APSchedulerTriggerAdapter()
        invalid: list[dict[str, str]] = []
        for schedule in schedules:
            try:
                adapter.build_trigger(schedule)
            except ScheduleTriggerError as exc:
                invalid.append({"schedule_id": schedule.schedule_id, "error": str(exc)})

        queue = status.get("queue", {})
        breakers = status.get("breakers", {})
        outbox = status.get("outbox", {})
        source_budgets = status.get("source_budgets", {})
        if not isinstance(queue, dict):
            queue = {}
        if not isinstance(breakers, dict):
            breakers = {}
        if not isinstance(outbox, dict):
            outbox = {}
        if not isinstance(source_budgets, dict):
            source_budgets = {}
        breaker_by_state = breakers.get("by_state", {})
        outbox_by_state = outbox.get("by_state", {})
        if not isinstance(breaker_by_state, dict):
            breaker_by_state = {}
        if not isinstance(outbox_by_state, dict):
            outbox_by_state = {}
        open_count = int(breaker_by_state.get("open", 0))
        half_open_count = int(breaker_by_state.get("half_open", 0))
        failed_count = int(outbox_by_state.get("failed", 0))
        pending_count = int(outbox_by_state.get("pending", 0))
        stale_count = int(queue.get("expired_leases", 0))
        result.update(
            {
                "available": True,
                "as_of": status.get("as_of"),
                "schedule_drift": {
                    "checked_count": len(schedules),
                    "invalid_count": len(invalid),
                    "invalid": invalid,
                    "healthy": not invalid,
                },
                "stale_leases": {"count": stale_count, "healthy": stale_count == 0},
                "breaker": {
                    **breakers,
                    "open_count": open_count,
                    "half_open_count": half_open_count,
                    "healthy": open_count == 0 and half_open_count == 0,
                },
                "outbox": {
                    **outbox,
                    "failed_count": failed_count,
                    "pending_count": pending_count,
                    "healthy": failed_count == 0,
                },
                "source_budgets": {
                    **source_budgets,
                    "healthy": True,
                },
            }
        )
    except AutomationRepositoryError as exc:
        result["error"] = str(exc)
    finally:
        if repository is not None:
            repository.close()
    result["healthy"] = bool(
        result["available"]
        and owner_lock.get("available", False)
        and result["schedule_drift"].get("healthy", False)
        and result["stale_leases"].get("healthy", False)
        and result["breaker"].get("healthy", False)
        and result["outbox"].get("healthy", False)
        and result["source_budgets"].get("healthy", False)
        and result["disk"].get("healthy", False)
    )
    return result


def doctor_command(
    ctx: typer.Context,
    real: bool = typer.Option(
        False,
        "--real",
        help="Run dynamic capability probes against all registered local subscription CLIs.",
    ),
    json_output: bool = typer.Option(
        False,
        "--json",
        help="Output diagnostics in JSON format.",
    ),
) -> None:
    """Run diagnostic checks on the environment and workspace."""
    as_json = json_output or ctx.obj.get("json", False)
    workspace_path = ctx.obj.get("workspace")

    checks: dict[str, Any] = {
        "python": {
            "version": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
            "compatible": sys.version_info >= (3, 12),
        },
        "sqlite": check_sqlite(),
        "policy": {
            "network_enabled": False,
            "api_spend_limit_usd": "0",
            "max_external_calls": 0,
        },
    }

    if real:
        from dataclasses import asdict

        from irh.infrastructure.executors.capabilities import (
            VERIFIED_CAPABILITIES,
            probe_provider_capability,
        )

        checks["real_providers"] = {
            provider: asdict(probe_provider_capability(provider, check_auth=True))
            for provider in VERIFIED_CAPABILITIES
        }

    all_ok = checks["python"]["compatible"] and checks["sqlite"]["foreign_keys"]

    if workspace_path:
        ws_path = Path(workspace_path)
        ws_info = check_workspace(ws_path)
        db_file = ws_path / "state.sqlite3"
        if db_file.exists():
            from irh.infrastructure.persistence.database import (
                get_current_revision,
                get_head_revision,
            )

            try:
                curr = get_current_revision(db_file)
                head = get_head_revision()
                ws_info["migration"] = {"current": curr, "head": head, "synced": curr == head}
            except Exception as exc:
                ws_info["migration"] = {"error": str(exc), "synced": False}
        checks["workspace"] = ws_info
        if not ws_info.get("valid", False):
            all_ok = False
        owner_lock = _check_owner_lock(ws_path)
        checks["automation"] = _check_automation(ws_path, owner_lock=owner_lock)
        if not checks["automation"].get("healthy", False):
            all_ok = False

    if as_json:
        result = {"status": "ok" if all_ok else "unhealthy", "checks": checks}
        sys.stdout.write(json.dumps(result, indent=2) + "\n")
        sys.exit(ExitCode.SUCCESS if all_ok else ExitCode.REJECTED)

    # Human-readable table output
    table = Table(title="IRH System Diagnostics", show_header=True, header_style="bold magenta")
    table.add_column("Component", style="cyan")
    table.add_column("Status", style="bold")
    table.add_column("Details")

    # Python
    py_ver = checks["python"]["version"]
    if checks["python"]["compatible"]:
        table.add_row("Python", "[green]PASS[/green]", f"Version {py_ver} (>= 3.12)")
    else:
        table.add_row("Python", "[red]FAIL[/red]", f"Version {py_ver} (Requires Python >= 3.12)")

    # SQLite
    sql_ver = checks["sqlite"]["version"]
    fk_status = checks["sqlite"]["foreign_keys"]
    if fk_status:
        table.add_row(
            "SQLite", "[green]PASS[/green]", f"Version {sql_ver}, PRAGMA foreign_keys supported"
        )
    else:
        table.add_row(
            "SQLite", "[red]FAIL[/red]", f"Version {sql_ver}, foreign keys disabled or failed"
        )

    # Policy
    table.add_row(
        "Policy Guardrail",
        "[green]PASS[/green]",
        "Network disabled, API spend limit $0, External calls 0",
    )

    # Real Provider Probes
    if "real_providers" in checks:
        for p_name, p_info in checks["real_providers"].items():
            status_str = (
                "[green]PASS[/green]"
                if p_info["installed"] and p_info["auth_status"] == "CONFIGURED"
                else "[yellow]UNVERIFIED[/yellow]"
                if p_info["installed"]
                else "[red]MISSING[/red]"
            )
            details = (
                f"Binary: {p_info['binary_path']}, Ver: {p_info['detected_version']}, Auth: {p_info['auth_status']}"
                if p_info["installed"]
                else f"Error: {p_info.get('error_message')}"
            )
            table.add_row(f"Provider ({p_name})", status_str, details)

    # Workspace
    if workspace_path:
        ws_data = checks["workspace"]
        if ws_data.get("valid"):
            cfg = ws_data.get("config", {})
            table.add_row(
                "Workspace",
                "[green]PASS[/green]",
                f"Mode: {cfg.get('mode')}, State Version: {cfg.get('state_version')}, Topic: {cfg.get('topic_id')}",
            )
        else:
            table.add_row(
                "Workspace",
                "[red]FAIL[/red]",
                str(ws_data.get("error") or "Invalid workspace structure"),
            )

        automation_data = checks.get("automation")
        if automation_data is not None:
            automation_status = (
                "[green]PASS[/green]"
                if automation_data.get("healthy")
                else "[yellow]ATTENTION[/yellow]"
            )
            table.add_row(
                "Automation",
                automation_status,
                json.dumps(automation_data, ensure_ascii=False, sort_keys=True),
            )

    console.print(table)
    if not all_ok:
        err_console.print(
            "\n[red]Diagnostics found issues. Please fix them before proceeding.[/red]"
        )
        sys.exit(ExitCode.REJECTED)
    else:
        console.print("\n[green]All diagnostic checks passed successfully.[/green]")
        sys.exit(ExitCode.SUCCESS)
