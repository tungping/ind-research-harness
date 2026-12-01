"""CLI command for 'irh ask "<question>"' (v0.5 Porcelain End-to-End Research Pipeline)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from irh import __version__
from irh.application.ask_workflow import run_ask_workflow
from irh.application.scope_guard import ScopeViolationError
from irh.contracts.research import QuestionType, ResearchDepth
from irh.domain.common import ExitCode

console = Console(stderr=False)
err_console = Console(stderr=True)


def ask_command(
    ctx: typer.Context,
    question: str = typer.Argument(
        ..., help="Research question to investigate against permitted workspace sources."
    ),
    question_type: QuestionType = typer.Option(
        QuestionType.FACTUAL,
        "--type",
        "-t",
        help="Question type (FACTUAL, CAUSAL, FORECAST, FALSIFICATION, METRIC_CHECK).",
    ),
    depth: ResearchDepth = typer.Option(
        ResearchDepth.STANDARD,
        "--depth",
        "-d",
        help="Research depth (quick, standard, deep).",
    ),
    purpose: str = typer.Option(
        "Porcelain irh ask end-to-end research inquiry",
        "--purpose",
        help="Audit purpose recorded in the Research Contract.",
    ),
    fixture: Path | None = typer.Option(
        None,
        "--fixture",
        "-f",
        help="Optional pre-recorded ResultPackage fixture JSON/dir for offline deterministic execution.",
    ),
    review_fixture: Path | None = typer.Option(
        None,
        "--review-fixture",
        help="Optional pre-recorded ReviewResult JSON for deterministic 2-phase review testing.",
    ),
    executor_provider: str | None = typer.Option(
        None,
        "--provider",
        "--executor-provider",
        "-p",
        help="Override Executor CLI provider ('codex', 'opencode', or 'cline'); defaults to 'irh config'.",
    ),
    executor_model: str | None = typer.Option(
        None,
        "--model",
        "--executor-model",
        "-m",
        help="Override Executor model ID; defaults to 'irh config'.",
    ),
    executor_effort: str | None = typer.Option(
        None,
        "--executor-effort",
        help="Override Executor reasoning effort; defaults to 'irh config'.",
    ),
    reviewer_provider: str | None = typer.Option(
        None,
        "--reviewer-provider",
        help="Override Independent Reviewer CLI provider ('codex', 'opencode', or 'cline'); defaults to 'irh config'.",
    ),
    reviewer_model: str | None = typer.Option(
        None,
        "--reviewer-model",
        help="Override Independent Reviewer model ID; defaults to 'irh config'.",
    ),
    reviewer_effort: str | None = typer.Option(
        None,
        "--reviewer-effort",
        help="Override Independent Reviewer reasoning effort; defaults to 'irh config'.",
    ),
    timeout: int = typer.Option(
        180,
        "--timeout",
        help="Timeout in seconds per provider CLI invocation.",
    ),
    confirm: bool = typer.Option(
        False,
        "--confirm",
        "-c",
        help="Confirm before running the end-to-end research inquiry and committing to Canonical State.",
    ),
    search: bool = typer.Option(
        False,
        "--search",
        "-s",
        help="Automatically search live web news for the question and ingest snapshots before running research.",
    ),
    as_json: bool = typer.Option(False, "--json", help="Output JSON format."),
) -> None:
    workspace_path: Path | None = ctx.obj.get("workspace")
    is_json = as_json or ctx.obj.get("json", False)

    if workspace_path is None:
        msg = (
            "No active IRH workspace found. Pass --workspace <path>, cd into an initialized "
            "workspace directory, or set 'irh config set default_workspace <path>'."
        )
        if is_json:
            sys.stdout.write(json.dumps({"status": "NO_WORKSPACE", "error": msg}) + "\n")
        else:
            err_console.print(f"[red]Error: {msg}[/red]")
        raise typer.Exit(ExitCode.USAGE_ERROR)
    if confirm and not is_json and sys.stdin.isatty():
        if not typer.confirm(
            f"Proceed with 5-stage research inquiry & state commit for: {question!r}?", default=True
        ):
            console.print("[yellow]Aborted by user.[/yellow]")
            raise typer.Exit(ExitCode.SUCCESS)

    try:
        result = run_ask_workflow(
            workspace_path=Path(workspace_path),
            question=question,
            question_type=question_type,
            depth=depth,
            purpose=purpose,
            fixture=fixture,
            review_fixture=review_fixture,
            executor_provider=executor_provider,
            executor_model=executor_model,
            executor_reasoning_effort=executor_effort,
            reviewer_provider=reviewer_provider,
            reviewer_model=reviewer_model,
            reviewer_reasoning_effort=reviewer_effort,
            timeout_seconds=timeout,
            auto_search=True if search else None,
        )
    except ScopeViolationError as exc:
        if is_json:
            sys.stdout.write(
                json.dumps(
                    {
                        "status": exc.result.verdict.value,
                        "intent_category": exc.result.intent_category,
                        "matched_rules": list(exc.result.matched_rules),
                        "error": exc.result.reason,
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
        else:
            err_console.print(
                f"[red]Scope guard rejected request ({exc.result.verdict.value}): {exc.result.reason}[/red]"
            )
        raise typer.Exit(ExitCode.REJECTED) from exc
    except Exception as exc:
        if is_json:
            sys.stdout.write(
                json.dumps({"status": "REJECTED", "error": str(exc)}, ensure_ascii=False) + "\n"
            )
        else:
            err_console.print(f"[red]Ask pipeline failed: {exc}[/red]")
        raise typer.Exit(ExitCode.REJECTED) from exc

    if is_json:
        sys.stdout.write(
            json.dumps(result.model_dump(mode="json"), ensure_ascii=False, indent=2, sort_keys=True)
            + "\n"
        )
        if result.resolution == "REJECTED":
            raise typer.Exit(ExitCode.REJECTED)
        raise typer.Exit(ExitCode.SUCCESS)

    res_badge = (
        f"[bold green]{result.resolution}[/bold green]"
        if result.resolution == "COMMITTED"
        else f"[bold red]{result.resolution or result.lifecycle}[/bold red]"
    )
    console.print(
        Panel(
            f"[bold cyan]Question:[/bold cyan] {result.question}\n"
            f"[bold cyan]Run ID:[/bold cyan]   {result.run_id}  |  "
            f"[bold cyan]Contract:[/bold cyan] {result.contract_id}\n"
            f"[bold cyan]Outcome:[/bold cyan]  {res_badge}  |  "
            f"[bold cyan]State Version:[/bold cyan] v{result.base_state_version} -> [bold green]v{result.resulting_state_version}[/bold green]",
            title=f"IRH v{__version__} End-to-End Research Pipeline (irh ask)",
            border_style="green" if result.resolution == "COMMITTED" else "yellow",
        )
    )

    table = Table(show_header=True, header_style="bold")
    table.add_column("Pipeline Stage", style="cyan")
    table.add_column("Details", style="white")

    table.add_row(
        "1. Contract Planner",
        f"Permitted Snapshots: {result.permitted_snapshots_count} | Base State: v{result.base_state_version}",
    )
    table.add_row(
        "2. Research Executor",
        f"{result.executor_identity} ({result.executor_mode}) -> "
        f"{result.proposed_claims_count} Claim(s), {result.proposed_theses_count} Thesis/Theses",
    )
    table.add_row(
        "3. Independent Reviewer",
        f"{result.reviewer_identity or 'N/A (offline fixture)'} -> Verdict: {result.review_verdict or 'N/A'}",
    )
    table.add_row(
        "4 & 5. QA Gate & Commit",
        f"Disposition: {result.commit_disposition} | Resulting State: v{result.resulting_state_version}",
    )
    if result.second_hop_queries_used or any(
        s.startswith(("6_SECOND_HOP", "7_SECOND_HOP")) for s in result.steps_completed
    ):
        hop2_queries = ", ".join(result.second_hop_queries_used) or "N/A"
        if "7_SECOND_HOP_COMMITTED" in result.steps_completed:
            hop2_status = (
                f"Synthesized & COMMITTED (Run={result.second_hop_run_id}, "
                f"{result.second_hop_claims_count} Claim(s), {result.second_hop_theses_count} Thesis/Theses)"
            )
        elif "7_SECOND_HOP_DEFERRED" in result.steps_completed:
            hop2_status = f"Synthesized & DEFERRED (Run={result.second_hop_run_id})"
        elif "7_SECOND_HOP_REJECTED" in result.steps_completed:
            hop2_status = (
                f"Synthesized & REJECTED (Run={result.second_hop_run_id}; primary state preserved)"
            )
        elif "6_SECOND_HOP_SYNTHESIS_QUOTA_EXHAUSTED" in result.steps_completed:
            hop2_status = "Ingested, synthesis skipped (RealCallLedger quota exhausted)"
        elif "6_SECOND_HOP_QUOTA_EXHAUSTED" in result.steps_completed:
            hop2_status = "Skipped (RealCallLedger quota exhausted)"
        elif "6_SECOND_HOP_NO_NEW_SOURCES" in result.steps_completed:
            hop2_status = "No new sources ingested; skipped synthesis"
        elif "6_SECOND_HOP_SYNTHESIS_PENDING" in result.steps_completed:
            hop2_status = "Ingested; follow-up synthesis pending"
        else:
            hop2_status = ", ".join(
                s for s in result.steps_completed if s.startswith(("6_SECOND_HOP", "7_SECOND_HOP"))
            )
        table.add_row(
            "6 & 7. Second-Hop Deep Loop",
            f"Queries: {hop2_queries} | Ingested: {result.second_hop_ingested_sources} | {hop2_status}",
        )
    console.print(table)

    if result.resolution == "REJECTED":
        raise typer.Exit(ExitCode.REJECTED)
    raise typer.Exit(ExitCode.SUCCESS)
