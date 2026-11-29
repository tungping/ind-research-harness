"""Implementation of irh state commands."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from irh.application.anomaly_candidates import build_anomaly_candidates
from irh.application.branch_proposals import build_branch_proposals
from irh.application.domain_playbook import build_domain_playbook
from irh.application.industry_graph import build_industry_graph
from irh.application.state_authority import StateAuthority
from irh.application.state_hygiene import build_state_hygiene
from irh.application.state_version_diff import diff_state_versions
from irh.application.v03_integration import build_v03_integration
from irh.application.watch_plan import build_watch_plan
from irh.application.watch_queries import build_watch_queries
from irh.domain.common import ExitCode

console = Console(stderr=False)
err_console = Console(stderr=True)


def state_show_command(
    ctx: typer.Context,
    as_of: int | None = typer.Option(None, "--as-of", "-v", help="State version snapshot to view"),
    json_output: bool = typer.Option(False, "--json", help="Output in JSON format."),
) -> None:
    """Show current active canonical knowledge objects in workspace."""
    workspace_path = ctx.obj.get("workspace")
    if not workspace_path:
        err_console.print("[red]Error: Workspace must be specified via --workspace.[/red]")
        sys.exit(ExitCode.USAGE_ERROR)

    ws_dir = Path(workspace_path)
    as_json = json_output or ctx.obj.get("json", False)

    auth = StateAuthority(ws_dir)
    try:
        revs = auth.get_current_state(as_of_version=as_of)
    finally:
        auth.close()

    if as_json:
        sys.stdout.write(json.dumps([r.model_dump() for r in revs], indent=2) + "\n")
    else:
        table = Table(title=f"Canonical State ({len(revs)} objects)", show_header=True)
        table.add_column("Object ID", style="cyan")
        table.add_column("Rev", justify="right")
        table.add_column("Kind", style="magenta")
        table.add_column("Validity", style="bold")
        table.add_column("Confidence")
        table.add_column("Summary")

        for r in revs:
            summary = ""
            if "statement" in r.payload:
                summary = str(r.payload["statement"])[:60]
            elif "raw_text" in r.payload:
                summary = str(r.payload["raw_text"])[:60]
            elif "extracted_text" in r.payload:
                summary = str(r.payload["extracted_text"])[:60]

            val_color = (
                "green"
                if r.validity == "active"
                else "yellow"
                if r.validity == "needs_review"
                else "red"
            )
            table.add_row(
                r.object_id,
                str(r.revision),
                r.kind.value,
                f"[{val_color}]{r.validity.value}[/{val_color}]",
                r.confidence.value,
                summary,
            )
        console.print(table)
    sys.exit(ExitCode.SUCCESS)


def state_watch_queries_command(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Output in JSON format."),
) -> None:
    """Generate deterministic next watch queries from the current canonical State."""
    workspace_path = ctx.obj.get("workspace")
    if not workspace_path:
        err_console.print("[red]Error: Workspace must be specified via --workspace.[/red]")
        sys.exit(ExitCode.USAGE_ERROR)

    result = build_watch_queries(Path(workspace_path))
    as_json = json_output or ctx.obj.get("json", False)
    if as_json:
        sys.stdout.write(
            json.dumps(
                result.model_dump(mode="json"),
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
            + "\n"
        )
    else:
        title = "Watch Queries" if result.status == "ok" else "Watch Queries (empty)"
        table = Table(title=title, show_header=True)
        table.add_column("Priority", justify="right")
        table.add_column("Reason")
        table.add_column("Source")
        table.add_column("Query")
        for item in result.queries:
            table.add_row(
                str(item.priority),
                item.reason.value,
                f"{item.source_object_type.value}:{item.source_object_id}",
                item.query,
            )
        console.print(table)
        console.print(result.explanation)
    sys.exit(ExitCode.SUCCESS)


def state_watch_plan_command(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Output in JSON format."),
) -> None:
    """Compile deterministic research work items from current F1 watch queries."""
    workspace_path = ctx.obj.get("workspace")
    if not workspace_path:
        err_console.print("[red]Error: Workspace must be specified via --workspace.[/red]")
        sys.exit(ExitCode.USAGE_ERROR)

    result = build_watch_plan(Path(workspace_path))
    as_json = json_output or ctx.obj.get("json", False)
    if as_json:
        sys.stdout.write(
            json.dumps(
                result.model_dump(mode="json"),
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
            + "\n"
        )
    else:
        title = "Research Work Plan" if result.status == "ok" else "Research Work Plan (empty)"
        table = Table(title=title, show_header=True)
        table.add_column("Work Item")
        table.add_column("Priority", justify="right")
        table.add_column("Reason")
        table.add_column("Research Mode")
        table.add_column("Source")
        table.add_column("Query")
        for item in result.work_items:
            table.add_row(
                item.work_item_id,
                str(item.priority),
                item.reason.value,
                item.research_mode.value,
                f"{item.source_object_type.value}:{item.source_object_id}",
                item.query,
            )
        console.print(table)
        console.print(result.explanation)
    sys.exit(ExitCode.SUCCESS)


def state_industry_graph_command(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Output in JSON format."),
) -> None:
    """Show a deterministic read-only graph of current canonical State."""
    workspace_path = ctx.obj.get("workspace")
    if not workspace_path:
        err_console.print("[red]Error: Workspace must be specified via --workspace.[/red]")
        sys.exit(ExitCode.USAGE_ERROR)

    result = build_industry_graph(Path(workspace_path))
    as_json = json_output or ctx.obj.get("json", False)
    if as_json:
        sys.stdout.write(
            json.dumps(
                result.model_dump(mode="json"),
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
            + "\n"
        )
    else:
        title = "Industry Graph" if result.status == "ok" else "Industry Graph (empty)"
        table = Table(title=title, show_header=True)
        table.add_column("Object")
        table.add_column("Kind")
        table.add_column("Confidence")
        table.add_column("Display")
        for node in result.nodes:
            table.add_row(
                f"{node.object_id}:r{node.revision}",
                node.kind.value,
                node.confidence.value,
                node.display_text,
            )
        console.print(table)
        console.print(
            f"Edges: {result.summary.edge_count}; observed paths: "
            f"{result.summary.observed_path_count}; unresolved paths: "
            f"{result.summary.unresolved_path_count}"
        )
        console.print(result.explanation)
    sys.exit(ExitCode.SUCCESS)


def state_domain_playbook_command(
    ctx: typer.Context,
    domain: str = typer.Option("semiconductor", "--domain", help="Domain playbook to apply."),
    json_output: bool = typer.Option(False, "--json", help="Output in JSON format."),
) -> None:
    """Attach a versioned domain checklist to current F2 work items."""
    workspace_path = ctx.obj.get("workspace")
    if not workspace_path:
        err_console.print("[red]Error: Workspace must be specified via --workspace.[/red]")
        sys.exit(ExitCode.USAGE_ERROR)

    result = build_domain_playbook(Path(workspace_path), domain=domain)
    as_json = json_output or ctx.obj.get("json", False)
    if as_json:
        sys.stdout.write(
            json.dumps(
                result.model_dump(mode="json"),
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
            + "\n"
        )
    else:
        title = "Domain Playbook" if result.status == "ok" else f"Domain Playbook ({result.status})"
        table = Table(title=title, show_header=True)
        table.add_column("Work Item")
        table.add_column("Mode")
        table.add_column("Source")
        table.add_column("Checks", justify="right")
        for item in result.items:
            table.add_row(
                item.work_item_id,
                item.research_mode.value,
                f"{item.source_object_type.value}:{item.source_object_id}",
                str(len(item.checks)),
            )
        console.print(table)
        console.print(result.explanation)
    sys.exit(ExitCode.SUCCESS)


def state_anomaly_candidates_command(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Output in JSON format."),
) -> None:
    """Detect deterministic research candidates from explicit State changes."""
    workspace_path = ctx.obj.get("workspace")
    if not workspace_path:
        err_console.print("[red]Error: Workspace must be specified via --workspace.[/red]")
        sys.exit(ExitCode.USAGE_ERROR)

    result = build_anomaly_candidates(Path(workspace_path))
    as_json = json_output or ctx.obj.get("json", False)
    if as_json:
        sys.stdout.write(
            json.dumps(
                result.model_dump(mode="json"),
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
            + "\n"
        )
    else:
        title = (
            "Anomaly Candidates"
            if result.status == "ok"
            else f"Anomaly Candidates ({result.status})"
        )
        table = Table(title=title, show_header=True)
        table.add_column("Candidate")
        table.add_column("Trigger")
        table.add_column("Change")
        table.add_column("Relative", justify="right")
        for candidate in result.candidates:
            table.add_row(
                candidate.candidate_id,
                f"{candidate.trigger_object_id}:r{candidate.trigger_revision}",
                candidate.detected_change.direction,
                candidate.detected_change.relative_change,
            )
        console.print(table)
        console.print(result.explanation)
    sys.exit(ExitCode.SUCCESS)


def state_branch_proposals_command(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Output in JSON format."),
) -> None:
    """Compose bounded non-executable research branch proposals."""
    workspace_path = ctx.obj.get("workspace")
    if not workspace_path:
        err_console.print("[red]Error: Workspace must be specified via --workspace.[/red]")
        sys.exit(ExitCode.USAGE_ERROR)

    result = build_branch_proposals(Path(workspace_path))
    as_json = json_output or ctx.obj.get("json", False)
    if as_json:
        sys.stdout.write(
            json.dumps(
                result.model_dump(mode="json"),
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
            + "\n"
        )
    else:
        title = (
            "Branch Proposals" if result.status == "ok" else f"Branch Proposals ({result.status})"
        )
        table = Table(title=title, show_header=True)
        table.add_column("Proposal")
        table.add_column("Work Item")
        table.add_column("Source")
        table.add_column("Budget", justify="right")
        table.add_column("Depth", justify="right")
        for proposal in result.proposals:
            table.add_row(
                proposal.proposal_id,
                proposal.work_item_id,
                f"{proposal.source_object_type.value}:{proposal.source_object_id}:r{proposal.source_revision}",
                str(proposal.budget_limit),
                str(proposal.depth_limit),
            )
        console.print(table)
        console.print(result.explanation)
    sys.exit(ExitCode.SUCCESS)


def state_hygiene_command(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Output in JSON format."),
) -> None:
    """Inspect State hygiene and emit bounded non-executable repair proposals."""
    workspace_path = ctx.obj.get("workspace")
    if not workspace_path:
        err_console.print("[red]Error: Workspace must be specified via --workspace.[/red]")
        sys.exit(ExitCode.USAGE_ERROR)

    result = build_state_hygiene(Path(workspace_path))
    as_json = json_output or ctx.obj.get("json", False)
    if as_json:
        sys.stdout.write(
            json.dumps(
                result.model_dump(mode="json"),
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
            + "\n"
        )
    else:
        title = "State Hygiene" if result.status == "ok" else "State Hygiene (empty)"
        table = Table(title=title, show_header=True)
        table.add_column("Finding")
        table.add_column("Type")
        table.add_column("Object")
        table.add_column("Resolution")
        for finding in result.findings:
            table.add_row(
                finding.finding_id,
                finding.finding_type.value,
                f"{finding.object_id}:r{finding.object_revision}",
                finding.resolution.value,
            )
        console.print(table)
        console.print(result.explanation)
    sys.exit(ExitCode.SUCCESS)


def state_v03_integration_command(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Output in JSON format."),
) -> None:
    """Run the read-only v0.3 F1-F7 integration snapshot."""
    workspace_path = ctx.obj.get("workspace")
    if not workspace_path:
        err_console.print("[red]Error: Workspace must be specified via --workspace.[/red]")
        sys.exit(ExitCode.USAGE_ERROR)

    result = build_v03_integration(Path(workspace_path))
    as_json = json_output or ctx.obj.get("json", False)
    if as_json:
        sys.stdout.write(
            json.dumps(
                result.model_dump(mode="json"),
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
            + "\n"
        )
    else:
        table = Table(title=f"v0.3 F1-F7 Integration ({result.status.value})", show_header=True)
        table.add_column("Stage")
        table.add_column("Status")
        table.add_column("Items", justify="right")
        for stage in result.stages:
            table.add_row(stage.stage, stage.status.value, str(stage.item_count))
        console.print(table)
        console.print(result.explanation)
        console.print(f"Frozen State: {result.frozen_state_digest}")
        console.print(f"Bindings: {result.summary.binding_count}")
    sys.exit(ExitCode.SUCCESS)


def state_history_command(
    ctx: typer.Context,
    object_id: str = typer.Argument(..., help="Object ID to view history for"),
) -> None:
    """Show full revision history of a canonical object."""
    workspace_path = ctx.obj.get("workspace")
    if not workspace_path:
        err_console.print("[red]Error: Workspace must be specified via --workspace.[/red]")
        sys.exit(ExitCode.USAGE_ERROR)

    ws_dir = Path(workspace_path)
    as_json = ctx.obj.get("json", False)

    auth = StateAuthority(ws_dir)
    try:
        history = auth.get_object_history(object_id)
    finally:
        auth.close()

    if as_json:
        sys.stdout.write(json.dumps([r.model_dump() for r in history], indent=2) + "\n")
    else:
        table = Table(
            title=f"History for '{object_id}' ({len(history)} revisions)", show_header=True
        )
        table.add_column("Rev", justify="right")
        table.add_column("Kind")
        table.add_column("Validity")
        table.add_column("Confidence")
        table.add_column("Retraction / Supersede")

        for r in history:
            info = r.retraction_reason or (
                f"Superseded by {r.superseded_by}" if r.superseded_by else ""
            )
            table.add_row(
                str(r.revision),
                r.kind.value,
                r.validity.value,
                r.confidence.value,
                info,
            )
        console.print(table)
    sys.exit(ExitCode.SUCCESS)


def state_retract_command(
    ctx: typer.Context,
    object_id: str = typer.Argument(..., help="Object ID to retract"),
    reason: str = typer.Option(..., "--reason", "-r", help="Reason for retraction"),
    evidence: str | None = typer.Option(
        None, "--evidence", "-e", help="Evidence ID justifying retraction"
    ),
) -> None:
    """Compute retraction cascade and commit retraction diff."""
    workspace_path = ctx.obj.get("workspace")
    if not workspace_path:
        err_console.print("[red]Error: Workspace must be specified via --workspace.[/red]")
        sys.exit(ExitCode.USAGE_ERROR)

    ws_dir = Path(workspace_path)
    as_json = ctx.obj.get("json", False)

    auth = StateAuthority(ws_dir)
    try:
        diff = auth.compute_retraction_closure(
            target_object_id=object_id,
            reason=reason,
            justifying_evidence_id=evidence,
        )
        outcome = auth.submit_diff(diff)
    finally:
        auth.close()

    if as_json:
        sys.stdout.write(json.dumps(outcome.model_dump(), indent=2) + "\n")
    else:
        console.print("[green]Retraction committed successfully:[/green]")
        console.print(f"  Resulting State Version: {outcome.resulting_state_version}")
        console.print(f"  Commit ID:               {outcome.commit_id}")
        console.print(f"  Operations executed:     {len(diff.operations)}")

    sys.exit(ExitCode.SUCCESS)


def state_explain_command(
    ctx: typer.Context,
    object_id: str = typer.Argument(..., help="Object ID to explain"),
    as_of: int | None = typer.Option(None, "--as-of", "-v", help="State version snapshot to view"),
    json_output: bool = typer.Option(False, "--json", help="Output in JSON format."),
) -> None:
    """Explain the complete epistemic basis, QA trail, and counter-evidence of an object."""
    workspace_path = ctx.obj.get("workspace")
    if not workspace_path:
        err_console.print("[red]Error: Workspace must be specified via --workspace.[/red]")
        sys.exit(ExitCode.USAGE_ERROR)

    ws_dir = Path(workspace_path)
    as_json = json_output or ctx.obj.get("json", False)

    auth = StateAuthority(ws_dir)
    try:
        node = auth.explain_object(object_id=object_id, as_of_version=as_of)
    except Exception as exc:
        err_console.print(f"[red]Error: {exc}[/red]")
        auth.close()
        sys.exit(ExitCode.REJECTED)
    finally:
        auth.close()

    if as_json:
        sys.stdout.write(json.dumps(node.model_dump(), indent=2) + "\n")
    else:
        val_color = (
            "green"
            if node.validity == "active"
            else "yellow"
            if node.validity == "needs_review"
            else "red"
        )
        console.print(
            f"\n[bold cyan]Explain Knowledge Object:[/bold cyan] [bold]{node.object_id}[/bold] "
            f"(r{node.revision}, {node.kind.value}, [{val_color}]{node.validity.value}[/{val_color}], "
            f"confidence: [bold]{node.confidence.value}[/bold])"
        )
        console.print(f"[bold]Summary:[/bold] {node.summary}\n")

        if node.retraction_reason:
            console.print(
                f"[bold red]Retraction / Invalidation Notice:[/bold red] {node.retraction_reason}\n"
            )

        # 1. Epistemic Provenance
        prov_table = Table(title="Epistemic Provenance", show_header=False, box=None)
        prov_table.add_column("Field", style="bold")
        prov_table.add_column("Value")
        prov_table.add_row("Commit ID", node.commit_id or "N/A")
        prov_table.add_row(
            "State Version", f"v{node.state_version}" if node.state_version is not None else "N/A"
        )
        prov_table.add_row("Committed At", node.committed_at or "N/A")
        prov_table.add_row("Run ID", node.run_id or "N/A")
        prov_table.add_row("QA Digest", node.qa_digest[:16] + "..." if node.qa_digest else "N/A")
        console.print(prov_table)
        console.print()

        # 2. Supporting Links
        if node.supporting_links:
            sup_table = Table(title="Supporting Dependencies & Links", show_header=True)
            sup_table.add_column("Target ID", style="cyan")
            sup_table.add_column("Rev", justify="right")
            sup_table.add_column("Kind")
            sup_table.add_column("Relation", style="green")
            sup_table.add_column("Validity")
            sup_table.add_column("Rationale")
            for sl in node.supporting_links:
                sup_table.add_row(
                    sl.target_id,
                    str(sl.target_revision),
                    sl.target_kind.value,
                    sl.relation.value,
                    sl.target_validity.value,
                    sl.rationale,
                )
            console.print(sup_table)
            console.print()

        # 3. Counter-Evidence & Contradictions
        if node.counter_links:
            cnt_table = Table(
                title="⚠️ Counter-Evidence & Falsifiers (CONTRADICTS)", show_header=True
            )
            cnt_table.add_column("Counter ID", style="red")
            cnt_table.add_column("Rev", justify="right")
            cnt_table.add_column("Kind")
            cnt_table.add_column("Rationale")
            cnt_table.add_column("Counter Statement")
            for cl in node.counter_links:
                cnt_table.add_row(
                    cl.target_id,
                    str(cl.target_revision),
                    cl.target_kind.value,
                    cl.rationale,
                    cl.target_summary[:60],
                )
            console.print(cnt_table)
            console.print()

        # 4. Evidence Chain
        if node.evidence_chain:
            ev_table = Table(title="Evidence Chain & Source Locators", show_header=True)
            ev_table.add_column("Evidence ID", style="cyan")
            ev_table.add_column("Locator", style="magenta")
            ev_table.add_column("Publisher / Source")
            ev_table.add_column("Published At")
            ev_table.add_column("Extracted Text")
            for ev in node.evidence_chain:
                ev_table.add_row(
                    ev.evidence_id,
                    ev.locator,
                    f"{ev.publisher or 'N/A'}",
                    f"{ev.published_at or 'N/A'}",
                    ev.extracted_text[:60] + "..."
                    if len(ev.extracted_text) > 60
                    else ev.extracted_text,
                )
            console.print(ev_table)
            console.print()

    sys.exit(ExitCode.SUCCESS)


def state_diff_command(
    ctx: typer.Context,
    from_version: int = typer.Option(
        ..., "--from-version", help="Starting Canonical State version (>= 0)."
    ),
    to_version: int = typer.Option(
        ..., "--to-version", help="Target Canonical State version (>= from-version)."
    ),
    json_output: bool = typer.Option(False, "--json", help="Output in JSON format."),
) -> None:
    """Compare two committed Canonical State versions without writes."""
    as_json = json_output or ctx.obj.get("json", False)
    try:
        result = diff_state_versions(
            ctx.obj.get("workspace"),
            from_version=from_version,
            to_version=to_version,
        )
    except (ValueError, OSError, sqlite3.Error) as exc:
        payload = {"status": "REJECTED", "error": str(exc)}
        typer.echo(json.dumps(payload, ensure_ascii=False) if as_json else f"REJECTED: {exc}")
        raise typer.Exit(ExitCode.REJECTED) from exc
    if as_json:
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2))
        raise typer.Exit(ExitCode.SUCCESS)
    summary = result["summary"]
    typer.echo(
        f"state diff v{from_version} -> v{to_version}\t{result['status']}\t"
        f"{result['change_status']}\tcommits={summary['commit_count_in_range']}\t"
        f"added={summary['added_count']}\tupdated={summary['updated_count']}\t"
        f"validity_changed={summary['validity_changed_count']}\t"
        f"retracted={summary['retracted_count']}\tsuperseded={summary['superseded_count']}\t"
        f"unchanged={summary['unchanged_count']}"
    )
    for item in result["object_changes"]:
        old_rev = f"r{item['from']['revision']}" if item["from"] else "none"
        new_rev = f"r{item['to']['revision']}"
        typer.echo(
            f"{item['object_id']}\t{item['kind']}\t{item['primary_change']}\t"
            f"{old_rev}->{new_rev}\t{item['to']['validity']}\t"
            f"commit={item['to']['commit_id']}\t{item['to']['summary']}"
        )
    raise typer.Exit(ExitCode.SUCCESS)
