"""CLI command for running acceptance evaluation suites."""

from __future__ import annotations

import sys
from pathlib import Path

import typer
from rich.console import Console

from irh.application.automation_evaluator import AutomationAcceptanceEvaluator
from irh.application.evaluator import REPO_ROOT, AcceptanceEvaluator
from irh.domain.common import ExitCode

console = Console(stderr=False)
err_console = Console(stderr=True)


def eval_run_command(
    ctx: typer.Context,
    suite: Path = typer.Option(..., "--suite", help="Suite directory containing acceptance cases"),
    out: Path = typer.Option(..., "--out", help="Output directory for evaluation artifacts"),
    as_json: bool = typer.Option(False, "--json", help="Output JSON format"),
) -> None:
    """Run offline evaluation suite against independent declarative assertions."""
    is_json = as_json or ctx.obj.get("json", False)

    if not suite.is_dir():
        err_console.print(f"[red]Suite directory '{suite}' does not exist.[/red]")
        sys.exit(ExitCode.USAGE_ERROR)

    if (suite / "automation-matrix.json").is_file():
        evaluator: AutomationAcceptanceEvaluator | AcceptanceEvaluator = (
            AutomationAcceptanceEvaluator(suite_dir=suite, output_dir=out, repo_root=REPO_ROOT)
        )
    else:
        evaluator = AcceptanceEvaluator(suite_dir=suite, output_dir=out)
    try:
        report = evaluator.run_suite()
    except Exception as exc:
        err_console.print(f"[red]Evaluation failed unexpectedly: {exc}[/red]")
        sys.exit(ExitCode.UNEXPECTED_ERROR)

    if is_json:
        sys.stdout.write(report.canonical_json() + "\n")
    else:
        console.print(f"[bold]Acceptance Evaluation Suite: {report.suite_name}[/bold]")
        console.print(f"  • Total Cases: {report.total_cases}")
        console.print(f"  • Passed: [green]{report.passed_cases}[/green]")
        console.print(f"  • Failed: [red]{report.failed_cases}[/red]")
        pass_pct = (report.passed_cases / report.total_cases * 100) if report.total_cases else 0
        console.print(f"  • Pass Rate: {pass_pct:.1f}%")
        console.print(f"  • Report Written: {out / 'evaluation-report.md'}")

        if report.unrun_external_gates:
            console.print("\n[yellow]Retained External Gates (NOT_RUN):[/yellow]")
            for g in report.unrun_external_gates:
                console.print(f"  - {g}")

        if report.failed_cases > 0:
            console.print("\n[bold red]Failed Cases:[/bold red]")
            for r in report.results:
                if r.status == "FAIL":
                    console.print(f"  • [red]{r.case_id}[/red]: {r.title}")
                    for reason in r.failure_reasons:
                        console.print(f"    - {reason}")

    if report.failed_cases > 0:
        sys.exit(ExitCode.REJECTED)
    else:
        sys.exit(ExitCode.SUCCESS)


def eval_quality_command(
    ctx: typer.Context,
    benchmark_dir: Path = typer.Option(
        ..., "--benchmark-dir", help="Directory containing frozen benchmark files"
    ),
    out: Path = typer.Option(..., "--out", help="Output directory for quality report artifacts"),
    executor_provider: str = typer.Option(
        "codex",
        "--executor-provider",
        help="Research executor provider (codex, opencode, or cline)",
    ),
    executor_model: str | None = typer.Option(
        None, "--executor-model", help="Research executor model"
    ),
    executor_reasoning_effort: str | None = typer.Option(
        None, "--executor-reasoning-effort", help="Research executor reasoning effort"
    ),
    reviewer_provider: str = typer.Option(
        "opencode",
        "--reviewer-provider",
        help="Semantic reviewer provider (codex, opencode, or cline)",
    ),
    reviewer_model: str | None = typer.Option(
        None, "--reviewer-model", help="Semantic reviewer model"
    ),
    reviewer_reasoning_effort: str | None = typer.Option(
        None, "--reviewer-reasoning-effort", help="Semantic reviewer reasoning effort"
    ),
    research_timeout_seconds: int = typer.Option(
        300, "--research-timeout-seconds", help="Outer timeout for each research CLI attempt"
    ),
    review_timeout_seconds: int = typer.Option(
        240, "--review-timeout-seconds", help="Outer timeout for each review CLI attempt"
    ),
    call_budget: int | None = typer.Option(
        None, "--call-budget", help="Maximum shared provider attempts for this evaluation"
    ),
    resume: bool = typer.Option(
        False, "--resume", help="Resume from a matching durable quality checkpoint"
    ),
    as_json: bool = typer.Option(False, "--json", help="Output JSON format"),
) -> None:
    """Run frozen semantic quality benchmark against G-REAL-03 requirements."""
    import json

    from irh.application.quality_evaluator import SemanticQualityEvaluator

    is_json = as_json or ctx.obj.get("json", False)

    if not benchmark_dir.is_dir():
        err_console.print(f"[red]Benchmark directory '{benchmark_dir}' does not exist.[/red]")
        sys.exit(ExitCode.USAGE_ERROR)

    try:
        evaluator = SemanticQualityEvaluator(
            benchmark_dir=benchmark_dir,
            executor_provider=executor_provider,
            executor_model=executor_model,
            executor_reasoning_effort=executor_reasoning_effort,
            reviewer_provider=reviewer_provider,
            reviewer_model=reviewer_model,
            reviewer_reasoning_effort=reviewer_reasoning_effort,
            research_timeout_seconds=research_timeout_seconds,
            review_timeout_seconds=review_timeout_seconds,
            call_budget=call_budget,
        )
        report = evaluator.evaluate(work_dir=out / "run_workspace", resume=resume)
    except Exception as exc:
        err_console.print(f"[red]Quality benchmark failed unexpectedly: {exc}[/red]")
        sys.exit(ExitCode.UNEXPECTED_ERROR)

    out.mkdir(parents=True, exist_ok=True)
    json_path = out / "semantic-quality-report.json"
    md_path = out / "semantic-quality-report.md"

    json_str = json.dumps(report.to_dict(), indent=2, ensure_ascii=False)
    json_path.write_text(json_str, encoding="utf-8")
    md_path.write_text(report.to_markdown(), encoding="utf-8")

    if is_json:
        sys.stdout.write(json_str + "\n")
    else:
        console.print(f"[bold]Semantic Quality Benchmark: {report.benchmark_id}[/bold]")
        status_color = "green" if report.overall_verdict == "PASS" else "red"
        console.print(
            f"  • Overall Verdict: [{status_color}]{report.overall_verdict}[/{status_color}]"
        )
        console.print(
            f"  • Traceability Rate: {report.traceability_rate * 100:.1f}% ({report.traceability_numerator}/{report.traceability_denominator})"
        )
        console.print(f"  • Major Error Acceptance: {report.false_accepted}/{report.false_total}")
        console.print(
            f"  • Correct Sample Acceptance: {report.correct_accepted}/{report.correct_total}"
        )
        console.print(
            f"  • Citation Accuracy: {report.citation_accuracy * 100:.1f}% ({report.citation_numerator}/{report.citation_denominator})"
        )
        console.print(
            f"  • Continuity Questions Verified: {report.continuity_verified_count}/{report.continuity_total}"
        )
        console.print(f"  • Reports Saved: {md_path}")

    if report.overall_verdict != "PASS":
        sys.exit(ExitCode.REJECTED)
    else:
        sys.exit(ExitCode.SUCCESS)


def eval_baseline_command(
    ctx: typer.Context,
    benchmark_dir: Path = typer.Option(
        ..., "--benchmark-dir", help="Directory containing frozen benchmark files"
    ),
    out: Path = typer.Option(
        ..., "--out", help="Output directory for baseline comparison artifacts"
    ),
    as_json: bool = typer.Option(False, "--json", help="Output JSON format"),
    mode: str = typer.Option(
        "offline_deterministic",
        "--mode",
        help="Evaluation mode (offline_deterministic or subscribed)",
    ),
    executor_provider: str = typer.Option(
        "codex",
        "--executor-provider",
        help="Harness research executor provider (codex, opencode, or cline)",
    ),
    executor_model: str | None = typer.Option(
        None, "--executor-model", help="Harness research executor model"
    ),
    executor_reasoning_effort: str | None = typer.Option(
        None, "--executor-reasoning-effort", help="Harness research executor reasoning effort"
    ),
    reviewer_provider: str = typer.Option(
        "opencode",
        "--reviewer-provider",
        help="Review and grading provider (codex, opencode, or cline)",
    ),
    reviewer_model: str | None = typer.Option(
        None, "--reviewer-model", help="Review and grading model"
    ),
    reviewer_reasoning_effort: str | None = typer.Option(
        None, "--reviewer-reasoning-effort", help="Review and grading reasoning effort"
    ),
    baseline_provider: str = typer.Option(
        "codex",
        "--baseline-provider",
        help="Vanilla baseline provider (codex, opencode, or cline)",
    ),
    baseline_model: str | None = typer.Option(
        None, "--baseline-model", help="Vanilla baseline model"
    ),
    baseline_reasoning_effort: str | None = typer.Option(
        None, "--baseline-reasoning-effort", help="Vanilla baseline reasoning effort"
    ),
    call_budget: int | None = typer.Option(
        None,
        "--call-budget",
        help="Shared provider-attempt budget; defaults to the full I08 retry-safe bound",
    ),
    resume: bool = typer.Option(
        False, "--resume", help="Resume from the durable I08 checkpoint and cached answers"
    ),
    allow_implementation_migration: bool = typer.Option(
        False,
        "--allow-resume-implementation-migration",
        help="Explicitly authorize a resume-only implementation migration for an old checkpoint",
    ),
    retry_failed_cases: bool = typer.Option(
        False,
        "--retry-failed-cases",
        help="On resume, retry prior protocol/transport/semantic-unverified case failures",
    ),
) -> None:
    """Run baseline comparative evaluation (Harness vs Vanilla LLM Baseline) for Gate G-REAL-05."""
    from irh.application.baseline_comparator import (
        BaselineComparator,
        archive_resume_root_artifacts,
    )

    is_json = as_json or ctx.obj.get("json", False)

    if not benchmark_dir.is_dir():
        err_console.print(f"[red]Benchmark directory '{benchmark_dir}' does not exist.[/red]")
        sys.exit(ExitCode.USAGE_ERROR)

    out.mkdir(parents=True, exist_ok=True)
    if resume:
        archive_resume_root_artifacts(out)

    try:
        comparator = BaselineComparator(
            benchmark_dir=benchmark_dir,
            mode=mode,
            executor_provider=executor_provider,
            executor_model=executor_model,
            executor_reasoning_effort=executor_reasoning_effort,
            reviewer_provider=reviewer_provider,
            reviewer_model=reviewer_model,
            reviewer_reasoning_effort=reviewer_reasoning_effort,
            baseline_provider=baseline_provider,
            baseline_model=baseline_model,
            baseline_reasoning_effort=baseline_reasoning_effort,
            call_budget=call_budget,
        )
        report = comparator.run_comparison(
            work_dir=out / "work",
            resume=resume,
            allow_implementation_migration=allow_implementation_migration,
            retry_failed_cases=retry_failed_cases,
        )
    except Exception as exc:
        err_console.print(f"[red]Baseline comparison failed unexpectedly: {exc}[/red]")
        sys.exit(ExitCode.UNEXPECTED_ERROR)

    json_path = out / "baseline-comparison.json"
    md_path = out / "baseline-comparison.md"
    deck_path = out / "blind-evaluation-deck.md"
    key_path = out / "blind-evaluation-key.md"

    json_path.write_text(report.canonical_json(), encoding="utf-8")
    md_path.write_text(report.render_markdown(), encoding="utf-8")
    deck_path.write_text(report.render_blind_deck(), encoding="utf-8")
    key_path.write_text(report.render_decryption_key(), encoding="utf-8")

    if is_json:
        sys.stdout.write(report.canonical_json() + "\n")
    else:
        console.print(f"[bold]P5 Baseline Comparison: {report.benchmark_id}[/bold]")
        status_color = "green" if report.gate_status == "PASS" else "red"
        console.print(f"  • Gate G-REAL-05: [{status_color}]{report.gate_status}[/{status_color}]")
        for _dim_key, m in report.metrics.items():
            check_mark = "[green]PASS[/green]" if m.harness_better_or_equal else "[red]FAIL[/red]"
            console.print(
                f"  • {m.dimension}: Harness `{m.harness_value}` vs Baseline `{m.baseline_value}` -> {check_mark}"
            )
        console.print(f"  • Comparison Report: {md_path}")
        console.print(f"  • Double-Blind Deck: {deck_path}")
        console.print(f"  • Decryption Key: {key_path}")

    if report.gate_status != "PASS":
        sys.exit(ExitCode.REJECTED)
    else:
        sys.exit(ExitCode.SUCCESS)


def eval_calibration_command(
    ctx: typer.Context,
    input_bundle: Path = typer.Option(..., "--input", help="Frozen WP4 JSON input bundle"),
    out: Path = typer.Option(
        ..., "--out", help="Output directory for calibration report artifacts"
    ),
    as_json: bool = typer.Option(False, "--json", help="Write the report JSON to stdout"),
) -> None:
    """Verify frozen WP4 inputs and report offline/sample readiness without provider calls."""
    import json

    from irh.application.v04_calibration import (
        V04CalibrationError,
        build_v04_calibration_report,
    )

    is_json = as_json or ctx.obj.get("json", False)
    try:
        report = build_v04_calibration_report(
            input_bundle,
            REPO_ROOT,
            workspace_path=ctx.obj.get("workspace"),
        )
        report_json = (
            json.dumps(report.model_dump(mode="json"), ensure_ascii=False, indent=2, sort_keys=True)
            + "\n"
        )
        report_markdown = report.to_markdown()
        out.mkdir(parents=True, exist_ok=True)
        (out / "calibration-report.json").write_text(report_json, encoding="utf-8")
        (out / "calibration-report.md").write_text(report_markdown, encoding="utf-8")
    except (OSError, V04CalibrationError) as exc:
        err_console.print(f"[red]Calibration input rejected: {exc}[/red]")
        sys.exit(ExitCode.REJECTED)

    if is_json:
        sys.stdout.write(report_json)
    else:
        console.print("[bold]MVP v0.4 WP4 Calibration Report (offline flow)[/bold]")
        console.print(f"  • Flow wiring: {report.flow_verdict}")
        console.print(f"  • Calibration: {report.calibration_verdict}")
        console.print(f"  • Sample readiness: {report.sample_readiness['sample_status']}")
        console.print(f"  • Report: {out / 'calibration-report.md'}")

    if report.flow_verdict != "PASS_OFFLINE":
        sys.exit(ExitCode.REJECTED)
    sys.exit(ExitCode.SUCCESS)
