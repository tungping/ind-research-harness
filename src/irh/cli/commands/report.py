"""Implementation of irh report commands."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from irh.application.html_visualizer import export_workspace_html_report
from irh.application.paper_sandbox import run_epistemic_paper_simulation
from irh.application.reporting import ReportNotFoundError, ReportService, ReportServiceError
from irh.application.storyline_replay import export_storyline_replay_html
from irh.application.web_dashboard import create_dashboard_http_server
from irh.domain.common import ExitCode

console = Console(stderr=False)
err_console = Console(stderr=True)


def report_build_command(
    ctx: typer.Context,
    window: str = typer.Option(
        ..., "--window", "-w", help="Report window (e.g. 2026-09-01/2026-09-05)"
    ),
    topic: str | None = typer.Option(None, "--topic", "-t", help="Topic ID to report on"),
    run: str | None = typer.Option(None, "--run", "-r", help="Run ID associated with report"),
    force: bool = typer.Option(
        False, "--force", "-f", help="Force rebuild bypassing cached artifact"
    ),
    json_output: bool = typer.Option(False, "--json", help="Output in JSON format."),
    incremental: bool = typer.Option(
        False, "--incremental", help="Window-scoped [start,end) Pulse."
    ),
    timezone: str = typer.Option("UTC", "--timezone", help="IANA timezone for date boundaries."),
    knowledge_cutoff: str | None = typer.Option(
        None, "--knowledge-cutoff", help="Aware ISO cutoff; defaults to min(end, now)."
    ),
    schedule: str | None = typer.Option(
        None, "--schedule", help="Scope collection to this topic's schedule."
    ),
) -> None:
    """Build a Daily Pulse research report for the specified window."""
    workspace_path = ctx.obj.get("workspace")
    if not workspace_path:
        err_console.print("[red]Error: Workspace must be specified via --workspace.[/red]")
        sys.exit(ExitCode.USAGE_ERROR)

    ws_dir = Path(workspace_path)
    as_json = json_output or ctx.obj.get("json", False)

    service = ReportService(ws_dir)
    try:
        result = service.build_pulse_report(
            window=window,
            topic_id=topic,
            run_id=run,
            force=force,
            incremental=incremental,
            timezone=timezone,
            knowledge_cutoff=knowledge_cutoff,
            schedule_id=schedule,
        )
    except ReportServiceError as exc:
        err_console.print(f"[red]Report build failed: {exc}[/red]")
        service.close()
        sys.exit(ExitCode.REJECTED)
    finally:
        service.close()

    if as_json:
        sys.stdout.write(json.dumps(result.model_dump(), indent=2) + "\n")
    else:
        if result.reused_existing:
            console.print("[cyan]Reused existing report artifact (idempotent):[/cyan]")
        else:
            console.print("[green]Daily Pulse report built successfully:[/green]")
        console.print(f"  Build ID:       {result.build_id}")
        console.print(f"  Topic ID:       {result.topic_id}")
        console.print(f"  Window:         {result.window}")
        console.print(f"  State Version:  v{result.state_version}")
        console.print(f"  Artifact Path:  {result.artifact_path}")
        console.print(f"  Artifact Hash:  {result.artifact_hash}")

    sys.exit(ExitCode.SUCCESS)


def report_view_command(
    ctx: typer.Context,
    build_id: str = typer.Argument(..., help="Report build ID to view"),
    json_output: bool = typer.Option(False, "--json", help="Output in JSON format."),
) -> None:
    """View an immutable report artifact with dynamic post-publication correction notices."""
    workspace_path = ctx.obj.get("workspace")
    if not workspace_path:
        err_console.print("[red]Error: Workspace must be specified via --workspace.[/red]")
        sys.exit(ExitCode.USAGE_ERROR)

    ws_dir = Path(workspace_path)
    as_json = json_output or ctx.obj.get("json", False)

    service = ReportService(ws_dir)
    try:
        content, notice = service.view_report(build_id=build_id)
    except ReportNotFoundError as exc:
        err_console.print(f"[red]Error: {exc}[/red]")
        service.close()
        sys.exit(ExitCode.REJECTED)
    except Exception as exc:
        err_console.print(f"[red]Error viewing report: {exc}[/red]")
        service.close()
        sys.exit(ExitCode.REJECTED)
    finally:
        service.close()

    if as_json:
        payload = {
            "build_id": build_id,
            "content": content,
            "has_corrections": notice is not None,
            "correction_notice": notice.model_dump() if notice else None,
        }
        sys.stdout.write(json.dumps(payload, indent=2) + "\n")
    else:
        sys.stdout.write(content + "\n")

    sys.exit(ExitCode.SUCCESS)


def report_html_command(
    ctx: typer.Context,
    out: Path = typer.Option(
        ...,
        "--out",
        "-o",
        help="Output file path for the single-file offline HTML report (outside workspace).",
    ),
    from_version: int | None = typer.Option(
        None,
        "--from-version",
        help="Starting Canonical State version (>= 0; defaults to 0).",
    ),
    to_version: int | None = typer.Option(
        None,
        "--to-version",
        help="Target Canonical State version (>= from-version; defaults to current head).",
    ),
    title: str | None = typer.Option(
        None,
        "--title",
        help="Custom page title for the generated HTML report.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Output summary in JSON format."),
) -> None:
    """Export a read-only single-file offline interactive HTML report for the workspace."""
    workspace_path = ctx.obj.get("workspace")
    as_json = json_output or ctx.obj.get("json", False)
    if not workspace_path:
        payload = {"status": "REJECTED", "error": "EXPLICIT_EXISTING_WORKSPACE_REQUIRED"}
        if as_json:
            typer.echo(json.dumps(payload, ensure_ascii=False))
        else:
            err_console.print("[red]Error: Workspace must be specified via --workspace.[/red]")
        raise typer.Exit(ExitCode.USAGE_ERROR)

    try:
        result = export_workspace_html_report(
            Path(workspace_path),
            out_path=out,
            from_version=from_version,
            to_version=to_version,
            title=title,
        )
    except (ValueError, OSError, sqlite3.Error) as exc:
        payload = {"status": "REJECTED", "error": str(exc)}
        if as_json:
            typer.echo(json.dumps(payload, ensure_ascii=False))
        else:
            err_console.print(f"[red]HTML report export failed: {exc}[/red]")
        raise typer.Exit(ExitCode.REJECTED) from exc

    if as_json:
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        console.print("[green]Single-file offline HTML interactive report exported:[/green]")
        console.print(f"  Workspace ID:   {result['workspace_id']}")
        console.print(f"  Topic ID:       {result['topic_id']}")
        console.print(f"  State Range:    v{result['from_version']} -> v{result['to_version']}")
        console.print(f"  Output Path:    {result['output_path']}")
        console.print(f"  SHA-256:        {result['output_sha256']}")
        console.print(f"  Byte Length:    {result['byte_length']}")
    raise typer.Exit(ExitCode.SUCCESS)


def report_replay_command(
    ctx: typer.Context,
    out: Path = typer.Option(
        ...,
        "--out",
        "-o",
        help="Output file path for the single-file Storyline & Forecast Replay HTML player.",
    ),
    scenario: str = typer.Option(
        "all",
        "--scenario",
        "-s",
        help="Replay scenario ('all', 'chips-memory', or 'bea-pce-2026-08').",
    ),
    title: str | None = typer.Option(
        None,
        "--title",
        help="Custom page title for the generated Storyline Replay HTML.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Output summary in JSON format."),
) -> None:
    """Export a read-only single-file Storyline & Preregistered Forecast Replay HTML player."""
    workspace_path = ctx.obj.get("workspace")
    as_json = json_output or ctx.obj.get("json", False)
    demo_ws = Path(workspace_path) if workspace_path else None
    try:
        result = export_storyline_replay_html(
            out_path=out,
            scenario=scenario,
            demo_workspace=demo_ws,
            title=title,
        )
    except (ValueError, OSError, sqlite3.Error) as exc:
        payload = {"status": "REJECTED", "error": str(exc)}
        if as_json:
            typer.echo(json.dumps(payload, ensure_ascii=False))
        else:
            err_console.print(f"[red]Storyline replay HTML export failed: {exc}[/red]")
        raise typer.Exit(ExitCode.REJECTED) from exc

    if as_json:
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        console.print("[green]Storyline & Forecast Replay HTML exported:[/green]")
        console.print(f"  Scenario:       {result['scenario']}")
        console.print(f"  Storylines:     {', '.join(result['storyline_ids'])}")
        console.print(f"  Output Path:    {result['output_path']}")
        console.print(f"  SHA-256:        {result['output_sha256']}")
        console.print(f"  Byte Length:    {result['byte_length']}")
    raise typer.Exit(ExitCode.SUCCESS)


def report_serve_command(
    ctx: typer.Context,
    host: str = typer.Option(
        "127.0.0.1",
        "--host",
        help="Loopback address to bind ('127.0.0.1', 'localhost', or '::1').",
    ),
    port: int = typer.Option(
        8765,
        "--port",
        "-p",
        help="TCP port for the local read-only Web Dashboard server.",
    ),
    title: str | None = typer.Option(
        None,
        "--title",
        help="Custom page title for the local Web Dashboard.",
    ),
) -> None:
    """Start a local loopback-only read-only Web Dashboard server (?mode=ro)."""
    workspace_path = ctx.obj.get("workspace")
    if not workspace_path:
        err_console.print("[red]Error: Workspace must be specified via --workspace.[/red]")
        raise typer.Exit(ExitCode.USAGE_ERROR)

    try:
        server = create_dashboard_http_server(
            Path(workspace_path),
            host=host,
            port=port,
            title=title,
        )
    except (ValueError, OSError, sqlite3.Error) as exc:
        err_console.print(f"[red]Failed to start read-only Web Dashboard: {exc}[/red]")
        raise typer.Exit(ExitCode.REJECTED) from exc

    raw_host, bound_port = server.server_address[:2]
    bound_host = raw_host.decode("utf-8") if isinstance(raw_host, bytes) else str(raw_host)
    console.print(
        f"[bold green]IRH Local Read-Only Web Dashboard listening on[/bold green] "
        f"[cyan]http://{bound_host}:{bound_port}/[/cyan] (Press Ctrl+C to stop)"
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    raise typer.Exit(ExitCode.SUCCESS)


def report_paper_sim_command(
    ctx: typer.Context,
    initial_capital: float = typer.Option(
        10000.0,
        "--initial-capital",
        help="Initial virtual capital in USD (default: 10000.00).",
    ),
    cost_bps: float = typer.Option(
        10.0,
        "--cost-bps",
        help="Transaction cost and slippage in basis points (default: 10.0 bps).",
    ),
    out: Path | None = typer.Option(
        None,
        "--out",
        "-o",
        help="Optional output path to write the full paper simulation JSON ledger.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Output full ledger in JSON format."),
) -> None:
    """Run the read-only Epistemic Paper Portfolio Sandbox simulation (default US$10,000.00)."""
    workspace_path = ctx.obj.get("workspace")
    as_json = json_output or ctx.obj.get("json", False)
    ws_dir = Path(workspace_path) if workspace_path else None

    try:
        result = run_epistemic_paper_simulation(
            workspace=ws_dir,
            initial_capital_usd=str(initial_capital),
            cost_bps=str(cost_bps),
            out_path=out,
        )
    except (ValueError, OSError, sqlite3.Error) as exc:
        payload = {"status": "REJECTED", "error": str(exc)}
        if as_json:
            typer.echo(json.dumps(payload, ensure_ascii=False))
        else:
            err_console.print(f"[red]Paper simulation failed: {exc}[/red]")
        raise typer.Exit(ExitCode.REJECTED) from exc

    if as_json:
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2))
        raise typer.Exit(ExitCode.SUCCESS)

    params = result["parameters"]
    comp = result["comparison_summary"]
    console.print(
        f"\n[bold cyan]IRH Epistemic Paper Portfolio Sandbox[/bold cyan] "
        f"(Initial Capital: [bold]US${params['initial_capital_usd']}[/bold], "
        f"Instrument: [cyan]{params['instrument_id']}[/cyan], "
        f"Cost: {params['transaction_cost_bps']} bps)"
    )
    console.print(
        f"[yellow]{result['governance_notice']['non_investment_advice_disclaimer']}[/yellow]\n"
    )

    cmp_table = Table(
        title="3-Strategy Performance Comparison (US$10,000.00 Base)", show_header=True
    )
    cmp_table.add_column("Strategy", style="bold")
    cmp_table.add_column("Initial Capital", justify="right")
    cmp_table.add_column("Final NAV (USD)", justify="right", style="cyan")
    cmp_table.add_column("Net PnL (USD)", justify="right")
    cmp_table.add_column("Total Return", justify="right")
    cmp_table.add_column("Max Drawdown", justify="right")
    cmp_table.add_column("Fees (USD)", justify="right")
    cmp_table.add_column("Trades", justify="right")

    for key in ("irh_epistemic", "naive_chaser", "buy_and_hold"):
        st = result["strategies"][key]
        cmp_table.add_row(
            st["strategy_name"],
            f"${st['initial_capital_usd']}",
            f"${st['final_nav_usd']}",
            f"${st['net_pnl_usd']}",
            f"{st['total_return_pct']}%",
            f"{st['max_drawdown_pct']}%",
            f"${st['total_fees_usd']}",
            str(st["trade_count"]),
        )
    console.print(cmp_table)
    console.print(
        f"  • Excess NAV vs. Naive Headline Chaser: [bold green]+${comp['excess_nav_vs_naive_usd']}[/bold green] "
        f"([green]+{comp['excess_return_vs_naive_pct']}%[/green])\n"
        f"  • Excess NAV vs. Buy & Hold Benchmark:  [bold green]+${comp['excess_nav_vs_buy_and_hold_usd']}[/bold green] "
        f"([green]+{comp['excess_return_vs_buy_and_hold_pct']}%[/green])\n"
    )

    step_table = Table(
        title="IRH Epistemic Conviction Policy — Step-by-Step Ledger", show_header=True
    )
    step_table.add_column("Step / Date", style="cyan")
    step_table.add_column("State")
    step_table.add_column("Epistemic Signal")
    step_table.add_column("Action")
    step_table.add_column("Weight", justify="right")
    step_table.add_column("Exec -> Close", justify="right")
    step_table.add_column("Cash (USD)", justify="right")
    step_table.add_column("Close NAV (USD)", justify="right", style="bold")
    step_table.add_column("Cum Ret", justify="right")

    for row in result["strategies"]["irh_epistemic"]["steps"]:
        step_table.add_row(
            f"D{row['step']} ({row['date']})",
            row["state_transition"],
            row["epistemic_signal"],
            row["action"],
            row["target_weight"],
            f"${row['exec_price_usd']} -> ${row['close_price_usd']}",
            f"${row['cash_usd']}",
            f"${row['close_nav_usd']}",
            f"{row['cumulative_return_pct']}%",
        )
    console.print(step_table)
    if result.get("output_path"):
        console.print(
            f"\n[green]Saved paper simulation ledger JSON:[/green] {result['output_path']}"
        )
    raise typer.Exit(ExitCode.SUCCESS)
