"""CLI command for 'irh ui' (v0.5 Porcelain Unified Visualization & Dashboard Launcher)."""

from __future__ import annotations

import json
import sys
import webbrowser
from pathlib import Path

import typer
from rich.console import Console

from irh import __version__
from irh.application.html_visualizer import export_workspace_html_report
from irh.application.paper_sandbox import run_epistemic_paper_simulation
from irh.application.storyline_replay import export_storyline_replay_html
from irh.application.web_dashboard import create_dashboard_http_server
from irh.application.web_studio import create_studio_http_server
from irh.domain.common import ExitCode

console = Console(stderr=False)
err_console = Console(stderr=True)

VALID_UI_MODES = ("html", "replay", "paper-sim", "serve", "studio")


def ui_command(
    ctx: typer.Context,
    mode: str = typer.Option(
        "html",
        "--mode",
        "-m",
        help="Visualization mode: 'html' (workspace report), 'replay' (storyline player), 'paper-sim' (US$10k sandbox), 'serve' (live read-only web server), or 'studio' (interactive local WebUI).",
    ),
    serve: bool = typer.Option(
        False,
        "--serve",
        "-s",
        help="Shortcut for '--mode serve': launch local read-only Web Dashboard server.",
    ),
    studio: bool = typer.Option(
        False,
        "--studio",
        help="Shortcut for '--mode studio': launch interactive local Studio WebUI server.",
    ),
    out: Path | None = typer.Option(
        None,
        "--out",
        "-o",
        help="Output HTML file path (for html, replay, or paper-sim modes).",
    ),
    host: str = typer.Option(
        "127.0.0.1",
        "--host",
        help="Loopback host for '--serve' or '--studio' mode.",
    ),
    port: int = typer.Option(
        8765,
        "--port",
        "-p",
        help="Port for '--serve' or '--studio' mode (0 picks an ephemeral free port).",
    ),
    max_requests: int | None = typer.Option(
        None,
        "--max-requests",
        hidden=True,
        help="Handle N HTTP requests then exit cleanly (for smoke tests).",
    ),
    open_browser: bool = typer.Option(
        False,
        "--open/--no-open",
        help="Automatically open the generated HTML or dashboard URL in the default browser.",
    ),
    as_json: bool = typer.Option(False, "--json", help="Output JSON format."),
) -> None:
    """Unified entrypoint to generate interactive HTML visualizers or launch local WebUI servers."""
    workspace_path: Path | None = ctx.obj.get("workspace")
    is_json = as_json or ctx.obj.get("json", False)

    if serve and studio:
        msg = "Options '--serve' and '--studio' are mutually exclusive."
        if is_json:
            sys.stdout.write(json.dumps({"status": "ERROR", "error": msg}) + "\n")
        else:
            err_console.print(f"[red]{msg}[/red]")
        raise typer.Exit(ExitCode.USAGE_ERROR)

    effective_mode = "studio" if studio else ("serve" if serve else mode.strip().lower())
    if effective_mode not in VALID_UI_MODES:
        msg = f"Invalid UI mode '{mode}'. Valid modes: {', '.join(VALID_UI_MODES)}"
        if is_json:
            sys.stdout.write(json.dumps({"status": "ERROR", "error": msg}) + "\n")
        else:
            err_console.print(f"[red]{msg}[/red]")
        raise typer.Exit(ExitCode.USAGE_ERROR)

    if effective_mode in ("html", "serve", "studio") and workspace_path is None:
        msg = (
            f"Mode '{effective_mode}' requires an active IRH workspace. Pass --workspace <path>, "
            "cd into a workspace, or set 'irh config set default_workspace <path>'."
        )
        if is_json:
            sys.stdout.write(json.dumps({"status": "NO_WORKSPACE", "error": msg}) + "\n")
        else:
            err_console.print(f"[red]Error: {msg}[/red]")
        raise typer.Exit(ExitCode.USAGE_ERROR)

    ws_dir = Path(workspace_path).resolve() if workspace_path else None

    if effective_mode == "studio":
        assert ws_dir is not None
        try:
            studio_server = create_studio_http_server(ws_dir, host=host, port=port)
        except Exception as exc:
            err_console.print(f"[red]Studio server failed: {exc}[/red]")
            raise typer.Exit(ExitCode.REJECTED) from exc
        raw_host, bound_port = studio_server.server_address[:2]
        bound_host = raw_host.decode("utf-8") if isinstance(raw_host, bytes) else str(raw_host)
        url = f"http://{bound_host}:{bound_port}/"
        if not is_json:
            console.print(
                f"[bold green]Starting IRH v{__version__} Interactive Studio WebUI[/bold green]\n"
                f"  • Workspace: [cyan]{ws_dir}[/cyan]\n"
                f"  • URL:       [bold underline]{url}[/bold underline]"
            )
        if open_browser:
            webbrowser.open(url)
        try:
            if max_requests is not None:
                for _ in range(max_requests):
                    studio_server.handle_request()
            else:
                studio_server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            studio_server.close_studio()
        raise typer.Exit(ExitCode.SUCCESS)

    if effective_mode == "serve":
        assert ws_dir is not None
        try:
            server = create_dashboard_http_server(ws_dir, host=host, port=port)
        except Exception as exc:
            err_console.print(f"[red]Dashboard server failed: {exc}[/red]")
            raise typer.Exit(ExitCode.REJECTED) from exc
        raw_host, bound_port = server.server_address[:2]
        bound_host = raw_host.decode("utf-8") if isinstance(raw_host, bytes) else str(raw_host)
        url = f"http://{bound_host}:{bound_port}/"
        if not is_json:
            console.print(
                f"[bold green]Starting IRH v{__version__} Read-Only Web Dashboard (?mode=ro)[/bold green]\n"
                f"  • Workspace: [cyan]{ws_dir}[/cyan]\n"
                f"  • URL:       [bold underline]{url}[/bold underline]"
            )
        if open_browser:
            webbrowser.open(url)
        try:
            if max_requests is not None:
                for _ in range(max_requests):
                    server.handle_request()
            else:
                server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
        raise typer.Exit(ExitCode.SUCCESS)

    # Static single-file HTML modes: html, replay, paper-sim
    default_filenames = {
        "html": "irh_workspace_report.html",
        "replay": "irh_storyline_replay.html",
        "paper-sim": "irh_paper_sim_report.html",
    }
    if out is not None:
        target_out = out.expanduser().resolve()
    elif ws_dir is not None:
        target_out = ws_dir.parent / default_filenames[effective_mode]
    else:
        target_out = Path.cwd().resolve() / default_filenames[effective_mode]

    try:
        if effective_mode == "html":
            assert ws_dir is not None
            summary = export_workspace_html_report(workspace=ws_dir, out_path=target_out)
        elif effective_mode == "replay":
            summary = export_storyline_replay_html(out_path=target_out, demo_workspace=ws_dir)
        else:  # paper-sim
            summary = run_epistemic_paper_simulation(workspace=ws_dir, out_path=target_out)
    except Exception as exc:
        if is_json:
            sys.stdout.write(json.dumps({"status": "ERROR", "error": str(exc)}) + "\n")
        else:
            err_console.print(f"[red]UI export failed: {exc}[/red]")
        raise typer.Exit(ExitCode.REJECTED) from exc

    file_uri = target_out.as_uri()
    if open_browser:
        webbrowser.open(file_uri)

    payload = {
        "status": "OK",
        "mode": effective_mode,
        "output_path": str(target_out),
        "file_uri": file_uri,
        "opened_browser": open_browser,
        "summary": summary,
    }
    if is_json:
        sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    else:
        console.print(
            f"[bold green]Generated IRH v{__version__} Interactive UI ({effective_mode})[/bold green]\n"
            f"  • Output File: [cyan]{target_out}[/cyan]\n"
            f"  • Browser URI: [underline]{file_uri}[/underline]"
        )
    raise typer.Exit(ExitCode.SUCCESS)
