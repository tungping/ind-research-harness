"""CLI command for running deterministic QA gates on a research run."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table
from sqlalchemy import select

from irh.application.qa import QAEngine, QAVerdict
from irh.contracts.research import ResearchContract
from irh.contracts.result import ResultPackage
from irh.domain.common import ExitCode
from irh.infrastructure.persistence.database import create_sqlite_engine, get_session_factory
from irh.infrastructure.persistence.models import ContractModel, RunRecordModel

console = Console(stderr=False)
err_console = Console(stderr=True)


def qa_run_command(
    ctx: typer.Context,
    run_id: str = typer.Argument(..., help="Run ID to execute QA checks on"),
    as_json: bool = typer.Option(False, "--json", help="Output JSON format"),
) -> None:
    """Run deterministic 5-stage QA engine on a run's contract and results."""
    workspace_path: Path = ctx.obj["workspace"]
    is_json = as_json or ctx.obj.get("json", False)

    engine = create_sqlite_engine(workspace_path / "state.sqlite3")
    session_factory = get_session_factory(engine)
    with session_factory() as session:
        # Load contract
        c_row = (
            session.execute(select(ContractModel).where(ContractModel.run_id == run_id))
            .scalars()
            .first()
        )
        if not c_row:
            err_console.print(f"[red]No contract found for run '{run_id}'.[/red]")
            engine.dispose()
            sys.exit(ExitCode.REJECTED)

        rec_c = (
            session.execute(
                select(RunRecordModel).where(
                    RunRecordModel.run_id == run_id,
                    RunRecordModel.record_kind == "research_contract",
                )
            )
            .scalars()
            .first()
        )
        if not rec_c:
            err_console.print(f"[red]Contract record missing for run '{run_id}'.[/red]")
            engine.dispose()
            sys.exit(ExitCode.REJECTED)
        contract = ResearchContract.model_validate_json(rec_c.payload_json)

        # Load result package
        rec_r = (
            session.execute(
                select(RunRecordModel).where(
                    RunRecordModel.run_id == run_id,
                    RunRecordModel.record_kind == "executor_result",
                )
            )
            .scalars()
            .first()
        )
        if not rec_r:
            err_console.print(f"[yellow]No executor result found yet for run '{run_id}'.[/yellow]")
            engine.dispose()
            sys.exit(ExitCode.REJECTED)
        result_pkg = ResultPackage.model_validate_json(rec_r.payload_json)

    engine.dispose()

    qa_engine = QAEngine(workspace_path)
    report = qa_engine.evaluate(contract, result_pkg)
    qa_engine.close()

    if is_json:
        sys.stdout.write(json.dumps(report.model_dump(), indent=2) + "\n")
    else:
        table = Table(title=f"QA Report for Run {run_id} (Verdict: {report.overall_verdict.value})")
        table.add_column("Rule ID", style="cyan")
        table.add_column("Stage", style="magenta")
        table.add_column("Target", style="blue")
        table.add_column("Verdict", style="bold")
        table.add_column("Reason")

        for c in report.checks:
            color = (
                "green"
                if c.verdict == QAVerdict.PASS
                else ("red" if c.verdict == QAVerdict.FAIL else "yellow")
            )
            table.add_row(
                c.rule_id,
                c.stage,
                c.target_id,
                f"[{color}]{c.verdict.value}[/{color}]",
                c.reason,
            )

        console.print(table)

    if report.overall_verdict == QAVerdict.PASS:
        sys.exit(ExitCode.SUCCESS)
    elif report.overall_verdict == QAVerdict.NEEDS_REVIEW:
        sys.exit(ExitCode.SUCCESS)
    else:
        sys.exit(ExitCode.REJECTED)
