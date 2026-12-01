"""CLI commands for managing and executing research runs."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import typer
from rich.console import Console

from irh.application.runner import ControlledRunner
from irh.application.scope_guard import ScopeViolationError
from irh.application.workspace import load_workspace_config
from irh.contracts.research import QuestionType, ResearchDepth
from irh.domain.common import ExitCode
from irh.infrastructure.executors.fixture import FixtureExecutor
from irh.infrastructure.persistence.database import create_sqlite_engine, get_session_factory
from irh.infrastructure.persistence.lock import WorkspaceBusyError
from irh.infrastructure.persistence.models import RunModel, RunRecordModel

console = Console(stderr=False)
err_console = Console(stderr=True)


def _exit_scope_violation(exc: ScopeViolationError, *, is_json: bool, context_label: str) -> None:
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
            f"[red]Scope guard rejected {context_label} ({exc.result.verdict.value}): "
            f"{exc.result.reason}[/red]"
        )
    sys.exit(ExitCode.REJECTED)


def run_create_command(
    ctx: typer.Context,
    question: str = typer.Option(..., "--question", "-q", help="Research question to investigate"),
    purpose: str = typer.Option(
        "Evaluate claim against verified state", "--purpose", help="Purpose description"
    ),
    question_type: QuestionType = typer.Option(
        QuestionType.FACTUAL, "--type", "-t", help="Question type classification"
    ),
    depth: ResearchDepth = typer.Option(
        ResearchDepth.STANDARD, "--depth", "-d", help="Research depth"
    ),
    snapshot_id: str | None = typer.Option(
        None, "--snapshot-id", help="Optional verified saved snapshot ID to stage offline proposal"
    ),
    claim_id: str | None = typer.Option(
        None, "--claim-id", help="Proposed Claim ID when --snapshot-id is used"
    ),
    claim_title: str | None = typer.Option(
        None, "--claim-title", help="Proposed Claim title when --snapshot-id is used"
    ),
    quote: str | None = typer.Option(
        None, "--quote", help="Exact literal quote from saved snapshot body"
    ),
    statement: str | None = typer.Option(
        None, "--statement", help="Claim statement (defaults to the literal quote)"
    ),
    claim_type: str = typer.Option(
        "source_statement", "--claim-type", help="Claim type (e.g. source_statement or fact)"
    ),
    confidence: str = typer.Option("medium", "--confidence", help="Claim confidence level"),
    evidence_id: str | None = typer.Option(
        None, "--evidence-id", help="Proposed Evidence ID (defaults to evi-<claim-id>)"
    ),
    locator: str = typer.Option("saved-content/body", "--locator", help="Citation locator"),
    thesis_id: str | None = typer.Option(None, "--thesis-id", help="Optional proposed Thesis ID"),
    thesis_title: str | None = typer.Option(
        None, "--thesis-title", help="Optional proposed Thesis title"
    ),
    thesis_statement: str | None = typer.Option(
        None, "--thesis-statement", help="Optional proposed Thesis statement"
    ),
    falsifier: list[str] | None = typer.Option(
        None, "--falsifier", help="Falsifier condition for optional Thesis (repeatable)"
    ),
    run_id_opt: str | None = typer.Option(None, "--run-id", help="Optional explicit Run ID"),
    as_json: bool = typer.Option(False, "--json", help="Output JSON format"),
) -> None:
    """Create a new research run and plan its contract (or stage from a saved snapshot)."""
    if snapshot_id is not None:
        if not claim_id or not claim_title or not quote:
            err_console.print(
                "[red]Error: --claim-id, --claim-title, and --quote are required with --snapshot-id.[/red]"
            )
            sys.exit(ExitCode.REJECTED)
        run_stage_saved_command(
            ctx=ctx,
            snapshot_id=snapshot_id,
            question=question,
            claim_id=claim_id,
            claim_title=claim_title,
            quote=quote,
            statement=statement,
            claim_type=claim_type,
            confidence=confidence,
            evidence_id=evidence_id,
            locator=locator,
            thesis_id=thesis_id,
            thesis_title=thesis_title,
            thesis_statement=thesis_statement,
            falsifier=falsifier,
            run_id=run_id_opt,
            as_json=as_json,
        )
        return

    workspace_path: Path = ctx.obj["workspace"]
    is_json = as_json or ctx.obj.get("json", False)
    try:
        runner = ControlledRunner(workspace_path)
        run_id, contract = runner.create_run(
            question=question,
            question_type=question_type,
            purpose=purpose,
            depth=depth,
        )
        runner.close()
    except ScopeViolationError as exc:
        _exit_scope_violation(exc, is_json=is_json, context_label="run")
    except WorkspaceBusyError as exc:
        err_console.print(f"[red]Workspace busy: {exc}[/red]")
        sys.exit(ExitCode.WORKSPACE_BUSY)
    except Exception as exc:
        if is_json:
            sys.stdout.write(
                json.dumps({"status": "REJECTED", "error": str(exc)}, ensure_ascii=False) + "\n"
            )
        else:
            err_console.print(f"[red]Run creation failed: {exc}[/red]")
        sys.exit(ExitCode.REJECTED)

    if is_json:
        sys.stdout.write(
            json.dumps(
                {
                    "status": "ok",
                    "run_id": run_id,
                    "contract_id": contract.contract_id,
                    "base_state_version": contract.base_state_version,
                    "question": contract.question,
                },
                indent=2,
            )
            + "\n"
        )
    else:
        console.print(f"[green]Research run created successfully:[/green] {run_id}")
        console.print(f"  • Contract ID: {contract.contract_id}")
        console.print(f"  • Question: {contract.question}")
        console.print(f"  • Base State Version: {contract.base_state_version}")

    sys.exit(ExitCode.SUCCESS)


def run_execute_command(
    ctx: typer.Context,
    run_id: str = typer.Argument(..., help="Run ID to execute"),
    fixture: Path | None = typer.Option(
        None, "--fixture", "-f", help="Path to pre-recorded fixture result JSON or directory"
    ),
    provider: str | None = typer.Option(
        None,
        "--provider",
        "-p",
        help="Real subscription provider to execute run with ('codex', 'opencode', or 'cline')",
    ),
    model: str | None = typer.Option(
        None, "--model", "-m", help="Model to use with the live provider"
    ),
    reasoning_effort: str | None = typer.Option(
        None,
        "--reasoning-effort",
        help="Provider reasoning effort override (for example: medium or xhigh)",
    ),
    timeout: int = typer.Option(180, "--timeout", help="Timeout in seconds for provider execution"),
    use_config: bool = typer.Option(
        False,
        "--use-config",
        help="Use the configured executor provider/model profile from 'irh config'",
    ),
    as_json: bool = typer.Option(False, "--json", help="Output JSON format"),
) -> None:
    """Execute a research run using an executor (fixture or live subscription CLI)."""
    workspace_path: Path = ctx.obj["workspace"]
    is_json = as_json or ctx.obj.get("json", False)

    if use_config and provider is None and fixture is None:
        from irh.application.cli_config import load_effective_cli_config

        eff_cfg = load_effective_cli_config(workspace_path=workspace_path)
        provider = eff_cfg.executor.provider
        model = model or eff_cfg.executor.model
        reasoning_effort = reasoning_effort or eff_cfg.executor.reasoning_effort
    elif provider is not None and model is None:
        from irh.application.cli_config import load_effective_cli_config

        eff_cfg = load_effective_cli_config(workspace_path=workspace_path)
        if eff_cfg.executor.provider == provider.lower():
            model = eff_cfg.executor.model
            reasoning_effort = reasoning_effort or eff_cfg.executor.reasoning_effort
    if provider is not None and load_workspace_config(workspace_path).policy_name == (
        "mvp-0.4-wp0-nonproduction-eval"
    ):
        message = "WP0 provider execution is restricted to 'forecast wp0-fomc-once'."
        if is_json:
            sys.stdout.write(json.dumps({"status": "rejected", "message": message}) + "\n")
        else:
            err_console.print(f"[red]{message}[/red]")
        raise typer.Exit(code=ExitCode.REJECTED)

    from typing import Any

    executor: Any = None
    if fixture is not None:
        executor = FixtureExecutor(fixture_path=fixture)
    elif provider is not None:
        from irh.infrastructure.executors.call_ledger import (
            get_real_call_ledger,
            is_real_execution_opted_in,
        )
        from irh.infrastructure.executors.capabilities import probe_provider_capability
        from irh.infrastructure.executors.subscribed import SubscribedAgentExecutor

        if not is_real_execution_opted_in():
            err_console.print(
                "[red]Real provider execution is disabled by default. Set IRH_REAL_EXECUTION=1 to opt in.[/red]"
            )
            sys.exit(ExitCode.REJECTED)

        # Dynamic capability preflight check
        probe = probe_provider_capability(provider, check_auth=True)
        if not probe.installed:
            err_console.print(
                f"[red]Provider '{provider}' CLI not installed: {probe.error_message}[/red]"
            )
            sys.exit(ExitCode.REJECTED)
        if probe.auth_status != "CONFIGURED":
            err_console.print(
                f"[red]Provider '{provider}' auth check failed ({probe.auth_status}).[/red]"
            )
            sys.exit(ExitCode.REJECTED)

        # Budget preflight check
        ledger = get_real_call_ledger(workspace_path=workspace_path)
        if ledger.remaining_calls <= 0:
            err_console.print(
                f"[red]Call budget exhausted ({ledger.calls_count}/{ledger.max_calls}).[/red]"
            )
            sys.exit(ExitCode.REJECTED)

        isolated_scratch = workspace_path / "scratch" / f"exec_{run_id}"
        executor = SubscribedAgentExecutor(
            provider=provider,
            model=model or probe.default_model,
            reasoning_effort=reasoning_effort,
            timeout_seconds=timeout,
            isolated_dir=isolated_scratch,
            workspace_path=workspace_path,
        )

    runner = ControlledRunner(workspace_path)
    try:
        run = runner.execute_run(
            run_id=run_id,
            executor=executor,
            stop_at_review=(provider is not None),
        )
    except WorkspaceBusyError as exc:
        err_console.print(f"[red]Workspace busy: {exc}[/red]")
        sys.exit(ExitCode.WORKSPACE_BUSY)
    except Exception as exc:
        err_console.print(f"[red]Execution error: {exc}[/red]")
        sys.exit(ExitCode.REJECTED)
    finally:
        runner.close()

    if is_json:
        sys.stdout.write(
            json.dumps(
                {
                    "run_id": run.run_id,
                    "lifecycle": run.lifecycle,
                    "stage": run.stage,
                    "wait_reason": run.wait_reason,
                    "resolution": run.resolution,
                    "commit_disposition": run.commit_disposition,
                    "checkpoint_version": run.checkpoint_version,
                },
                indent=2,
            )
            + "\n"
        )
    else:
        console.print(f"[bold]Run {run.run_id} execution state:[/bold]")
        console.print(f"  • Lifecycle: [cyan]{run.lifecycle}[/cyan]")
        console.print(f"  • Stage: [cyan]{run.stage}[/cyan]")
        if run.wait_reason:
            console.print(f"  • Wait Reason: [yellow]{run.wait_reason}[/yellow]")
        if run.resolution:
            console.print(f"  • Resolution: [green]{run.resolution}[/green]")
        if run.commit_disposition:
            console.print(f"  • Commit Disposition: [magenta]{run.commit_disposition}[/magenta]")
        console.print(f"  • Checkpoint Version: {run.checkpoint_version}")

    if run.lifecycle == "FINISHED" and run.resolution == "COMMITTED":
        sys.exit(ExitCode.SUCCESS)
    elif run.lifecycle == "WAITING":
        sys.exit(ExitCode.SUCCESS)
    elif run.resolution == "REJECTED":
        sys.exit(ExitCode.REJECTED)
    else:
        sys.exit(ExitCode.SUCCESS)


def run_status_command(
    ctx: typer.Context,
    run_id: str = typer.Argument(..., help="Run ID to inspect"),
    as_json: bool = typer.Option(False, "--json", help="Output JSON format"),
) -> None:
    """Show detailed lifecycle status and audit records for a run."""
    workspace_path: Path = ctx.obj["workspace"]
    is_json = as_json or ctx.obj.get("json", False)

    engine = create_sqlite_engine(workspace_path / "state.sqlite3")
    session_factory = get_session_factory(engine)
    with session_factory() as session:
        run = session.get(RunModel, run_id)
        if not run:
            err_console.print(f"[red]Run '{run_id}' not found.[/red]")
            engine.dispose()
            sys.exit(ExitCode.REJECTED)

        from sqlalchemy import select

        records = (
            session.execute(
                select(RunRecordModel)
                .where(RunRecordModel.run_id == run_id)
                .order_by(RunRecordModel.created_at)
            )
            .scalars()
            .all()
        )

        res_dict = {
            "run_id": run.run_id,
            "kind": run.kind,
            "lifecycle": run.lifecycle,
            "stage": run.stage,
            "wait_reason": run.wait_reason,
            "resolution": run.resolution,
            "commit_disposition": run.commit_disposition,
            "checkpoint_version": run.checkpoint_version,
            "records": [
                {
                    "record_id": r.record_id,
                    "record_kind": r.record_kind,
                    "stage": r.stage,
                    "input_digest": r.input_digest,
                    "created_at": r.created_at,
                }
                for r in records
            ],
        }

    engine.dispose()

    if is_json:
        sys.stdout.write(json.dumps(res_dict, indent=2) + "\n")
    else:
        console.print(f"[bold]Run {run.run_id}[/bold] ({run.kind}):")
        console.print(f"  • Lifecycle: {run.lifecycle}")
        console.print(f"  • Stage: {run.stage}")
        console.print(f"  • Resolution: {run.resolution}")
        console.print(f"  • Records count: {len(records)}")

    sys.exit(ExitCode.SUCCESS)


def run_resume_command(
    ctx: typer.Context,
    run_id: str = typer.Argument(..., help="Run ID to resume"),
    case_id: str | None = typer.Option(
        None, "--case-id", help="Acceptance fixture case ID to source result from"
    ),
    as_json: bool = typer.Option(False, "--json", help="Output JSON format"),
) -> None:
    """Resume a waiting research run, checking expiry, relay imports, and advancing."""
    workspace_path: Path = ctx.obj["workspace"]
    is_json = as_json or ctx.obj.get("json", False)

    runner = ControlledRunner(workspace_path)
    try:
        run = runner.resume_run(run_id=run_id, case_id=case_id)
    except Exception as exc:
        err_console.print(f"[red]Resume error: {exc}[/red]")
        sys.exit(ExitCode.REJECTED)
    finally:
        runner.close()

    if is_json:
        sys.stdout.write(
            json.dumps(
                {
                    "run_id": run.run_id,
                    "lifecycle": run.lifecycle,
                    "stage": run.stage,
                    "wait_reason": run.wait_reason,
                    "resolution": run.resolution,
                    "commit_disposition": run.commit_disposition,
                    "checkpoint_version": run.checkpoint_version,
                },
                indent=2,
            )
            + "\n"
        )
    else:
        console.print(f"[bold]Run {run.run_id} resumed state:[/bold]")
        console.print(f"  • Lifecycle: [cyan]{run.lifecycle}[/cyan]")
        console.print(f"  • Stage: [cyan]{run.stage}[/cyan]")
        if run.wait_reason:
            console.print(f"  • Wait Reason: [yellow]{run.wait_reason}[/yellow]")
        if run.resolution:
            console.print(f"  • Resolution: [green]{run.resolution}[/green]")
        if run.commit_disposition:
            console.print(f"  • Commit Disposition: [magenta]{run.commit_disposition}[/magenta]")

    if run.lifecycle == "WAITING":
        sys.exit(ExitCode.WAITING)
    elif run.resolution == "REJECTED":
        sys.exit(ExitCode.REJECTED)
    else:
        sys.exit(ExitCode.SUCCESS)


def run_cancel_command(
    ctx: typer.Context,
    run_id: str = typer.Argument(..., help="Run ID to cancel"),
    reason: str = typer.Option(
        "Cancelled by user", "--reason", "-r", help="Reason for cancellation"
    ),
    as_json: bool = typer.Option(False, "--json", help="Output JSON format"),
) -> None:
    """Cancel an in-flight or waiting research run and release reservations."""
    workspace_path: Path = ctx.obj["workspace"]
    is_json = as_json or ctx.obj.get("json", False)

    runner = ControlledRunner(workspace_path)
    try:
        run = runner.cancel_run(run_id=run_id, reason=reason)
    except Exception as exc:
        err_console.print(f"[red]Cancellation error: {exc}[/red]")
        sys.exit(ExitCode.REJECTED)
    finally:
        runner.close()

    if is_json:
        sys.stdout.write(
            json.dumps(
                {
                    "run_id": run.run_id,
                    "lifecycle": run.lifecycle,
                    "stage": run.stage,
                    "wait_reason": run.wait_reason,
                    "resolution": run.resolution,
                },
                indent=2,
            )
            + "\n"
        )
    else:
        console.print(f"[yellow]Run {run.run_id} cancelled:[/yellow]")
        console.print(f"  • Lifecycle: {run.lifecycle}")
        console.print(f"  • Stage: {run.stage}")
        console.print(f"  • Reason: {run.wait_reason}")

    sys.exit(ExitCode.SUCCESS)


def run_stage_saved_command(
    ctx: typer.Context,
    snapshot_id: str = typer.Option(..., "--snapshot-id", help="Verified saved snapshot ID"),
    question: str = typer.Option(
        ..., "--question", "-q", help="Research question for the contract"
    ),
    claim_id: str = typer.Option(..., "--claim-id", help="Proposed Claim ID"),
    claim_title: str = typer.Option(..., "--claim-title", help="Proposed Claim title"),
    quote: str = typer.Option(
        ..., "--quote", help="Exact literal quote from the saved snapshot body"
    ),
    statement: str | None = typer.Option(
        None, "--statement", help="Claim statement (defaults to the literal quote)"
    ),
    claim_type: str = typer.Option(
        "source_statement", "--claim-type", help="Claim type (e.g. source_statement or fact)"
    ),
    confidence: str = typer.Option("medium", "--confidence", help="Claim confidence level"),
    evidence_id: str | None = typer.Option(
        None, "--evidence-id", help="Proposed Evidence ID (defaults to evi-<claim-id>)"
    ),
    locator: str = typer.Option("saved-content/body", "--locator", help="Citation locator"),
    thesis_id: str | None = typer.Option(None, "--thesis-id", help="Optional proposed Thesis ID"),
    thesis_title: str | None = typer.Option(
        None, "--thesis-title", help="Optional proposed Thesis title"
    ),
    thesis_statement: str | None = typer.Option(
        None, "--thesis-statement", help="Optional proposed Thesis statement"
    ),
    falsifier: list[str] | None = typer.Option(
        None, "--falsifier", help="Falsifier condition for optional Thesis (repeatable)"
    ),
    run_id: str | None = typer.Option(None, "--run-id", help="Optional explicit Run ID"),
    as_json: bool = typer.Option(False, "--json", help="Output JSON format"),
) -> None:
    """Stage a controlled offline research run from a verified saved material snapshot for state propose."""
    import hashlib

    from irh.application.material_browser import browse_material
    from irh.application.review import build_blind_review_task, build_compare_review_task
    from irh.contracts.result import Completeness, ResultPackage
    from irh.contracts.review import ReviewPhase, ReviewResult, ReviewResultItem, ReviewVerdict
    from irh.domain.common import WorkspaceMode
    from irh.ports.clock import SystemClock

    workspace_path: Path | None = ctx.obj.get("workspace")
    if not workspace_path:
        err_console.print("[red]Error: Workspace must be specified via --workspace.[/red]")
        sys.exit(ExitCode.USAGE_ERROR)
    is_json = as_json or bool(ctx.obj.get("json", False))

    try:
        if load_workspace_config(workspace_path).mode != WorkspaceMode.FIXTURE:
            raise ValueError(
                "Staging simulated saved-material runs requires a 'fixture' mode workspace"
            )
        shown = browse_material(workspace_path, "show", snapshot_id=snapshot_id)
        item = shown["items"][0]
        body = item.get("body")
        body_hash = item.get("body_hash")
        source_id = item.get("source_id")
        if (
            not isinstance(body, str)
            or not isinstance(body_hash, str)
            or not isinstance(source_id, str)
        ):
            raise ValueError(f"Snapshot '{snapshot_id}' does not have a verified saved text body")
        if not quote.strip() or quote not in body:
            raise ValueError(
                "Quote must be a non-empty literal substring of the verified saved body"
            )
        if thesis_id is not None and (not thesis_title or not thesis_statement):
            raise ValueError(
                "--thesis-title and --thesis-statement are required when --thesis-id is set"
            )

        clock = SystemClock()
        eff_evidence_id = evidence_id or f"evi-{claim_id}"
        eff_statement = statement or quote
        runner = ControlledRunner(workspace_path, clock=clock)
        try:
            created_run_id, contract = runner.create_run(
                question=question,
                run_id=run_id,
                permitted_source_ids=[source_id],
                permitted_artifact_hashes=[body_hash],
            )
            citation = {
                "source_id": source_id,
                "snapshot_id": snapshot_id,
                "locator": locator,
                "text_hash": body_hash,
                "quote": quote,
            }
            proposed_theses = []
            proposed_links = [
                {"source_id": claim_id, "target_id": eff_evidence_id, "relation": "supports"}
            ]
            if thesis_id is not None:
                proposed_theses.append(
                    {
                        "thesis_id": thesis_id,
                        "title": thesis_title,
                        "statement": thesis_statement,
                        "confidence": "low",
                        "falsifiers": list(falsifier)
                        if falsifier
                        else ["Counter-evidence confirmed"],
                    }
                )
                proposed_links.append(
                    {"source_id": thesis_id, "target_id": claim_id, "relation": "depends_on"}
                )

            package = ResultPackage.model_validate(
                {
                    "contract_id": contract.contract_id,
                    "contract_hash": contract.compute_hash(),
                    "run_id": created_run_id,
                    "executor_id": "offline-staged",
                    "completeness": Completeness.COMPLETE.value,
                    "simulated": True,
                    "requirement_manifest": dict.fromkeys(contract.requirement_ids, "MET"),
                    "proposed_claims": [
                        {
                            "claim_id": claim_id,
                            "title": claim_title,
                            "statement": eff_statement,
                            "claim_type": claim_type,
                            "confidence": confidence,
                            "citations": [citation],
                        }
                    ],
                    "proposed_evidence": [
                        {
                            "evidence_id": eff_evidence_id,
                            "claim_id": claim_id,
                            "snapshot_id": snapshot_id,
                            "locator": locator,
                            "quote": quote,
                            "quote_hash": hashlib.sha256(quote.encode("utf-8")).hexdigest(),
                        }
                    ],
                    "proposed_theses": proposed_theses,
                    "proposed_links": proposed_links,
                    "cited_sources": [citation],
                    "identified_gaps": [
                        "Staged offline from saved material; no live provider execution"
                    ],
                }
            )
            runner.execute_run(created_run_id, result_package=package, stop_at_review=True)
        finally:
            runner.close()

        blind_task = build_blind_review_task(workspace_path, contract, clock=clock)
        blind_res = ReviewResult(
            result_id=f"blind-{created_run_id}",
            task_id=blind_task.task_id,
            task_hash=blind_task.compute_hash(),
            reviewer_id="fixture-reviewer",
            phase=ReviewPhase.BLIND,
            verdict=ReviewVerdict.APPROVE,
            items=[
                ReviewResultItem(
                    target_id=req,
                    verdict=ReviewVerdict.APPROVE,
                    rule_id="FIXTURE-SEMANTIC",
                    reason="Explicit offline staged saved-material protocol fixture, not an independent provider judgment.",
                    citations=[quote],
                )
                for req in contract.requirement_ids
            ],
            simulated=True,
            created_at=clock.now_iso(),
        )
        cmp_task = build_compare_review_task(
            workspace_path, contract, package, blind_res.compute_hash(), clock=clock
        )
        cmp_res = ReviewResult(
            result_id=f"compare-{created_run_id}",
            task_id=cmp_task.task_id,
            task_hash=cmp_task.compute_hash(),
            reviewer_id="fixture-reviewer",
            phase=ReviewPhase.COMPARE,
            verdict=ReviewVerdict.APPROVE,
            items=[
                ReviewResultItem(
                    target_id=claim_id,
                    verdict=ReviewVerdict.APPROVE,
                    rule_id="FIXTURE-SEMANTIC",
                    reason="Explicit offline staged saved-material review fixture only.",
                    citations=[quote],
                )
            ],
            simulated=True,
            created_at=clock.now_iso(),
        )
        for directory in ("review_results", "review_materials"):
            (workspace_path / directory).mkdir(exist_ok=True)
        materials = {
            source_id: {
                "snapshot_id": snapshot_id,
                "artifact_hash": body_hash,
                "text": body,
            }
        }
        for res in (blind_res, cmp_res):
            (workspace_path / "review_results" / f"{res.result_id}.json").write_text(
                res.canonical_json(), encoding="utf-8"
            )
            (workspace_path / "review_materials" / f"{res.result_id}.json").write_text(
                json.dumps(materials), encoding="utf-8"
            )
    except ScopeViolationError as exc:
        _exit_scope_violation(exc, is_json=is_json, context_label="staged run")
    except WorkspaceBusyError as exc:
        err_console.print(f"[red]Workspace busy: {exc}[/red]")
        sys.exit(ExitCode.WORKSPACE_BUSY)
    except Exception as exc:
        if is_json:
            sys.stdout.write(json.dumps({"status": "rejected", "message": str(exc)}) + "\n")
        else:
            err_console.print(f"[red]Stage saved run failed: {exc}[/red]")
        sys.exit(ExitCode.REJECTED)

    payload = {
        "status": "ok",
        "run_id": created_run_id,
        "contract_id": contract.contract_id,
        "snapshot_id": snapshot_id,
        "claim_id": claim_id,
        "evidence_id": eff_evidence_id,
        "thesis_id": thesis_id,
        "simulated": True,
    }
    if is_json:
        sys.stdout.write(json.dumps(payload, indent=2) + "\n")
    else:
        console.print(
            f"[green]Staged offline research run from saved material:[/green] {created_run_id}"
        )
        console.print(f"  • Snapshot ID: {snapshot_id}")
        console.print(f"  • Claim ID: {claim_id} (Evidence: {eff_evidence_id})")
        if thesis_id:
            console.print(f"  • Thesis ID: {thesis_id}")
    sys.exit(ExitCode.SUCCESS)


def run_review_command(
    ctx: typer.Context,
    run_id: str = typer.Argument(..., help="Run ID waiting at REVIEW stage"),
    provider: str | None = typer.Option(
        None,
        "--provider",
        "-p",
        help="Independent Reviewer CLI provider ('codex', 'opencode', or 'cline'); defaults to 'irh config'",
    ),
    model: str | None = typer.Option(
        None,
        "--model",
        "-m",
        help="Independent Reviewer model ID; defaults to 'irh config'",
    ),
    reasoning_effort: str | None = typer.Option(
        None,
        "--reasoning-effort",
        help="Optional reasoning effort override for Reviewer",
    ),
    review_fixture: Path | None = typer.Option(
        None,
        "--review-fixture",
        "-f",
        help="Optional pre-recorded ReviewResult JSON for deterministic offline review",
    ),
    offline_review: bool = typer.Option(
        False,
        "--offline-review",
        help="Synthesize deterministic fixture review from permitted citations (offline testing)",
    ),
    timeout: int = typer.Option(180, "--timeout", help="Timeout in seconds for reviewer CLI"),
    as_json: bool = typer.Option(False, "--json", help="Output JSON format"),
) -> None:
    """Execute 2-phase independent Blind -> Compare review for a waiting run and advance through QA & commit."""
    from irh.application.ask_workflow import review_and_advance_run

    workspace_path: Path | None = ctx.obj.get("workspace")
    is_json = as_json or ctx.obj.get("json", False)

    if workspace_path is None:
        err_console.print(
            "[red]Error: Workspace must be specified via --workspace or auto-discovered.[/red]"
        )
        raise typer.Exit(ExitCode.USAGE_ERROR)

    try:
        outcome = review_and_advance_run(
            Path(workspace_path),
            run_id,
            reviewer_provider=provider,
            reviewer_model=model,
            reviewer_reasoning_effort=reasoning_effort,
            review_fixture=review_fixture,
            offline_fixture_review=offline_review,
            timeout_seconds=timeout,
        )
    except Exception as exc:
        if is_json:
            sys.stdout.write(
                json.dumps({"status": "rejected", "error": str(exc)}, ensure_ascii=False) + "\n"
            )
        else:
            err_console.print(f"[red]Review execution error: {exc}[/red]")
        raise typer.Exit(ExitCode.REJECTED) from exc

    if is_json:
        sys.stdout.write(
            json.dumps(
                outcome.model_dump(mode="json"), ensure_ascii=False, indent=2, sort_keys=True
            )
            + "\n"
        )
    else:
        console.print(
            f"[green]2-Phase Independent Review Completed[/green] for Run [cyan]{outcome.run_id}[/cyan]"
        )
        console.print(f"  • Reviewer: [magenta]{outcome.reviewer_id}[/magenta]")
        console.print(f"  • Verdict: [bold]{outcome.review_verdict}[/bold]")
        if outcome.resolution is None:
            reason_suffix = f" / {outcome.wait_reason}" if outcome.wait_reason else ""
            console.print(
                f"  • Resolution: [yellow]HOLD[/yellow] "
                f"({outcome.lifecycle} / {outcome.stage}{reason_suffix}, State: v{outcome.checkpoint_version})"
            )
        else:
            console.print(
                f"  • Resolution: [bold]{outcome.resolution}[/bold] "
                f"(Disposition: {outcome.commit_disposition}, State: v{outcome.checkpoint_version})"
            )
        if outcome.resolution != "COMMITTED" and (
            outcome.review_hold_items or outcome.identified_gaps
        ):
            reasons = list(outcome.review_hold_items)
            existing = "\n".join(reasons)
            for gap in outcome.identified_gaps:
                if gap and gap not in existing:
                    reasons.append(gap)
            console.print("  • Hold / Review Reasons:")
            for line in reasons[:5]:
                console.print(f"      - {line}")
            if len(reasons) > 5:
                console.print(f"      ... (+{len(reasons) - 5} more)")
    if outcome.resolution == "REJECTED":
        raise typer.Exit(ExitCode.REJECTED)
    raise typer.Exit(ExitCode.SUCCESS)
