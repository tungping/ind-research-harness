"""Main CLI entry point for irh."""

from __future__ import annotations

import sys
from pathlib import Path

import typer

from irh import __version__ as CLI_VERSION
from irh.application.cli_config import discover_workspace_path
from irh.cli.commands.add import add_command
from irh.cli.commands.ask import ask_command
from irh.cli.commands.auth import (
    auth_login_command,
    auth_logout_command,
    auth_ollama_command,
    auth_set_key_command,
    auth_status_command,
)
from irh.cli.commands.automation import (
    automation_evidence_command,
    automation_schedule_add_command,
    automation_schedule_list_command,
    automation_schedule_pause_command,
    automation_schedule_resume_command,
    automation_schedule_show_command,
    automation_serve_command,
    automation_status_command,
    automation_tick_command,
)
from irh.cli.commands.automation_w5 import (
    automation_incident_ack_command,
    automation_incidents_list_command,
    automation_metrics_command,
    automation_outbox_list_command,
    automation_outbox_retry_command,
    automation_service_render_command,
)
from irh.cli.commands.backup import backup_command
from irh.cli.commands.config import (
    config_get_command,
    config_set_command,
    config_show_command,
    config_unset_command,
)
from irh.cli.commands.demo import demo_command
from irh.cli.commands.doctor import doctor_command
from irh.cli.commands.eval import (
    eval_baseline_command,
    eval_calibration_command,
    eval_quality_command,
    eval_run_command,
)
from irh.cli.commands.export import export_command
from irh.cli.commands.failure import failure_record_command, failure_show_command
from irh.cli.commands.forecast import (
    forecast_adjudicate_command,
    forecast_history_command,
    forecast_label_history_command,
    forecast_list_command,
    forecast_mark_due_command,
    forecast_record_command,
    forecast_resolved_command,
    forecast_revise_command,
    forecast_unresolved_command,
    forecast_void_command,
    forecast_wp0_bea_pce_once_command,
    forecast_wp0_fomc_once_command,
)
from irh.cli.commands.ingest import ingest_command
from irh.cli.commands.init import init_command
from irh.cli.commands.material import (
    material_diff_command,
    material_list_command,
    material_search_command,
    material_show_command,
)
from irh.cli.commands.models import (
    models_add_command,
    models_list_command,
    models_probe_command,
    models_remove_command,
)
from irh.cli.commands.policy import policy_activate_command, policy_register_command
from irh.cli.commands.qa import qa_run_command
from irh.cli.commands.relay import relay_export_command, relay_import_command
from irh.cli.commands.report import (
    report_build_command,
    report_html_command,
    report_paper_sim_command,
    report_replay_command,
    report_serve_command,
    report_view_command,
)
from irh.cli.commands.restore import restore_command
from irh.cli.commands.run import (
    run_cancel_command,
    run_create_command,
    run_execute_command,
    run_resume_command,
    run_review_command,
    run_status_command,
)
from irh.cli.commands.scan import scan_command
from irh.cli.commands.schema import schema_check_command, schema_export_command
from irh.cli.commands.shell import shell_command
from irh.cli.commands.source import (
    source_add_command,
    source_list_command,
    source_pause_command,
    source_probe_command,
    source_replace_command,
    source_resume_command,
    source_show_command,
)
from irh.cli.commands.state import (
    state_anomaly_candidates_command,
    state_branch_proposals_command,
    state_diff_command,
    state_domain_playbook_command,
    state_explain_command,
    state_history_command,
    state_hygiene_command,
    state_industry_graph_command,
    state_retract_command,
    state_show_command,
    state_v03_integration_command,
    state_watch_plan_command,
    state_watch_queries_command,
)
from irh.cli.commands.state_workflow import state_commit_command, state_propose_command
from irh.cli.commands.status import status_command
from irh.cli.commands.triage import triage_command
from irh.cli.commands.ui import ui_command
from irh.cli.commands.verify import verify_command

_WORKSPACE_FREE_SUBCOMMANDS = frozenset({"schema", "init"})
PANEL_PORCELAIN = "1. Daily Workflow (Porcelain)"
PANEL_CORE = "2. Epistemic State & Research"
PANEL_OPS = "3. Governance, QA & Operations"

app = typer.Typer(
    name="irh",
    help=f"Industry Research Harness (IRH v{CLI_VERSION}) - Continuous Semiconductor & Memory Intelligence CLI",
    no_args_is_help=False,
    add_completion=True,
)
# Subcommand groups
run_app = typer.Typer(help="Manage and execute research runs.", no_args_is_help=True)
relay_app = typer.Typer(help="Exchange tasks and results via file relay.", no_args_is_help=True)
qa_app = typer.Typer(help="Quality assurance and verification gates.", no_args_is_help=True)
state_app = typer.Typer(
    help="Canonical state inspection, proposals and commits.", no_args_is_help=True
)
report_app = typer.Typer(help="Build and view research reports.", no_args_is_help=True)
schema_app = typer.Typer(help="Export and verify data contract schemas.", no_args_is_help=True)
eval_app = typer.Typer(help="Run offline evaluation suites.", no_args_is_help=True)
failure_app = typer.Typer(
    help="Record and inspect research failure attributions.", no_args_is_help=True
)
forecast_app = typer.Typer(help="Record and inspect scoreable forecasts.", no_args_is_help=True)
source_app = typer.Typer(help="Manage safe public-source retrieval policies.", no_args_is_help=True)
material_app = typer.Typer(
    help="Browse saved offline material without writes.", no_args_is_help=True
)
automation_app = typer.Typer(
    help="Run durable automation schedules and queue workers.", no_args_is_help=True
)
automation_schedule_app = typer.Typer(
    help="Manage durable automation schedules.", no_args_is_help=True
)
automation_incidents_app = typer.Typer(
    help="Inspect and acknowledge automation incidents.", no_args_is_help=True
)
automation_outbox_app = typer.Typer(
    help="Inspect and retry local notification outbox events.", no_args_is_help=True
)
automation_service_app = typer.Typer(
    help="Render user-service templates without installing them.", no_args_is_help=True
)
policy_app = typer.Typer(
    help="Register immutable workspace policy versions and explicitly activate them.",
    no_args_is_help=True,
)
config_app = typer.Typer(
    help="View and persist dual-role model profiles (Executor & Reviewer) and CLI defaults.",
    no_args_is_help=True,
)
models_app = typer.Typer(
    help="Inspect, probe, and register supported CLI providers and models.",
    no_args_is_help=True,
)
auth_app = typer.Typer(
    help="Manage Dual-Track authentication: CLI subscriptions (codex/opencode/cline) and API/Ollama endpoints.",
    no_args_is_help=True,
)
app.add_typer(auth_app, name="auth", rich_help_panel=PANEL_PORCELAIN)
app.add_typer(config_app, name="config", rich_help_panel=PANEL_PORCELAIN)
app.add_typer(models_app, name="models", rich_help_panel=PANEL_PORCELAIN)
app.add_typer(state_app, name="state", rich_help_panel=PANEL_CORE)
app.add_typer(material_app, name="material", rich_help_panel=PANEL_CORE)
app.add_typer(run_app, name="run", rich_help_panel=PANEL_CORE)
app.add_typer(report_app, name="report", rich_help_panel=PANEL_CORE)
app.add_typer(forecast_app, name="forecast", rich_help_panel=PANEL_CORE)
app.add_typer(source_app, name="source", rich_help_panel=PANEL_CORE)
app.add_typer(qa_app, name="qa", rich_help_panel=PANEL_OPS)
app.add_typer(relay_app, name="relay", rich_help_panel=PANEL_OPS)
app.add_typer(failure_app, name="failure", rich_help_panel=PANEL_OPS)
app.add_typer(policy_app, name="policy", rich_help_panel=PANEL_OPS)
app.add_typer(eval_app, name="eval", rich_help_panel=PANEL_OPS)
app.add_typer(automation_app, name="automation", rich_help_panel=PANEL_OPS)
app.add_typer(schema_app, name="schema", rich_help_panel=PANEL_OPS)
material_app.command(name="list")(material_list_command)
material_app.command(name="show")(material_show_command)
material_app.command(name="search")(material_search_command)
material_app.command(name="diff")(material_diff_command)
config_app.command(name="show", help="Show effective CLI configuration.")(config_show_command)
config_app.command(name="get", help="Get a single effective CLI configuration value.")(
    config_get_command
)
config_app.command(name="set", help="Persist a CLI configuration value.")(config_set_command)
config_app.command(name="unset", help="Reset a CLI configuration key to default.")(
    config_unset_command
)
models_app.command(name="list", help="List builtin and custom-registered models.")(
    models_list_command
)
models_app.command(name="probe", help="Probe local CLI binaries and auth status.")(
    models_probe_command
)
models_app.command(name="add", help="Register a custom model ID in the local allowlist.")(
    models_add_command
)
models_app.command(name="remove", help="Remove a custom model ID from the local allowlist.")(
    models_remove_command
)
auth_app.command(
    name="status", help="Show unified authentication status across CLI and HTTP providers."
)(auth_status_command)
auth_app.command(name="set-key", help="Save an OpenAI-compatible API key & base URL (mode 0600).")(
    auth_set_key_command
)
auth_app.command(name="ollama", help="Configure local Ollama endpoint and register a model.")(
    auth_ollama_command
)
auth_app.command(
    name="login", help="Launch official interactive login for a CLI subscription provider."
)(auth_login_command)
auth_app.command(name="logout", help="Remove stored credentials for 'api' or 'ollama'.")(
    auth_logout_command
)
automation_app.add_typer(automation_schedule_app, name="schedule")
automation_app.add_typer(automation_incidents_app, name="incidents")
automation_app.add_typer(automation_outbox_app, name="outbox")
automation_app.add_typer(automation_service_app, name="service")

policy_app.command(
    name="register",
    help="Register an exact TOML policy payload without activating it.",
)(policy_register_command)
policy_app.command(
    name="activate",
    help="Explicitly activate a previously registered policy version.",
)(policy_activate_command)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"irh {CLI_VERSION}")
        raise typer.Exit(0)


@app.callback(invoke_without_command=True)
def main_callback(
    ctx: typer.Context,
    workspace: Path | None = typer.Option(
        None,
        "--workspace",
        "-w",
        help="Path to the IRH research workspace (auto-discovered from cwd if omitted).",
        envvar="IRH_WORKSPACE",
    ),
    json: bool = typer.Option(
        False,
        "--json",
        help="Output results in JSON format for automated evaluation and scripts.",
    ),
    version: bool = typer.Option(
        False,
        "--version",
        "-V",
        help="Show IRH CLI version and exit.",
        callback=_version_callback,
        is_eager=True,
    ),
) -> None:
    """Global parameters for all irh commands."""
    del version
    ctx.ensure_object(dict)
    if workspace is None and ctx.invoked_subcommand in _WORKSPACE_FREE_SUBCOMMANDS:
        resolved_ws, ws_source = None, "skipped"
    else:
        resolved_ws, ws_source = discover_workspace_path(explicit_workspace=workspace)
    ctx.obj["workspace"] = resolved_ws
    ctx.obj["workspace_source"] = ws_source
    ctx.obj["json"] = json

    if ctx.invoked_subcommand is None:
        if sys.stdin.isatty() and sys.stdout.isatty() and not json:
            from irh.application.interactive_shell import run_interactive_shell

            code = run_interactive_shell(workspace_path=resolved_ws)
            raise typer.Exit(code)
        typer.echo(ctx.get_help())
        raise typer.Exit(0)


# Direct top-level commands
app.command(
    name="shell",
    help="Launch the interactive Agent REPL TUI session (Claude Code / Codex style with /slash commands).",
    rich_help_panel=PANEL_PORCELAIN,
)(shell_command)
app.command(
    name="chat",
    help="Alias for 'irh shell': enter the interactive Agent REPL TUI session.",
    rich_help_panel=PANEL_PORCELAIN,
)(shell_command)
app.command(
    name="init",
    help="Initialize a new research workspace.",
    rich_help_panel=PANEL_PORCELAIN,
)(init_command)
app.command(
    name="status",
    help="Show workspace overview, Canonical State version, runs, forecasts, and model roles.",
    rich_help_panel=PANEL_PORCELAIN,
)(status_command)
app.command(
    name="add",
    help="Add a local file or directory of documents directly into workspace CAS without writing a manifest.",
    rich_help_panel=PANEL_PORCELAIN,
)(add_command)
app.command(
    name="ask",
    help="Execute end-to-end research inquiry: Contract -> Executor -> Blind/Compare Review -> 5-Stage QA -> Commit.",
    rich_help_panel=PANEL_PORCELAIN,
)(ask_command)
app.command(
    name="ui",
    help="Generate interactive HTML visualizers (html/replay/paper-sim) or launch read-only Web Dashboard (--serve).",
    rich_help_panel=PANEL_PORCELAIN,
)(ui_command)
app.command(
    name="export",
    help="Export workspace Theses, Claims, Evidence quotes, and Forecasts to a Markdown briefing.",
    rich_help_panel=PANEL_PORCELAIN,
)(export_command)
app.command(
    name="doctor",
    help="Run system and workspace diagnostics.",
    rich_help_panel=PANEL_PORCELAIN,
)(doctor_command)

app.command(
    name="ingest",
    help="Ingest local source files described by a manifest.",
    rich_help_panel=PANEL_CORE,
)(ingest_command)
app.command(
    name="scan",
    help="Scan inbox for new or modified source materials.",
    rich_help_panel=PANEL_CORE,
)(scan_command)
app.command(
    name="triage",
    help="Triage observations from a scan into research actions.",
    rich_help_panel=PANEL_CORE,
)(triage_command)

app.command(
    name="backup",
    help="Create an atomic consistent backup of the workspace.",
    rich_help_panel=PANEL_OPS,
)(backup_command)
app.command(
    name="restore",
    help="Restore workspace from an atomic backup snapshot into an empty directory.",
    rich_help_panel=PANEL_OPS,
)(restore_command)
app.command(
    name="demo",
    help="Run deterministic end-to-end multi-day semiconductor demo scenario.",
    rich_help_panel=PANEL_OPS,
)(demo_command)
app.command(
    name="verify",
    help="Run full offline engineering acceptance verification pipeline (P1).",
    rich_help_panel=PANEL_OPS,
)(verify_command)

# Run commands
run_app.command(name="create", help="Create a new research run and plan its contract.")(
    run_create_command
)
run_app.command(name="execute", help="Execute a research run using an executor.")(
    run_execute_command
)
run_app.command(
    name="review",
    help="Run 2-phase Blind -> Compare independent review on a waiting run and advance to QA/commit.",
)(run_review_command)
run_app.command(name="status", help="Show detailed lifecycle status and audit records for a run.")(
    run_status_command
)
run_app.command(name="resume", help="Resume a waiting research run.")(run_resume_command)
run_app.command(name="cancel", help="Cancel an in-flight or waiting research run.")(
    run_cancel_command
)


# Relay commands
relay_app.command(
    name="export",
    help="Export research contract, context and permitted materials to a relay directory.",
)(relay_export_command)
relay_app.command(
    name="import",
    help="Import and validate returned research package from a relay directory.",
)(relay_import_command)

# QA commands
qa_app.command(
    name="run", help="Run deterministic 5-stage QA engine on a run's contract and results."
)(qa_run_command)


state_app.command(name="show", help="Show active canonical state objects.")(state_show_command)
state_app.command(
    name="watch-queries", help="Generate deterministic watch queries from current canonical State."
)(state_watch_queries_command)
state_app.command(
    name="watch-plan", help="Compile a deterministic research work plan from current watch queries."
)(state_watch_plan_command)
state_app.command(
    name="industry-graph", help="Show a deterministic graph of current canonical State."
)(state_industry_graph_command)
state_app.command(
    name="domain-playbook", help="Apply a versioned domain checklist to current F2 work items."
)(state_domain_playbook_command)
state_app.command(
    name="anomaly-candidates",
    help="Detect deterministic research candidates from explicit State changes.",
)(state_anomaly_candidates_command)
state_app.command(
    name="branch-proposals",
    help="Compose bounded non-executable research branch proposals.",
)(state_branch_proposals_command)
state_app.command(
    name="hygiene",
    help="Inspect State hygiene and emit bounded non-executable repair proposals.",
)(state_hygiene_command)
state_app.command(
    name="v03-integration",
    help="Run the read-only v0.3 F1-F7 integration snapshot.",
    hidden=True,
)(state_v03_integration_command)
state_app.command(name="history", help="Show revision history of a canonical object.")(
    state_history_command
)
state_app.command(name="retract", help="Retract an object and propagate invalidation.")(
    state_retract_command
)


state_app.command(name="propose")(state_propose_command)
state_app.command(name="commit")(state_commit_command)


state_app.command(
    name="explain", help="Explain the epistemic provenance and counter-evidence of an object."
)(state_explain_command)
state_app.command(
    name="diff", help="Compare two committed Canonical State versions without writes."
)(state_diff_command)

# Report commands
report_app.command(name="build", help="Build Daily Pulse research report for a window.")(
    report_build_command
)
report_app.command(
    name="view", help="View immutable report artifact with dynamic correction alerts."
)(report_view_command)
report_app.command(
    name="html",
    help="Export a read-only single-file offline interactive HTML report.",
)(report_html_command)
report_app.command(
    name="replay",
    help="Export a read-only Storyline & Preregistered Forecast Replay HTML player.",
)(report_replay_command)
report_app.command(
    name="serve",
    help="Start a local loopback-only read-only Web Dashboard server (?mode=ro).",
)(report_serve_command)
report_app.command(
    name="paper-sim",
    help="Run read-only Epistemic Paper Portfolio Sandbox simulation (US$10,000 base).",
)(report_paper_sim_command)


schema_app.command(name="export", help="Export JSON Schemas.")(schema_export_command)
schema_app.command(name="check", help="Verify committed JSON Schemas match current models.")(
    schema_check_command
)


eval_app.command(name="run", help="Run offline evaluation suite against declarative assertions.")(
    eval_run_command
)
eval_app.command(
    name="quality",
    help="Run frozen semantic quality benchmark against G-REAL-03 requirements.",
)(eval_quality_command)
eval_app.command(
    name="baseline",
    help="Run baseline comparative evaluation against vanilla LLM for Gate G-REAL-05.",
)(eval_baseline_command)
eval_app.command(
    name="calibration",
    help="Verify frozen v0.4 calibration inputs and report offline/sample readiness.",
)(eval_calibration_command)

# Failure attribution commands (v0.4 WP3)
failure_app.command(name="record", help="Append an evidence-linked Failure Record.")(
    failure_record_command
)
failure_app.command(name="show", help="Inspect failure records and Run outcome.")(
    failure_show_command
)

# Forecast Ledger commands (v0.4 WP1)
forecast_app.command(name="record", help="Record a scoreable forecast from a JSON request.")(
    forecast_record_command
)
forecast_app.command(
    name="wp0-fomc-once",
    help="Create the single frozen WP0 FOMC forecast using its activated preflight receipt.",
    hidden=True,
)(forecast_wp0_fomc_once_command)
forecast_app.command(
    name="wp0-bea-pce-once",
    help="Create the single prospective WP0 BEA PCE forecast using its exact-package receipt.",
    hidden=True,
)(forecast_wp0_bea_pce_once_command)
forecast_app.command(name="revise", help="Append a superseding forecast revision.")(
    forecast_revise_command
)
forecast_app.command(name="list", help="List current scoreable forecasts.")(forecast_list_command)
forecast_app.command(
    name="unresolved", help="List due forecasts without a resolved outcome label."
)(forecast_unresolved_command)
forecast_app.command(name="history", help="Show the append-only history for one forecast.")(
    forecast_history_command
)
forecast_app.command(
    name="adjudicate", help="Append a versioned outcome label from retained evidence."
)(forecast_adjudicate_command)
forecast_app.command(
    name="label-history", help="Show all immutable outcome labels for a forecast."
)(forecast_label_history_command)
forecast_app.command(name="resolved", help="List current resolved labels used in the denominator.")(
    forecast_resolved_command
)
forecast_app.command(name="mark-due", help="Mark an ended forecast due without assigning a label.")(
    forecast_mark_due_command
)
forecast_app.command(name="void", help="Void a forecast while retaining its history.")(
    forecast_void_command
)


source_app.command(name="add", help="Register a source policy without probing it.")(
    source_add_command
)
source_app.command(name="list", help="List source policies.")(source_list_command)
source_app.command(name="show", help="Show one source policy.")(source_show_command)
source_app.command(name="replace", help="Preview or atomically apply a local source replacement.")(
    source_replace_command
)
source_app.command(name="pause", help="Pause a source policy with CAS.")(source_pause_command)
source_app.command(name="resume", help="Resume a source policy with CAS.")(source_resume_command)
source_app.command(name="probe", help="Probe a fixture or explicitly authorized live source.")(
    source_probe_command
)

# Automation commands (W3)
automation_schedule_app.command(name="add", help="Register a validated automation schedule.")(
    automation_schedule_add_command
)
automation_schedule_app.command(name="list", help="List automation schedules.")(
    automation_schedule_list_command
)
automation_schedule_app.command(name="show", help="Show one automation schedule.")(
    automation_schedule_show_command
)
automation_schedule_app.command(name="pause", help="Pause a schedule with CAS.")(
    automation_schedule_pause_command
)
automation_schedule_app.command(name="resume", help="Resume a schedule with CAS.")(
    automation_schedule_resume_command
)
automation_app.command(name="tick", help="Materialize due windows and queue tasks.")(
    automation_tick_command
)
automation_app.command(name="serve", help="Run the foreground scheduler until stopped.")(
    automation_serve_command
)
automation_app.command(
    name="evidence",
    help="Export observed W8 status without creating windows or network calls.",
    hidden=True,
)(automation_evidence_command)
automation_app.command(name="status", help="Show durable automation status.")(
    automation_status_command
)

# Automation recovery and operations (W5)
automation_incidents_app.command(name="list", help="List durable incidents.")(
    automation_incidents_list_command
)
automation_incidents_app.command(name="ack", help="Acknowledge one incident.")(
    automation_incident_ack_command
)
automation_outbox_app.command(name="list", help="List local notification events.")(
    automation_outbox_list_command
)
automation_outbox_app.command(name="retry", help="Retry local file notifications.")(
    automation_outbox_retry_command
)
automation_app.command(name="metrics", help="Show durable automation metrics.")(
    automation_metrics_command
)
automation_service_app.command(name="render", help="Render a user-service template.")(
    automation_service_render_command
)

if __name__ == "__main__":
    app()
