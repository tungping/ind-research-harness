"""CLI command for single-command offline acceptance verification (P1)."""

from __future__ import annotations

import sys
from pathlib import Path

import typer
from rich.console import Console

from irh.application.verifier import OfflineVerificationRunner
from irh.domain.common import ExitCode

console = Console(stderr=False)
err_console = Console(stderr=True)


def verify_command(
    ctx: typer.Context,
    out: Path | None = typer.Option(
        None, "--out", help="Output directory for verification artifacts and summaries"
    ),
    as_json: bool = typer.Option(False, "--json", help="Output JSON format summary"),
) -> None:
    """Run full offline acceptance verification pipeline (13 steps, isolated)."""
    is_json = as_json or ctx.obj.get("json", False)

    runner = OfflineVerificationRunner(output_dir=out)
    try:
        summary = runner.run()
    except Exception as exc:
        err_console.print(
            f"[red]Offline verification orchestrator failed unexpectedly: {exc}[/red]"
        )
        sys.exit(ExitCode.UNEXPECTED_ERROR)

    if is_json:
        sys.stdout.write(summary.canonical_json() + "\n")
    else:
        console.print("[bold]IRH Offline Acceptance Verification Pipeline[/bold]")
        status_badge = (
            "[bold green]PASS[/bold green]"
            if summary.overall_status == "PASS"
            else "[bold red]FAIL[/bold red]"
        )
        console.print(f"  * Overall Status: {status_badge}")
        console.print(f"  * Duration: {summary.duration_seconds:.2f}s")
        console.print(f"  * Git Commit: {summary.git_commit} (Dirty: {summary.git_dirty})")
        console.print(f"  * Lockfile SHA: {summary.uv_lock_sha256}")
        console.print(f"  * Evidence Directory: {summary.evidence_directory}\n")

        console.print("[bold]Steps Executed:[/bold]")
        for s in summary.steps:
            status_str = (
                "[green]PASS[/green]"
                if s.status == "PASS"
                else ("[red]FAIL[/red]" if s.status == "FAIL" else "[yellow]SKIPPED[/yellow]")
            )
            console.print(
                f"  [{status_str}] {s.name:<26} (exit={s.exit_code:>2}, {s.duration_seconds:>5.2f}s)"
            )

        if summary.metrics:
            console.print("\n[bold]Metrics:[/bold]")
            for k, v in summary.metrics.items():
                console.print(f"  * {k}: {v}")

        summary_md_path = Path(summary.evidence_directory) / "verification-summary.md"
        summary_json_path = Path(summary.evidence_directory) / "verification-summary.json"
        console.print(
            f"\n[bold]Summary Artifacts Written:[/bold]\n  - {summary_json_path}\n  - {summary_md_path}"
        )

        if summary.overall_status != "PASS":
            console.print(
                "\n[bold red]Verification Rejected: One or more required checks failed or were skipped.[/bold red]"
            )
            for s in summary.steps:
                if s.status in ("FAIL", "SKIPPED"):
                    console.print(f"\n[red]Step Failed: {s.name}[/red]")
                    if s.stderr_snippet:
                        console.print(f"  Error snippet: {s.stderr_snippet.strip()}")

    if summary.overall_status == "PASS":
        sys.exit(ExitCode.SUCCESS)
    else:
        sys.exit(ExitCode.REJECTED)
