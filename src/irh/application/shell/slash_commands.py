"""Workspace and research /slash command handlers for the interactive shell."""

from __future__ import annotations

import contextlib
import io
import os
import sys
import threading
import time
import webbrowser
from collections.abc import Callable
from pathlib import Path
from typing import Any

from rich.markup import escape as rich_escape
from rich.panel import Panel
from rich.table import Table

from irh.application.ask_workflow import run_ask_workflow
from irh.application.cli_config import load_effective_cli_config
from irh.application.failure_attribution import FailureAttributionLedger
from irh.application.forecast_adjudication import ForecastAdjudicator
from irh.application.forecast_ledger import ForecastLedger
from irh.application.html_visualizer import (
    build_workspace_visualization_bundle,
    export_workspace_html_report,
)
from irh.application.industry_graph import build_industry_graph
from irh.application.markdown_exporter import export_workspace_markdown_briefing
from irh.application.material_browser import browse_material
from irh.application.paper_sandbox import run_epistemic_paper_simulation
from irh.application.quick_add import quick_add_materials, quick_search_and_ingest
from irh.application.scope_guard import ScopeViolationError
from irh.application.shell.ask_progress import (
    AskRunController,
    _prompt_commit_confirmation,
)
from irh.application.shell.constants import (
    COMMAND_GROUP_BY_ID,
    COMMAND_GROUPS,
    COMMAND_LOOKUP,
    COMMAND_REGISTRY,
    CommandGroup,
)
from irh.application.shell.settings_tui import SettingsTuiMixin
from irh.application.shell.terminal_io import _esc_interrupt_monitor_loop
from irh.application.showcase_suite import (
    export_showcase_portal,
    run_showcase_day1,
    run_showcase_day2,
    run_showcase_day3,
    run_showcase_failure_rca,
    run_showcase_patent_dd,
    switch_workspace_domain,
)
from irh.application.state_authority import StateAuthority
from irh.application.state_version_diff import diff_state_versions
from irh.application.storyline_replay import export_storyline_replay_html
from irh.application.web_studio import StudioHTTPServer, create_studio_http_server
from irh.application.workspace import init_workspace
from irh.application.workspace_status import build_workspace_status
from irh.contracts.failure_attribution import FailureAttributionRequest
from irh.contracts.forecast import ForecastAdjudicationRequest, ForecastRecordRequest
from irh.domain.common import WorkspaceMode
from irh.domain.domain_pack import (
    DomainPackError,
    available_domain_ids,
    load_domain_pack,
    load_workspace_domain_pack,
)
from irh.infrastructure.executors.call_ledger import (
    get_real_call_ledger,
    is_real_execution_opted_in,
)
from irh.infrastructure.executors.capabilities import (
    VERIFIED_CAPABILITIES,
    probe_provider_capability,
)


class SlashCommandsMixin(SettingsTuiMixin):
    """Mixin implementing workspace, state, QA, forecast, and research slash commands."""

    def _render_help_group(self, group: CommandGroup, *, show_aliases: bool = False) -> None:
        self.console.print(f"\n[bold]{group.title(self.lang)}[/bold]")
        grid = Table.grid(padding=(0, 2))
        grid.add_column(style="cyan", no_wrap=True)
        grid.add_column(style="white")
        alias_label = "别名" if self.lang == "zh" else "aliases"
        for spec in COMMAND_REGISTRY:
            if spec.group != group.id:
                continue
            desc = rich_escape(spec.description(self.lang))
            if show_aliases and spec.aliases:
                desc = f"{desc} [dim]({alias_label}: {', '.join(spec.aliases)})[/dim]"
            grid.add_row(f"  {rich_escape(spec.syntax)}", desc)
        self.console.print(grid)

    def _cmd_help(self, args: list[str] | None = None) -> None:
        tokens = [a.strip() for a in (args or []) if a.strip()]
        if not tokens:
            header = (
                "[bold]IRH Interactive TUI Slash Commands · 交互式终端命令 (/help)[/bold]"
                if self.lang == "zh"
                else "[bold]IRH Interactive TUI Slash Commands (/help)[/bold]"
            )
            self.console.print(header)
            for group in COMMAND_GROUPS:
                if not group.secondary:
                    self._render_help_group(group)

            secondary_parts: list[str] = []
            for group in COMMAND_GROUPS:
                if not group.secondary:
                    continue
                cmds = ", ".join(s.name for s in COMMAND_REGISTRY if s.group == group.id)
                secondary_parts.append(f"{group.title(self.lang)} ({group.id}): {cmds}")

            self.console.print()
            if self.lang == "zh":
                self.console.print(f"[dim]更多分组: {' · '.join(secondary_parts)}[/dim]")
                self.console.print(
                    "[dim]提示: /help all 查看全部 6 组，/help <分组|命令> 查看详情与子命令[/dim]"
                )
            else:
                self.console.print(f"[dim]More groups: {' · '.join(secondary_parts)}[/dim]")
                self.console.print(
                    "[dim]Tip: /help all for all 6 groups, /help <group|cmd> for details & subcommands[/dim]"
                )
            return

        raw_topic = tokens[0]
        topic = raw_topic.lower()
        if topic == "all":
            header = (
                "[bold]IRH Interactive TUI Slash Commands · 全部命令 (/help all)[/bold]"
                if self.lang == "zh"
                else "[bold]IRH Interactive TUI Slash Commands (/help all)[/bold]"
            )
            self.console.print(header)
            for group in COMMAND_GROUPS:
                self._render_help_group(group, show_aliases=True)
            self.console.print()
            if self.lang == "zh":
                self.console.print(
                    "[dim]原生 CLI 透传: 可直接输入 /source、/doctor 等组名，或 /cli <subcommand>[/dim]"
                )
            else:
                self.console.print(
                    "[dim]CLI passthrough: run top-level groups (e.g. /source, /doctor) or /cli <subcommand>[/dim]"
                )
            return

        if topic in COMMAND_GROUP_BY_ID:
            self._render_help_group(COMMAND_GROUP_BY_ID[topic], show_aliases=True)
            return

        cmd_key = topic if topic.startswith("/") else f"/{topic}"
        spec = COMMAND_LOOKUP.get(cmd_key)
        if spec is not None:
            group = COMMAND_GROUP_BY_ID[spec.group]
            self.console.print(f"[bold cyan]{rich_escape(spec.syntax)}[/bold cyan]")
            info = Table.grid(padding=(0, 2))
            info.add_column(style="dim", no_wrap=True)
            info.add_column(style="white")
            if self.lang == "zh":
                info.add_row("分组", f"{group.title(self.lang)} ({group.id})")
                info.add_row("别名", ", ".join(spec.aliases) if spec.aliases else "无")
                info.add_row("说明", rich_escape(spec.description(self.lang)))
            else:
                info.add_row("Group", f"{group.title(self.lang)} ({group.id})")
                info.add_row("Aliases", ", ".join(spec.aliases) if spec.aliases else "none")
                info.add_row("Description", rich_escape(spec.description(self.lang)))
            self.console.print(info)
            if spec.arg_options:
                self.console.print(
                    f"\n[bold]{'子命令 / 选项' if self.lang == 'zh' else 'Subcommands / Options'}[/bold]"
                )
                opts_grid = Table.grid(padding=(0, 2))
                opts_grid.add_column(style="cyan", no_wrap=True)
                opts_grid.add_column(style="white")
                for opt in spec.arg_options:
                    opts_grid.add_row(
                        f"  {rich_escape(opt.value)}", rich_escape(opt.description(self.lang))
                    )
                self.console.print(opts_grid)
            return

        group_names = ", ".join(g.id for g in COMMAND_GROUPS)
        escaped_topic = rich_escape(raw_topic)
        if self.lang == "zh":
            self.console.print(
                f"[yellow]未知帮助主题 '{escaped_topic}'。可用分组: {group_names}，或输入 all / 命令名。[/yellow]"
            )
        else:
            self.console.print(
                f"[yellow]Unknown help topic '{escaped_topic}'. Available groups: {group_names}, or 'all' / command name.[/yellow]"
            )

    def _cmd_status(self) -> None:
        ws = self._require_ws()
        if ws is None:
            return
        try:
            ov = build_workspace_status(ws, resolution_source="interactive_shell")
        except Exception as exc:
            self.console.print(f"[red]Status error: {exc}[/red]")
            return

        st = ov["state"]
        mat = ov["materials"]
        runs = ov["runs"]
        fc = ov["forecasts"]
        mod = ov["models"]
        by_kind = st["active_by_kind"]
        val_cnt = st["validity_counts"]

        table = Table(
            title=f"Workspace Status: {ws.name} (State v{st['state_version']})", show_header=True
        )
        table.add_column("Section", style="cyan", no_wrap=True)
        table.add_column("Metrics", style="white")
        table.add_row(
            "Canonical State",
            f"[bold green]v{st['state_version']}[/bold green] ({st['commit_count']} commits) | "
            f"Active: {by_kind.get('THESIS', 0)} Theses, {by_kind.get('CLAIM', 0)} Claims, "
            f"{by_kind.get('EVIDENCE', 0)} Evidences | "
            f"Retracted: {val_cnt.get('RETRACTED', 0)}, Superseded: {val_cnt.get('SUPERSEDED', 0)}",
        )
        table.add_row(
            "Materials & CAS",
            f"{mat['sources']} Sources | {mat['snapshots']} Snapshots | {mat['cas_artifacts']} CAS Artifacts",
        )
        table.add_row(
            "Research Runs",
            f"{runs['total']} Total | [green]{runs['committed']} Committed[/green] | "
            f"[yellow]{runs['waiting_review']} Waiting Review[/yellow] | [red]{runs['rejected']} Rejected[/red]",
        )
        table.add_row(
            "Forecast Ledger",
            f"{fc['total']} Total | {fc['unresolved']} Unresolved | {fc['resolved']} Resolved",
        )
        table.add_row(
            "Model Roles",
            f"Executor: [green]{mod['executor']['provider']}:{mod['executor']['model']}[/green] | "
            f"Reviewer: [magenta]{mod['reviewer']['provider']}:{mod['reviewer']['model']}[/magenta]",
        )
        self.console.print(table)

    def _cmd_state(self, args: list[str]) -> None:
        ws = self._require_ws()
        if ws is None:
            return
        as_of: int | None = None
        if args:
            try:
                as_of = int(args[0].lstrip("vV"))
            except ValueError:
                self.console.print(
                    f"[red]Invalid state version '{args[0]}'. Expected integer.[/red]"
                )
                return

        auth = StateAuthority(ws)
        try:
            revs = auth.get_current_state(as_of_version=as_of)
        except Exception as exc:
            self.console.print(f"[red]State query failed: {exc}[/red]")
            return
        finally:
            auth.close()

        ver_label = f"v{as_of}" if as_of is not None else f"v{self.current_state_version()}"
        table = Table(title=f"Canonical State {ver_label} ({len(revs)} objects)", show_header=True)
        table.add_column("Object ID", style="cyan", no_wrap=True)
        table.add_column("Rev", justify="right")
        table.add_column("Kind", style="magenta")
        table.add_column("Validity")
        table.add_column("Confidence")
        table.add_column("Statement / Summary")

        for r in revs:
            summary = str(
                r.payload.get("statement")
                or r.payload.get("extracted_text")
                or r.payload.get("quote")
                or r.payload.get("raw_text")
                or ""
            )[:72]
            v_str = r.validity.value
            v_col = "green" if v_str == "active" else "yellow" if v_str == "needs_review" else "red"
            table.add_row(
                r.object_id,
                f"r{r.revision}",
                r.kind.value,
                f"[{v_col}]{v_str}[/{v_col}]",
                r.confidence.value,
                summary,
            )
        self.console.print(table)

    def _cmd_explain(self, args: list[str]) -> None:
        ws = self._require_ws()
        if ws is None:
            return
        if not args:
            self.console.print("[yellow]Usage: /explain <object_id>[/yellow]")
            return
        object_id = args[0]
        auth = StateAuthority(ws)
        try:
            node = auth.explain_object(object_id=object_id)
        except Exception as exc:
            self.console.print(f"[red]Explain failed: {exc}[/red]")
            return
        finally:
            auth.close()

        v_str = node.validity.value
        v_col = "green" if v_str == "active" else "yellow" if v_str == "needs_review" else "red"
        lines = [
            f"[bold cyan]Object:[/bold cyan] [bold]{rich_escape(node.object_id)}[/bold] (r{node.revision}, {node.kind.value}, [{v_col}]{v_str}[/{v_col}], confidence={node.confidence.value})",
            f"[bold cyan]Summary:[/bold cyan] {rich_escape(node.summary)}",
            f"[bold cyan]Commit:[/bold cyan]  {node.commit_id or 'N/A'} (State v{node.state_version}, Run={node.run_id or 'direct'})",
        ]
        if node.retraction_reason:
            lines.append(
                f"[bold red]Retraction Notice:[/bold red] {rich_escape(node.retraction_reason)}"
            )
        if node.supporting_links:
            lines.append("[bold green]Supporting Links:[/bold green]")
            for sl in node.supporting_links:
                lines.append(
                    f"  • \\[{sl.relation.value}] -> {rich_escape(sl.target_id)} "
                    f"(r{sl.target_revision}, {sl.target_validity.value}): "
                    f"{rich_escape((sl.target_summary or sl.rationale)[:75])}"
                )
        if node.counter_links:
            lines.append("[bold red]Contradicting / Retracting Sources:[/bold red]")
            for cl in node.counter_links:
                lines.append(
                    f"  • \\[{cl.relation.value}] <- {rich_escape(cl.target_id)} "
                    f"(r{cl.target_revision}, {cl.target_validity.value}): "
                    f"{rich_escape((cl.target_summary or cl.rationale)[:75])}"
                )
        if node.evidence_chain:
            lines.append("[bold magenta]Evidence Quotes:[/bold magenta]")
            for ev in node.evidence_chain:
                lines.append(
                    f'  • {rich_escape(ev.evidence_id)} ({rich_escape(ev.locator)}): "{rich_escape(ev.extracted_text[:80])}"'
                )
        self.console.print(
            Panel(
                "\n".join(lines),
                title=f"Epistemic Provenance: {node.object_id}",
                border_style="cyan",
            )
        )

    def _cmd_diff(self, args: list[str]) -> None:
        ws = self._require_ws()
        if ws is None:
            return
        cur_v = self.current_state_version() or 0
        if len(args) >= 2:
            try:
                from_v = int(args[0].lstrip("vV"))
                to_v = int(args[1].lstrip("vV"))
            except ValueError:
                self.console.print("[red]Usage: /diff [from_version] [to_version][/red]")
                return
        elif len(args) == 1:
            try:
                from_v = int(args[0].lstrip("vV"))
                to_v = cur_v
            except ValueError:
                self.console.print("[red]Usage: /diff [from_version] [to_version][/red]")
                return
        else:
            from_v = max(0, cur_v - 1)
            to_v = cur_v

        try:
            diff_res = diff_state_versions(ws, from_version=from_v, to_version=to_v)
        except Exception as exc:
            self.console.print(f"[red]State diff error: {exc}[/red]")
            return

        sm = diff_res["summary"]
        self.console.print(
            f"[bold cyan]State Diff v{from_v} -> v{to_v}:[/bold cyan] "
            f"[green]+{sm['added_count']} added[/green], "
            f"[yellow]~{sm['updated_count']} updated[/yellow], "
            f"[red]-{sm['retracted_count']} retracted[/red], "
            f"{sm['superseded_count']} superseded, {sm['unchanged_count']} unchanged"
        )
        if diff_res["object_changes"]:
            table = Table(show_header=True)
            table.add_column("Object ID", style="cyan")
            table.add_column("Kind", style="magenta")
            table.add_column("Change")
            table.add_column("Rev")
            table.add_column("Validity")
            table.add_column("Summary")
            for item in diff_res["object_changes"]:
                old_r = f"r{item['from']['revision']}" if item["from"] else "none"
                new_r = f"r{item['to']['revision']}"
                table.add_row(
                    item["object_id"],
                    item["kind"],
                    item["primary_change"],
                    f"{old_r}->{new_r}",
                    item["to"]["validity"],
                    str(item["to"]["summary"])[:65],
                )
            self.console.print(table)

    def _cmd_materials(self, args: list[str]) -> None:
        ws = self._require_ws()
        if ws is None:
            return
        try:
            if args:
                q = " ".join(args)
                res = browse_material(ws, "search", query=q)
                title = f"Material Search '{q}' ({res['total']} matches)"
            else:
                res = browse_material(ws, "list")
                title = f"Saved Source Snapshots ({res['total']} total)"
        except Exception as exc:
            self.console.print(f"[red]Materials error: {exc}[/red]")
            return

        table = Table(title=title, show_header=True)
        table.add_column("Snapshot ID", style="magenta")
        table.add_column("Identity Key", style="cyan")
        table.add_column("Rev", justify="right")
        table.add_column("Published", style="green")
        table.add_column("Preview / Excerpt")
        for item in res.get("items", []):
            preview = str(
                item.get("snippet")
                or item.get("title")
                or item.get("body")
                or item.get("canonical_locator")
                or ""
            ).replace("\n", " ")[:68]
            table.add_row(
                str(item.get("snapshot_id", ""))[:18],
                str(item.get("identity_key", "")),
                f"r{item.get('revision_number', 1)}",
                str(item.get("published_at", ""))[:10],
                preview,
            )
        self.console.print(table)

    def _cmd_add(self, args: list[str]) -> None:
        ws = self._require_ws()
        if ws is None:
            return
        if not args:
            self.console.print("[yellow]Usage: /add <file_or_dir_or_url> [publisher][/yellow]")
            return
        target_arg: str = args[0]
        publisher = args[1] if len(args) > 1 else "Interactive Session Inbox"
        try:
            res = quick_add_materials(ws, target_arg, publisher=publisher)
        except Exception as exc:
            self.console.print(f"[red]Add failed: {exc}[/red]")
            return
        self.console.print(
            f"[bold green]✔ Added {res.successful_sources}/{res.total_files} material(s)[/bold green] "
            f"({res.total_observations} observations extracted)."
        )

    def _cmd_search(self, args: list[str]) -> None:
        ws = self._require_ws()
        if ws is None:
            return
        query = " ".join(args).strip()
        if not query:
            self.console.print("[yellow]Usage: /search <keywords or question>[/yellow]")
            return
        self.console.print(
            f"[cyan]🔎 Autonomous search & research for:[/cyan] [bold]{rich_escape(query)}[/bold] "
            "[dim](Press Esc to cancel)[/dim] ..."
        )
        cancel_event = threading.Event()
        stop_esc = threading.Event()
        cancel_cbs: list[Callable[[], Any]] = []
        esc_t: threading.Thread | None = None
        if sys.stdin.isatty():
            esc_t = threading.Thread(
                target=_esc_interrupt_monitor_loop,
                args=(cancel_event, stop_esc, cancel_cbs, self._input_byte_buffer),
                daemon=True,
            )
            esc_t.start()
        from irh.infrastructure.executors.subscribed import set_live_progress_callback

        set_live_progress_callback(
            lambda ln: self.console.print(f"    [dim]↳ {rich_escape(ln)}[/dim]")
        )
        try:
            res = quick_search_and_ingest(
                ws,
                query,
                max_results=5,
                register_cancel=cancel_cbs.append,
                cancel_event=cancel_event,
            )
        except ScopeViolationError as exc:
            rules = ", ".join(exc.result.matched_rules) or "policy"
            msg = (
                f"[bold red]✘ 已拦截越界/注入检索请求 ({exc.result.verdict.value} | {rules}):[/bold red] "
                f"{rich_escape(exc.result.reason)}"
                if self.lang == "zh"
                else f"[bold red]✘ Search rejected by ScopeGuard ({exc.result.verdict.value} | {rules}):[/bold red] "
                f"{rich_escape(exc.result.reason)}"
            )
            self.console.print(msg)
            return
        except Exception as exc:
            if "INTERRUPTED_BY_ESC" in str(exc) or cancel_event.is_set():
                self.console.print("[bold yellow]⚠ Search cancelled by Esc.[/bold yellow]")
            else:
                self.console.print(f"[red]✘ Web search failed: {exc}[/red]")
            return
        finally:
            set_live_progress_callback(None)
            stop_esc.set()
            if esc_t is not None:
                esc_t.join(timeout=0.2)
        self.console.print(
            f"[bold green]✔ Retrieved {res.total_files} news item(s) and ingested into workspace[/bold green] "
            f"({res.total_observations} observations extracted)."
        )

    def _cmd_ask(self, args: list[str]) -> None:
        ws = self._require_ws()
        if ws is None:
            return
        if not args:
            self.console.print(
                "[yellow]Usage: /ask <question> [--search] [--fixture <pkg.json>] [--review-fixture <rev.json>][/yellow]"
            )
            return

        fixture: Path | None = None
        review_fixture: Path | None = None
        force_search = False
        q_parts: list[str] = []
        idx = 0
        while idx < len(args):
            tok = args[idx]
            if tok in ("--fixture", "-f") and idx + 1 < len(args):
                fixture = Path(args[idx + 1])
                idx += 2
            elif tok == "--review-fixture" and idx + 1 < len(args):
                review_fixture = Path(args[idx + 1])
                idx += 2
            elif tok in ("--search", "-s"):
                force_search = True
                idx += 1
            else:
                q_parts.append(tok)
                idx += 1

        question = " ".join(q_parts).strip()
        if not question:
            self.console.print("[yellow]Please provide a non-empty research question.[/yellow]")
            return

        cfg = load_effective_cli_config(workspace_path=ws)
        cancel_event = threading.Event()
        active_cancel_callbacks: list[Callable[[], Any]] = []

        def register_cancel(cb: Callable[[], Any]) -> None:
            active_cancel_callbacks.append(cb)

        ctrl = AskRunController(
            console=(
                self._live_console
                if (getattr(self, "_in_alt_screen", False) and self._live_console is not None)
                else self.console
            ),
            workspace_path=ws,
            question=question,
            executor_label=f"{cfg.executor.provider}:{cfg.executor.model}",
            reviewer_label=f"{cfg.reviewer.provider}:{cfg.reviewer.model}",
            lang=self.lang,
            cancel_event=cancel_event,
            cancel_callbacks=active_cancel_callbacks,
            input_byte_buffer=self._input_byte_buffer,
        )

        def confirm_commit_cb(contract: Any, package: Any, compare_res: Any) -> bool:
            if not self.confirm_commit_enabled:
                return True
            ctrl.pause_for_confirm()
            p_claims = getattr(package, "proposed_claims", []) or []
            p_theses = getattr(package, "proposed_theses", []) or []
            preview_lines: list[str] = []
            for idx_c, c in enumerate(p_claims[:5], start=1):
                preview_lines.append(
                    f"[cyan]Claim #{idx_c}[/cyan] ({c.claim_id}, {c.confidence.value}): {rich_escape(c.statement[:120])}"
                )
            for idx_t, t in enumerate(p_theses[:3], start=1):
                preview_lines.append(
                    f"[magenta]Thesis #{idx_t}[/magenta] ({t.thesis_id}, {t.confidence.value}): {rich_escape(t.title[:120])}"
                )
            if not preview_lines:
                preview_lines.append("[dim](No new claims or theses proposed)[/dim]")
            title_str = (
                f"[bold yellow]StateDiff 入库前预览确认 (Base v{contract.base_state_version} -> v{contract.base_state_version + 1})[/bold yellow]"
                if self.lang == "zh"
                else f"[bold yellow]StateDiff Commit Preview (Base v{contract.base_state_version} -> v{contract.base_state_version + 1})[/bold yellow]"
            )
            self.console.print(
                Panel("\n".join(preview_lines), title=title_str, border_style="yellow")
            )
            self.flush_altscreen_viewport(reserve_bottom_lines=4)
            prompt_msg = (
                "是否确认将上述结论写入 Canonical State? [Y/n]: "
                if self.lang == "zh"
                else "Commit this StateDiff to Canonical State? [Y/n]: "
            )
            confirmed = _prompt_commit_confirmation(prompt_msg)
            if confirmed:
                ctrl.resume_after_confirm()
            return confirmed

        def _print_log_hint(*, force: bool) -> None:
            if ctrl.log_path is None:
                return
            cnt = ctrl.state.activity_count
            if not force and cnt <= 0:
                return
            try:
                rel_log = str(ctrl.log_path.relative_to(ws))
            except ValueError:
                rel_log = str(ctrl.log_path)
            if self.lang == "zh":
                self.console.print(f"  [dim]日志: {rich_escape(rel_log)} ({cnt} 条过程记录)[/dim]")
            else:
                self.console.print(
                    f"  [dim]Log: {rich_escape(rel_log)} ({cnt} progress line(s))[/dim]"
                )

        t0 = time.monotonic()
        res: Any = None
        cancel_kind: str | None = None
        error_exc: Exception | None = None

        self.flush_altscreen_viewport(reserve_bottom_lines=10)
        with ctrl:
            try:
                res = run_ask_workflow(
                    workspace_path=ws,
                    question=question,
                    fixture=fixture,
                    review_fixture=review_fixture,
                    auto_search=True
                    if force_search
                    else (None if cfg.tui.auto_search_when_empty else False),
                    on_stage=ctrl.on_stage,
                    register_cancel=register_cancel,
                    cancel_event=cancel_event,
                    confirm_commit=confirm_commit_cb if self.confirm_commit_enabled else None,
                )
            except KeyboardInterrupt:
                ctrl.trigger_cancel()
                cancel_kind = "ctrl_c"
                ctrl.finish(ok=False, summary="Interrupted by Ctrl+C")
            except Exception as exc:
                if "INTERRUPTED_BY_ESC" in str(exc) or cancel_event.is_set():
                    cancel_kind = "esc"
                    ctrl.state.mark_cancelling()
                    ctrl.finish(ok=False, summary="Cancelled by Esc")
                else:
                    error_exc = exc
                    ctrl.finish(ok=False, summary=f"Error: {exc}")
            else:
                ctrl.finish(
                    ok=res.resolution in ("COMMITTED", "DEFERRED_BY_USER", "WAITING", "DEFERRED"),
                    summary=f"run_id={res.run_id} resolution={res.resolution}",
                )

        if cancel_kind == "ctrl_c":
            msg = (
                "[bold yellow]⚠ 已通过 Ctrl+C 中断当前研究流水线（未改写 Canonical State）。[/bold yellow]"
                if self.lang == "zh"
                else "[bold yellow]⚠ Research pipeline interrupted by Ctrl+C (Canonical State unchanged).[/bold yellow]"
            )
            self.console.print(msg)
            _print_log_hint(force=True)
            return
        if cancel_kind == "esc":
            msg = (
                "[bold yellow]⚠ 已按 Esc 中断当前研究流水线（未改写 Canonical State）。[/bold yellow]"
                if self.lang == "zh"
                else "[bold yellow]⚠ Research pipeline cancelled by Esc (Canonical State unchanged).[/bold yellow]"
            )
            self.console.print(msg)
            _print_log_hint(force=True)
            return
        if error_exc is not None:
            if isinstance(error_exc, ScopeViolationError):
                rules = ", ".join(error_exc.result.matched_rules) or "policy"
                msg = (
                    f"[bold red]✘ 已拦截越界/注入提问 ({error_exc.result.verdict.value} | {rules}):[/bold red] "
                    f"{rich_escape(error_exc.result.reason)}"
                    if self.lang == "zh"
                    else f"[bold red]✘ Inquiry rejected by ScopeGuard ({error_exc.result.verdict.value} | {rules}):[/bold red] "
                    f"{rich_escape(error_exc.result.reason)}"
                )
                self.console.print(msg)
                _print_log_hint(force=True)
                return
            self.console.print(
                f"[bold red]✘ Research pipeline halted:[/bold red] {rich_escape(str(error_exc))}"
            )
            _print_log_hint(force=True)
            return

        elapsed = time.monotonic() - t0
        if "0_AUTO_WEB_SEARCH_INGESTED" in res.steps_completed:
            q_used = ", ".join(res.search_queries_used) if res.search_queries_used else question
            if self.lang == "zh":
                self.console.print(
                    f"  [green]✔ [0/5 AI 联网检索][/green] 搜索词: [italic]{rich_escape(q_used)}[/italic]"
                )
            else:
                self.console.print(
                    f"  [green]✔ [0/5 Agent Search][/green] Queries: [italic]{rich_escape(q_used)}[/italic]"
                )

        verdict_raw = res.review_verdict
        verdict_str = rich_escape(str(verdict_raw)) if verdict_raw else "N/A"
        reviewer_str = rich_escape(str(res.reviewer_identity or "fixture"))
        if verdict_raw in ("PASS", "APPROVE"):
            step3_line = f"  [green]✔ [3/5 Reviewer][/green]  {reviewer_str} -> Verdict: [green]{verdict_str}[/green]"
        elif not verdict_raw:
            step3_line = f"  [dim]• [3/5 Reviewer][/dim]  {reviewer_str} -> Verdict: [dim]N/A[/dim]"
        else:
            step3_line = f"  [yellow]⚠ [3/5 Reviewer][/yellow]  {reviewer_str} -> Verdict: [bold red]{verdict_str}[/bold red]"

        res_str = rich_escape(str(res.resolution))
        if res.resolution == "COMMITTED":
            step5_label = "[bold green]★ [5/5 Commit][/bold green]"
            ver_style = "bold green"
        elif res.resolution in ("DEFERRED_BY_USER", "WAITING", "DEFERRED"):
            step5_label = "[bold yellow]⏸ [5/5 Deferred][/bold yellow]"
            ver_style = "bold yellow"
        else:
            step5_label = "[bold red]✖ [5/5 Blocked][/bold red]"
            ver_style = "bold red"

        self.console.print(
            f"  [green]✔ [1/5 Contract][/green]  Locked {res.permitted_snapshots_count} permitted snapshot(s) (Base State v{res.base_state_version})\n"
            f"  [green]✔ [2/5 Executor][/green]  {rich_escape(str(res.executor_identity))} -> {res.proposed_claims_count} Claim(s), {res.proposed_theses_count} Thesis/Theses\n"
            f"{step3_line}\n"
            f"  [green]✔ [4/5 QA Gate][/green]   5-Stage deterministic verification completed ({elapsed:.1f}s)\n"
            f"  {step5_label}    Disposition: [bold]{res_str}[/bold] "
            f"(State v{res.base_state_version} -> [{ver_style}]v{res.resulting_state_version}[/{ver_style}], Run={rich_escape(str(res.run_id))})"
        )
        steps = list(getattr(res, "steps_completed", None) or [])
        hop2_queries = list(getattr(res, "second_hop_queries_used", None) or [])
        hop2_ingested = int(getattr(res, "second_hop_ingested_sources", 0) or 0)
        hop2_run_id = getattr(res, "second_hop_run_id", None)
        if hop2_queries or any(s.startswith(("6_SECOND_HOP", "7_SECOND_HOP")) for s in steps):
            q_label = rich_escape(", ".join(hop2_queries) or "N/A")
            if "7_SECOND_HOP_COMMITTED" in steps:
                msg = (
                    f"  [bold green]✔ [6-7/7 二跳深研闭环][/bold green] 补采 {hop2_ingested} 篇新信源并自动二次综合入库 (Run={rich_escape(str(hop2_run_id))})"
                    if self.lang == "zh"
                    else f"  [bold green]✔ [6-7/7 Second-Hop Loop][/bold green] Ingested {hop2_ingested} source(s) & synthesized/committed (Run={rich_escape(str(hop2_run_id))})"
                )
            elif "7_SECOND_HOP_DEFERRED" in steps:
                msg = (
                    f"  [yellow]⏸ [6-7/7 二跳深研闭环][/yellow] 已二次综合但用户推迟入库 (Run={rich_escape(str(hop2_run_id))})"
                    if self.lang == "zh"
                    else f"  [yellow]⏸ [6-7/7 Second-Hop Loop][/yellow] Synthesized, commit deferred (Run={rich_escape(str(hop2_run_id))})"
                )
            elif "7_SECOND_HOP_REJECTED" in steps:
                msg = (
                    f"  [yellow]⚠ [6-7/7 二跳深研闭环][/yellow] 二跳综合未通过 QA/复核 (Run={rich_escape(str(hop2_run_id))})，保留首跳状态"
                    if self.lang == "zh"
                    else f"  [yellow]⚠ [6-7/7 Second-Hop Loop][/yellow] 2nd-hop synthesis rejected (Run={rich_escape(str(hop2_run_id))}); 1st-hop state preserved"
                )
            elif "6_SECOND_HOP_SYNTHESIS_QUOTA_EXHAUSTED" in steps:
                msg = (
                    f"  [yellow]⏸ [6-7/7 二跳深研闭环][/yellow] 已补采 {hop2_ingested} 篇（{q_label}），配额不足跳过二次综合"
                    if self.lang == "zh"
                    else f"  [yellow]⏸ [6-7/7 Second-Hop Loop][/yellow] Ingested {hop2_ingested} ({q_label}); skipped 2nd-hop synthesis (quota exhausted)"
                )
            elif "6_SECOND_HOP_QUOTA_EXHAUSTED" in steps:
                msg = (
                    "  [yellow]⏸ [6/7 二跳补采][/yellow] 剩余调用额度不足，已跳过"
                    if self.lang == "zh"
                    else "  [yellow]⏸ [6/7 Second-Hop][/yellow] Skipped (call quota exhausted)"
                )
            elif "6_SECOND_HOP_NO_NEW_SOURCES" in steps:
                msg = (
                    f"  [dim]• [6/7 二跳补采][/dim] 检索（{q_label}）未新增信源，跳过二次综合"
                    if self.lang == "zh"
                    else f"  [dim]• [6/7 Second-Hop][/dim] Search ({q_label}) ingested 0 new sources; skipped synthesis"
                )
            else:
                msg = (
                    f"  [cyan]• [6/7 二跳补采][/cyan] 已补采 {hop2_ingested} 篇（{q_label}），待后续综合"
                    if self.lang == "zh"
                    else f"  [cyan]• [6/7 Second-Hop][/cyan] Ingested {hop2_ingested} ({q_label}); synthesis pending"
                )
            self.console.print(msg)
        _print_log_hint(force=False)
        self._render_ask_result_card(res)

    def _render_ask_result_card(self, res: Any) -> None:
        """Render a rich summary card of newly committed Claims, Theses, and Citations."""
        claims = getattr(res, "proposed_claims", None) or []
        theses = getattr(res, "proposed_theses", None) or []
        if not claims and not theses:
            return

        lines: list[str] = []
        if theses:
            header_t = (
                "[bold magenta]◆ 核心研究观点 (Proposed Theses):[/bold magenta]"
                if self.lang == "zh"
                else "[bold magenta]◆ Proposed Theses:[/bold magenta]"
            )
            lines.append(header_t)
            for t in theses[:4]:
                tid = t.get("thesis_id", "")
                conf = t.get("confidence", "")
                title = t.get("title", "")
                summary = t.get("statement") or t.get("summary") or ""
                falsifiers = t.get("falsifiers") or []
                lines.append(
                    f"  • [bold magenta]{rich_escape(str(tid))}[/bold magenta] "
                    f"([yellow]{rich_escape(str(conf))}[/yellow]): [bold]{rich_escape(str(title))}[/bold]"
                )
                if summary:
                    lines.append(f"    [dim]{rich_escape(str(summary)[:180])}[/dim]")
                if falsifiers:
                    f_lbl = "证伪条件/风险监测" if self.lang == "zh" else "Falsifiers"
                    lines.append(
                        f"    [cyan]{f_lbl}:[/cyan] {rich_escape('; '.join(str(x) for x in falsifiers[:2]))}"
                    )

        if claims:
            if lines:
                lines.append("")
            header_c = (
                "[bold cyan]◇ 证据支撑结论与原文引文 (Claims & Verbatim Citations):[/bold cyan]"
                if self.lang == "zh"
                else "[bold cyan]◇ Claims & Verbatim Citations:[/bold cyan]"
            )
            lines.append(header_c)
            for c in claims[:6]:
                cid = c.get("claim_id", "")
                conf = c.get("confidence", "")
                stmt = c.get("statement", "")
                cits = c.get("citations") or []
                lines.append(
                    f"  • [bold cyan]{rich_escape(str(cid))}[/bold cyan] "
                    f"([green]{rich_escape(str(conf))}[/green]): {rich_escape(str(stmt))}"
                )
                for cit in cits[:1]:
                    snap_id = cit.get("snapshot_id", "")
                    quote = str(cit.get("quote", "")).strip()
                    if quote:
                        short_q = quote[:110] + ("..." if len(quote) > 110 else "")
                        lines.append(
                            f'    [dim]↳ [{rich_escape(str(snap_id))}] "{rich_escape(short_q)}"[/dim]'
                        )

        first_id = (
            (theses[0].get("thesis_id") if theses else None)
            or (claims[0].get("claim_id") if claims else None)
            or "<object_id>"
        )
        lines.append("")
        if self.lang == "zh":
            lines.append(
                f"[dim]💡 下一步快捷操作: 输入 [bold]/explain {first_id}[/bold] 查看证据溯源链 | "
                f"[bold]/diff[/bold] 查看版本差异 | [bold]/export html[/bold] 导出交互报告[/dim]"
            )
            card_title = f"[bold green]研究结论摘要卡片 (State v{res.base_state_version} → v{res.resulting_state_version})[/bold green]"
        else:
            lines.append(
                f"[dim]💡 Next: [bold]/explain {first_id}[/bold] for provenance | "
                f"[bold]/diff[/bold] for version changes | [bold]/export html[/bold] for HTML report[/dim]"
            )
            card_title = f"[bold green]Research Findings Summary Card (State v{res.base_state_version} → v{res.resulting_state_version})[/bold green]"
        self.console.print(Panel("\n".join(lines), title=card_title, border_style="green"))

    def _cmd_review(self, args: list[str]) -> None:
        ws = self._require_ws()
        if ws is None:
            return
        if not args:
            self.console.print("[yellow]Usage: /review <run_id> [--review-fixture <path>][/yellow]")
            return
        run_id = args[0]
        review_fixture: Path | None = None
        if len(args) >= 3 and args[1] == "--review-fixture":
            review_fixture = Path(args[2])
        from irh.application.ask_workflow import review_and_advance_run

        try:
            outcome = review_and_advance_run(
                workspace_path=ws,
                run_id=run_id,
                review_fixture=review_fixture,
                offline_fixture_review=(review_fixture is not None),
            )
        except Exception as exc:
            self.console.print(f"[red]✘ Review failed: {exc}[/red]")
            return
        self.console.print(
            f"[bold green]✔ Review completed for '{outcome.run_id}':[/bold green] "
            f"Verdict={outcome.review_verdict} | Disposition={outcome.commit_disposition} | "
            f"State=v{outcome.checkpoint_version}"
        )

    def _cmd_live(self, args: list[str]) -> None:
        sub = args[0].lower() if args else "status"
        if sub == "on":
            max_calls = 12
            if len(args) > 1:
                try:
                    max_calls = max(1, int(args[1]))
                except ValueError:
                    self.console.print(
                        f"[red]Invalid max_calls '{args[1]}'; expected positive integer.[/red]"
                    )
                    return
            os.environ["IRH_REAL_EXECUTION"] = "1"
            ledger = get_real_call_ledger(workspace_path=self.workspace_path, max_calls=max_calls)
            self.console.print(
                f"[bold green]✔ Enabled LIVE provider execution (IRH_REAL_EXECUTION=1)[/bold green] "
                f"| Session Call Budget: [cyan]{ledger.remaining_calls}/{ledger.max_calls} remaining[/cyan]"
            )
        elif sub == "off":
            os.environ.pop("IRH_REAL_EXECUTION", None)
            self.console.print(
                "[bold yellow]✔ Disabled LIVE provider execution (returned to OFFLINE_SAFE mode)[/bold yellow]"
            )
        else:
            opted = is_real_execution_opted_in()
            ledger = get_real_call_ledger(workspace_path=self.workspace_path)
            badge = (
                "[bold green]LIVE (IRH_REAL_EXECUTION=1)[/bold green]"
                if opted
                else "[yellow]OFFLINE_SAFE (IRH_REAL_EXECUTION unset)[/yellow]"
            )
            self.console.print(
                f"Gate Mode: {badge} | Call Budget: [cyan]{ledger.calls_count}/{ledger.max_calls} used "
                f"({ledger.remaining_calls} remaining)[/cyan]\n"
                f"[dim]Usage: /live on [max_calls]  |  /live off[/dim]"
            )

    def _cmd_budget(self) -> None:
        ledger = get_real_call_ledger(workspace_path=self.workspace_path)
        data = ledger.to_dict()
        self.console.print(
            f"[bold cyan]RealCallLedger Quota:[/bold cyan] "
            f"Used [bold]{data['total_calls_made']}[/bold] / Max [bold]{data['max_calls']}[/bold] "
            f"([green]{data['remaining_calls']} remaining[/green]) | "
            f"Live Gate: {'[green]ON[/green]' if is_real_execution_opted_in() else '[yellow]OFF[/yellow]'}"
        )
        entries = data.get("entries", [])
        if entries:
            table = Table(title=f"Call Ledger Entries ({len(entries)})", show_header=True)
            table.add_column("Call ID", style="cyan")
            table.add_column("Phase", style="magenta")
            table.add_column("Provider:Model", style="green")
            table.add_column("Status")
            table.add_column("Duration (s)", justify="right")
            table.add_column("Parse Status")
            for e in entries:
                dur = (
                    f"{e['duration_seconds']:.2f}" if e.get("duration_seconds") is not None else "-"
                )
                table.add_row(
                    str(e.get("call_id", ""))[:12],
                    str(e.get("phase", "")),
                    f"{e.get('provider')}:{e.get('model')}",
                    str(e.get("status", "")),
                    dur,
                    str(e.get("parse_status") or "-"),
                )
            self.console.print(table)

    def _cmd_export(self, args: list[str]) -> None:
        ws = self._require_ws()
        if ws is None:
            return
        if args and args[0] == "--stdout":
            try:
                res = export_workspace_markdown_briefing(ws, out_path=None)
            except Exception as exc:
                self.console.print(f"[red]Export failed: {exc}[/red]")
                return
            self.console.print(res["markdown"], markup=False, highlight=False)
            return
        target_out = (
            Path(args[0]).expanduser().resolve() if args else (ws.parent / f"{ws.name}_briefing.md")
        )
        try:
            res = export_workspace_markdown_briefing(ws, out_path=target_out)
        except Exception as exc:
            self.console.print(f"[red]Export failed: {exc}[/red]")
            return
        self.console.print(
            f"[bold green]✔ Exported Markdown Research Briefing[/bold green] "
            f"(State v{res['state_version']}, {res['byte_size']} bytes) -> [cyan]{res['output_path']}[/cyan]"
        )

    def _cmd_probe(self) -> None:
        table = Table(title="Provider CLI Live Capability Probe (Zero LLM Call)", show_header=True)
        table.add_column("Provider", style="cyan")
        table.add_column("Installed")
        table.add_column("Version")
        table.add_column("Auth Status")
        table.add_column("Default Model", style="green")
        for prov in VERIFIED_CAPABILITIES:
            rep = probe_provider_capability(
                prov, check_auth=True, workspace_path=self.workspace_path
            )
            inst = "[green]YES[/green]" if rep.installed else "[red]NO[/red]"
            auth = (
                f"[green]{rep.auth_status}[/green]"
                if rep.auth_status == "CONFIGURED"
                else f"[yellow]{rep.auth_status}[/yellow]"
            )
            table.add_row(prov, inst, str(rep.detected_version or "-"), auth, rep.default_model)
        self.console.print(table)

    def _stop_studio_server(self) -> None:
        srv = getattr(self, "_studio_server", None)
        if srv is not None:
            try:
                srv.close_studio()
            except Exception:
                pass
        self._studio_server: StudioHTTPServer | None = None
        self._studio_thread: threading.Thread | None = None
        self._studio_url: str | None = None
        self._studio_workspace: Path | None = None

    def _cmd_ui(self, args: list[str]) -> None:
        mode = args[0].lower() if args else "html"
        ws = self.workspace_path
        if mode == "studio":
            ws_checked = self._require_ws()
            if ws_checked is None:
                return
            resolved_ws = ws_checked.resolve()
            if (
                getattr(self, "_studio_server", None) is not None
                and getattr(self, "_studio_workspace", None) == resolved_ws
                and getattr(self, "_studio_url", None)
            ):
                url = str(self._studio_url)
            else:
                self._stop_studio_server()
                try:
                    server = create_studio_http_server(resolved_ws, host="127.0.0.1", port=0)
                except Exception as exc:
                    self.console.print(f"[red]Studio server failed: {exc}[/red]")
                    return
                raw_host, bound_port = server.server_address[:2]
                bound_host = (
                    raw_host.decode("utf-8") if isinstance(raw_host, bytes) else str(raw_host)
                )
                url = f"http://{bound_host}:{bound_port}/"
                thread = threading.Thread(
                    target=server.serve_forever,
                    name="irh-studio-server",
                    daemon=True,
                )
                thread.start()
                self._studio_server = server
                self._studio_thread = thread
                self._studio_url = url
                self._studio_workspace = resolved_ws
            try:
                with (
                    contextlib.redirect_stdout(io.StringIO()),
                    contextlib.redirect_stderr(io.StringIO()),
                ):
                    webbrowser.open(url)
            except Exception:
                pass
            self.console.print(
                f"[bold green]✔ Studio WebUI running:[/bold green] [cyan]{url}[/cyan]"
            )
            return

        if mode == "html" and ws is None:
            self._require_ws()
            return
        base_dir = ws.parent if ws is not None else Path.cwd()
        base_dir.mkdir(parents=True, exist_ok=True)
        try:
            if mode == "html":
                assert ws is not None
                out_path = base_dir / "irh_workspace_report.html"
                export_workspace_html_report(workspace=ws, out_path=out_path)
            elif mode == "replay":
                out_path = base_dir / "irh_storyline_replay.html"
                export_storyline_replay_html(out_path=out_path, demo_workspace=ws)
            elif mode == "paper-sim":
                out_path = base_dir / "irh_paper_sim_report.html"
                run_epistemic_paper_simulation(workspace=ws, out_path=out_path)
            else:
                self.console.print("[yellow]Usage: /ui [html|replay|paper-sim|studio][/yellow]")
                return
        except Exception as exc:
            self.console.print(f"[red]UI generation failed: {exc}[/red]")
            return
        self.console.print(
            f"[bold green]✔ Generated {mode} UI:[/bold green] [cyan]{out_path}[/cyan]"
        )

    def _cmd_ws(self, args: list[str]) -> None:
        if not args:
            self.console.print(f"Current workspace: [cyan]{self.workspace_path or '(none)'}[/cyan]")
            return
        cand = Path(args[0]).expanduser().resolve()
        if not (cand / "workspace.toml").is_file() or not (cand / "state.sqlite3").is_file():
            self.console.print(f"[red]Not a valid initialized IRH workspace: {cand}[/red]")
            return
        if getattr(self, "_studio_workspace", None) not in (None, cand):
            self._stop_studio_server()
        self.workspace_path = cand
        self.console.print(
            f"[bold green]✔ Switched workspace to:[/bold green] [cyan]{cand}[/cyan] "
            f"(State v{self.current_state_version()})"
        )

    def _cmd_init(self, args: list[str]) -> None:
        if not args:
            self.console.print(
                "[yellow]Usage: /init <target_dir> [offline|fixture] [domain_id][/yellow]"
            )
            return
        target = Path(args[0]).expanduser().resolve()
        mode_str = "offline"
        domain_id: str | None = None
        idx = 1
        while idx < len(args):
            tok = args[idx]
            if tok in ("--domain", "-d") and idx + 1 < len(args):
                domain_id = args[idx + 1]
                idx += 2
            elif tok.lower() in ("offline", "fixture"):
                mode_str = tok.lower()
                idx += 1
            else:
                domain_id = tok
                idx += 1
        mode = WorkspaceMode.FIXTURE if mode_str == "fixture" else WorkspaceMode.OFFLINE
        try:
            cfg = init_workspace(target, mode=mode, domain=domain_id)
        except Exception as exc:
            self.console.print(f"[red]Init failed: {exc}[/red]")
            return
        self.workspace_path = target
        self.console.print(
            f"[bold green]✔ Initialized and switched to workspace:[/bold green] "
            f"[cyan]{target}[/cyan] (mode={mode.value}, domain={cfg.domain})"
        )

    def _cmd_history(self, args: list[str]) -> None:
        ws = self._require_ws()
        if ws is None:
            return
        if not args:
            self.console.print("[yellow]Usage: /history <object_id>[/yellow]")
            return
        oid = args[0]
        auth = StateAuthority(ws)
        try:
            revs = auth.get_object_history(oid)
        except Exception as exc:
            self.console.print(f"[red]History query failed: {exc}[/red]")
            return
        finally:
            auth.close()
        if not revs:
            self.console.print(f"[yellow]No revisions found for '{rich_escape(oid)}'.[/yellow]")
            return
        table = Table(
            title=f"Revision History: {rich_escape(oid)} ({len(revs)} revisions)",
            show_header=True,
        )
        table.add_column("Rev", justify="right", style="cyan")
        table.add_column("Kind", style="magenta")
        table.add_column("Validity")
        table.add_column("Confidence")
        table.add_column("Summary / Retraction")
        for r in revs:
            summary = str(
                r.retraction_reason
                or r.payload.get("statement")
                or r.payload.get("extracted_text")
                or r.payload.get("quote")
                or ""
            )[:72]
            table.add_row(
                f"r{r.revision}",
                rich_escape(r.kind.value),
                rich_escape(r.validity.value),
                rich_escape(r.confidence.value),
                rich_escape(summary),
            )
        self.console.print(table)

    def _cmd_retract(self, args: list[str]) -> None:
        ws = self._require_ws()
        if ws is None:
            return
        if len(args) < 2:
            self.console.print("[yellow]Usage: /retract <object_id> <reason>[/yellow]")
            return
        oid = args[0]
        reason = " ".join(args[1:]).strip()
        auth = StateAuthority(ws)
        try:
            diff = auth.compute_retraction_closure(
                target_object_id=oid,
                reason=reason,
            )
            outcome = auth.submit_diff(diff)
        except Exception as exc:
            self.console.print(f"[red]Retraction failed: {exc}[/red]")
            return
        finally:
            auth.close()
        self.console.print(
            f"[bold green]✔ Retracted '{oid}'[/bold green] -> Disposition: [bold]{outcome.disposition.value}[/bold] "
            f"(Resulting State: [green]v{outcome.resulting_state_version}[/green])"
        )

    def _cmd_graph(self) -> None:
        ws = self._require_ws()
        if ws is None:
            return
        try:
            graph = build_industry_graph(ws)
        except Exception as exc:
            self.console.print(f"[red]Industry graph failed: {exc}[/red]")
            return
        self.console.print(
            f"[bold cyan]Industry Knowledge Graph (State v{graph.state_version}):[/bold cyan] "
            f"{graph.summary.node_count} Nodes | {graph.summary.edge_count} Edges | "
            f"{graph.summary.observed_path_count} Observed Provenance Paths"
        )
        if graph.edges:
            table = Table(title="Knowledge Graph Directed Edges", show_header=True)
            table.add_column("Owner", style="cyan")
            table.add_column("Relation", style="magenta")
            table.add_column("Target", style="green")
            table.add_column("Rationale")
            for e in graph.edges:
                table.add_row(
                    f"{rich_escape(e.owner_id)} (r{e.owner_revision})",
                    rich_escape(e.relation.value),
                    f"{rich_escape(e.target_id)} (r{e.target_revision})",
                    rich_escape(e.rationale[:65]),
                )
            self.console.print(table)

    def _cmd_runs(self, args: list[str]) -> None:
        ws = self._require_ws()
        if ws is None:
            return
        if args:
            self._cmd_cli_passthrough(["run", "status", args[0]])
            return
        try:
            bundle = build_workspace_visualization_bundle(ws)
        except Exception as exc:
            self.console.print(f"[red]Runs query failed: {exc}[/red]")
            return
        runs = (bundle.get("qa_and_governance") or {}).get("runs", [])
        table = Table(title=f"Workspace Research Runs ({len(runs)} total)", show_header=True)
        table.add_column("Run ID", style="cyan")
        table.add_column("Lifecycle")
        table.add_column("Stage", style="magenta")
        table.add_column("Resolution", style="green")
        table.add_column("Disposition")
        table.add_column("Records", justify="right")
        for r in runs:
            table.add_row(
                str(r["run_id"]),
                str(r["lifecycle"]),
                str(r["stage"]),
                str(r.get("resolution") or "-"),
                str(r.get("commit_disposition") or "-"),
                str(r.get("record_count", 0)),
            )
        self.console.print(table)

    def _cmd_forecast(self, args: list[str]) -> None:
        ws = self._require_ws()
        if ws is None:
            return
        sub = args[0].lower() if args else "list"
        rest = args[1:]

        if sub in ("list", "unresolved"):
            ledger = ForecastLedger(ws)
            try:
                revs = ledger.list_forecasts() if sub == "list" else ledger.unresolved()
            except Exception as exc:
                self.console.print(f"[red]Forecast query failed: {exc}[/red]")
                return
            finally:
                ledger.close()
            title = (
                "v0.4 WP1 Forecast Ledger" if sub == "list" else "v0.4 WP1 Unresolved Due Forecasts"
            )
            table = Table(title=f"{title} ({len(revs)} entries)", show_header=True)
            table.add_column("Forecast ID", style="cyan")
            table.add_column("Rev", justify="right")
            table.add_column("Validity")
            table.add_column("Status", style="magenta")
            table.add_column("Horizon End", style="yellow")
            table.add_column("Statement")
            for rev in revs:
                fl = rev.payload.get("forecast_ledger") or {}
                terms = fl.get("terms") or {}
                horizon_end = str(
                    terms.get("horizon_end") or (terms.get("horizon") or {}).get("end_at") or "N/A"
                )
                table.add_row(
                    rev.object_id,
                    f"r{rev.revision}",
                    rev.validity.value,
                    str(fl.get("status", "")),
                    horizon_end[:19],
                    str(rev.payload.get("statement", ""))[:60],
                )
            self.console.print(table)
        elif sub == "resolved":
            adjudicator = ForecastAdjudicator(ws)
            try:
                records = adjudicator.resolved_denominator()
            except Exception as exc:
                self.console.print(f"[red]Resolved forecast query failed: {exc}[/red]")
                return
            finally:
                adjudicator.close()
            table = Table(
                title=f"v0.4 WP2 Resolved Forecast Denominator ({len(records)})", show_header=True
            )
            table.add_column("Forecast ID", style="cyan")
            table.add_column("Label Ver", justify="right")
            table.add_column("Outcome Label", style="bold green")
            table.add_column("Adjudicated At")
            for rec in records:
                table.add_row(
                    rec.forecast_id,
                    f"v{rec.label_version}",
                    rec.label.value,
                    rec.adjudicated_at.isoformat()[:19],
                )
            self.console.print(table)
        elif sub == "history" and rest:
            ledger = ForecastLedger(ws)
            try:
                revs = ledger.get_history(rest[0])
            except Exception as exc:
                self.console.print(f"[red]Forecast history failed: {exc}[/red]")
                return
            finally:
                ledger.close()
            table = Table(title=f"Forecast History: {rest[0]} ({len(revs)})", show_header=True)
            table.add_column("Rev", justify="right")
            table.add_column("Validity")
            table.add_column("Status")
            table.add_column("Event")
            table.add_column("Reason")
            for rev in revs:
                fl = rev.payload.get("forecast_ledger") or {}
                table.add_row(
                    f"r{rev.revision}",
                    rev.validity.value,
                    str(fl.get("status", "")),
                    str(fl.get("event_kind", "")),
                    str(fl.get("event_reason") or rev.retraction_reason or ""),
                )
            self.console.print(table)
        elif sub in ("labels", "label-history") and rest:
            adjudicator = ForecastAdjudicator(ws)
            try:
                records = adjudicator.history(rest[0])
            except Exception as exc:
                self.console.print(f"[red]Forecast label history failed: {exc}[/red]")
                return
            finally:
                adjudicator.close()
            table = Table(
                title=f"Forecast Outcome Labels: {rest[0]} ({len(records)})", show_header=True
            )
            table.add_column("Ver", justify="right")
            table.add_column("Label", style="bold green")
            table.add_column("Adjudicated At")
            for rec in records:
                table.add_row(
                    f"v{rec.label_version}", rec.label.value, rec.adjudicated_at.isoformat()[:19]
                )
            self.console.print(table)
        elif sub == "record" and rest:
            req_path = Path(rest[0]).expanduser().resolve()
            ledger = ForecastLedger(ws)
            try:
                req = ForecastRecordRequest.model_validate_json(
                    req_path.read_text(encoding="utf-8")
                )
                res = ledger.record(req)
            except Exception as exc:
                self.console.print(f"[red]Forecast record failed: {exc}[/red]")
                return
            finally:
                ledger.close()
            self.console.print(
                f"[bold green]✔ Recorded forecast '{res.forecast_id}'[/bold green] "
                f"(Disposition: {res.outcome.disposition.value}, State: v{res.outcome.resulting_state_version})"
            )
        elif sub == "adjudicate" and rest:
            req_path = Path(rest[0]).expanduser().resolve()
            adjudicator = ForecastAdjudicator(ws)
            try:
                adj_req = ForecastAdjudicationRequest.model_validate_json(
                    req_path.read_text(encoding="utf-8")
                )
                rec = adjudicator.adjudicate(adj_req)
            except Exception as exc:
                self.console.print(f"[red]Forecast adjudication failed: {exc}[/red]")
                return
            finally:
                adjudicator.close()
            self.console.print(
                f"[bold green]✔ Adjudicated forecast '{rec.forecast_id}'[/bold green] -> "
                f"Label: [bold]{rec.label.value}[/bold] (v{rec.label_version})"
            )
        else:
            self._cmd_cli_passthrough(["forecast", *args])

    def _cmd_failure(self, args: list[str]) -> None:
        ws = self._require_ws()
        if ws is None:
            return
        sub = args[0].lower() if args else "list"
        rest = args[1:]

        if sub == "list":
            try:
                bundle = build_workspace_visualization_bundle(ws)
            except Exception as exc:
                self.console.print(f"[red]Failure attribution query failed: {exc}[/red]")
                return
            f_recs = (bundle.get("qa_and_governance") or {}).get("failure_records", [])
            table = Table(
                title=f"v0.4 WP3 Failure Attribution Ledger ({len(f_recs)} records)",
                show_header=True,
            )
            table.add_column("Run ID", style="cyan")
            table.add_column("Primary Category", style="red")
            table.add_column("Created At", style="dim")
            table.add_column("Rationale / Summary")
            for r in f_recs:
                table.add_row(
                    str(r.get("run_id", "")),
                    str(r.get("category", "")),
                    str(r.get("created_at", ""))[:19],
                    str(r.get("summary", ""))[:70],
                )
            self.console.print(table)
        elif sub == "show" and rest:
            ledger = FailureAttributionLedger(ws)
            try:
                view = ledger.read_run(rest[0], include_history=("--history" in rest))
            except Exception as exc:
                self.console.print(f"[red]Failure show failed: {exc}[/red]")
                return
            finally:
                ledger.close()
            self.console.print(
                f"[bold cyan]Run {view.run_id}:[/bold cyan] Resolution={view.run_resolution or 'UNKNOWN'} | "
                f"Denominator={view.summary.denominator} | Unattributed={view.summary.unattributed_count}"
            )
            table = Table(show_header=True)
            table.add_column("Failure ID", style="cyan")
            table.add_column("Rev", justify="right")
            table.add_column("Primary Category", style="red")
            table.add_column("Next Step")
            for rec in view.records:
                cat = rec.primary_cause.category.value if rec.primary_cause else "unattributed"
                table.add_row(
                    rec.failure_id, f"r{rec.revision}", cat, str(rec.next_step or "-")[:60]
                )
            self.console.print(table)
        elif sub == "record" and rest:
            req_path = Path(rest[0]).expanduser().resolve()
            ledger = FailureAttributionLedger(ws)
            try:
                req = FailureAttributionRequest.model_validate_json(
                    req_path.read_text(encoding="utf-8")
                )
                rec = ledger.record(req)
            except Exception as exc:
                self.console.print(f"[red]Failure record failed: {exc}[/red]")
                return
            finally:
                ledger.close()
            cat = rec.primary_cause.category.value if rec.primary_cause else "unattributed"
            self.console.print(
                f"[bold green]✔ Recorded Failure Attribution '{rec.failure_id}'[/bold green] "
                f"(r{rec.revision}, category=[red]{cat}[/red])"
            )
        else:
            self._cmd_cli_passthrough(["failure", *args])

    def _cmd_calibration(self, args: list[str]) -> None:
        if args:
            self._cmd_cli_passthrough(["eval", "calibration", *args])
            return
        ws = self._require_ws()
        if ws is None:
            return
        try:
            bundle = build_workspace_visualization_bundle(ws)
        except Exception as exc:
            self.console.print(f"[red]Calibration overview failed: {exc}[/red]")
            return
        gov = bundle["governance_notice"]
        qa_gov = bundle.get("qa_and_governance") or {}
        forecasts = qa_gov.get("forecasts", [])
        f_recs = qa_gov.get("failure_records", [])
        n_res = int(gov["resolved_scoreable_forecast_count"])
        sample_ready = bool(gov["sample_ready"])

        hits = sum(1 for f in forecasts if str(f.get("outcome_label", "")).lower() == "hit")
        misses = sum(1 for f in forecasts if str(f.get("outcome_label", "")).lower() == "miss")
        mixed = sum(1 for f in forecasts if str(f.get("outcome_label", "")).lower() == "mixed")

        panel_body = (
            f"[bold cyan]Sample Readiness Gate (G-V04-SAMPLE):[/bold cyan] "
            f"{'[bold green]SAMPLE_READY=true[/bold green]' if sample_ready else '[bold yellow]SAMPLE_READY=false (Below N>=20 resolved cohort threshold)[/bold yellow]'}\n"
            f"[bold cyan]WP1 Scoreable Forecasts:[/bold cyan]       {len(forecasts)} Total  |  "
            f"[bold green]{n_res} Resolved[/bold green] (Hits={hits}, Misses={misses}, Mixed={mixed})\n"
            f"[bold cyan]WP3 Failure Attribution Records:[/bold cyan] {len(f_recs)} Recorded\n"
            f"[dim]{gov['scope_statement']}[/dim]"
        )
        self.console.print(
            Panel(
                panel_body,
                title="v0.4 WP4 Calibration & Mature-Sample Gate Overview",
                border_style="cyan",
            )
        )

    def _cmd_cli_passthrough(self, args: list[str]) -> None:
        if not args:
            self.console.print("[yellow]Usage: /cli <irh_subcommand> [args...][/yellow]")
            return
        from typer.testing import CliRunner

        from irh.cli.main import app as root_cli_app

        full_args: list[str] = []
        if self.workspace_path is not None and "--workspace" not in args and "-w" not in args:
            full_args.extend(["--workspace", str(self.workspace_path)])
        full_args.extend(args)

        cli_runner = CliRunner()
        res = cli_runner.invoke(root_cli_app, full_args)
        if res.output:
            self.console.print(res.output.rstrip("\n"), markup=False, highlight=False)
        if res.exit_code != 0:
            self.console.print(f"[dim](Command exited with code {res.exit_code})[/dim]")

    def _cmd_domain(self, args: list[str]) -> None:
        sub = args[0].lower() if args else "list"
        rest = args[1:]
        if sub == "switch":
            ws = self._require_ws()
            if ws is None:
                return
            if not rest:
                self.console.print(
                    f"[yellow]Usage: /domain switch <{'|'.join(available_domain_ids())}>[/yellow]"
                )
                return
            try:
                info = switch_workspace_domain(ws, rest[0])
            except Exception as exc:
                self.console.print(f"[red]Domain switch failed: {exc}[/red]")
                return
            self.console.print(
                f"[bold green]✔ Switched workspace DomainPack:[/bold green] "
                f"[cyan]{info['previous_domain']}[/cyan] -> [bold green]{info['domain_id']}[/bold green] "
                f"({info['name']}, {info['playbook_version']})"
            )
            return

        active_domain_id: str | None = None
        active_pack = None
        if self.workspace_path is not None and (self.workspace_path / "workspace.toml").is_file():
            try:
                active_pack = load_workspace_domain_pack(self.workspace_path)
                active_domain_id = active_pack.domain_id
            except DomainPackError:
                pass

        if sub in ("list", "show"):
            table = Table(
                title="Built-in Declarative DomainPacks (src/irh/resources/domains/*.toml)",
                show_header=True,
            )
            table.add_column("Domain ID", style="cyan", no_wrap=True)
            table.add_column("Name / Role", style="white")
            table.add_column("Playbook Version", style="magenta")
            table.add_column("Unit Groups & Fiscal Offsets")
            table.add_column("Anomaly Threshold")

            for dom_id in available_domain_ids():
                pack = load_domain_pack(dom_id)
                is_curr = dom_id == active_domain_id
                id_label = f"[bold green]* {dom_id}[/bold green]" if is_curr else dom_id
                unit_groups = sorted({u.group for u in pack.normalization.units.values()})
                offsets = pack.normalization.fiscal_quarter_offsets
                offset_str = (
                    ", ".join(f"{k}:{v:+d}Q" for k, v in sorted(offsets.items()))
                    if offsets
                    else "CY default"
                )
                label_ov = pack.anomaly.label_thresholds
                ov_str = (
                    f" ({', '.join(f'{k}={v}' for k, v in sorted(label_ov.items()))})"
                    if label_ov
                    else ""
                )
                table.add_row(
                    id_label,
                    f"{pack.name}\n[dim]{pack.analyst_role}[/dim]",
                    pack.playbook_version,
                    f"Units: {', '.join(unit_groups) or '-'}\nOffsets: {offset_str}",
                    f"min={pack.anomaly.minimum_relative_change}{ov_str}",
                )
            self.console.print(table)

            if active_pack is not None:
                checks_lines = [
                    f"  • [bold cyan]{active_pack.domain_id}-{c.check_slug}[/bold cyan] "
                    f"(\\[{c.category.value}]): {c.instruction}"
                    for c in active_pack.checks
                ]
                units_summary = ", ".join(
                    f"{u}->{spec.group}(x{spec.scale})"
                    for u, spec in sorted(active_pack.normalization.units.items())
                )
                share_max = (
                    active_pack.normalization.share.max_total
                    if active_pack.normalization.share
                    else "100.5"
                )
                body = (
                    f"[bold cyan]Active Workspace DomainPack:[/bold cyan] [bold green]{active_pack.domain_id}[/bold green] — {active_pack.name}\n"
                    f"[bold cyan]Analyst Role:[/bold cyan] {active_pack.analyst_role}\n"
                    f"[bold cyan]Playbook:[/bold cyan] {active_pack.playbook_id} ({active_pack.playbook_version}) | "
                    f"[bold cyan]Share Conservation Ceiling (QA-NUM-02):[/bold cyan] <= {share_max}%\n"
                    f"[bold cyan]Convertible Units (QA-NUM-01):[/bold cyan] {units_summary}\n"
                    f"[bold cyan]Domain Playbook Checks ({len(active_pack.checks)}):[/bold cyan]\n"
                    + "\n".join(checks_lines)
                )
                self.console.print(
                    Panel(
                        body,
                        title=f"Active DomainPack Inspection: {active_pack.domain_id}",
                        border_style="cyan",
                    )
                )
            return

        # Allow '/domain <domain_id>' as shorthand for switch if it matches a known domain
        if sub in available_domain_ids():
            self._cmd_domain(["switch", sub])
            return
        self.console.print(
            "[yellow]Usage: /domain [list | show | switch <semiconductor|macro-policy|patent-tech-dd|failure-rca-qa>][/yellow]"
        )

    def _cmd_scenarios(self, args: list[str]) -> None:
        ws = self._require_ws()
        if ws is None:
            return
        try:
            bundle = build_workspace_visualization_bundle(ws)
        except Exception as exc:
            self.console.print(f"[red]Scenarios query failed: {exc}[/red]")
            return

        head_ver = int(bundle["workspace"]["current_state_version"])
        target_ver = head_ver
        if args:
            try:
                target_ver = int(args[0].lstrip("vV"))
            except ValueError:
                self.console.print(f"[red]Invalid state version '{args[0]}'.[/red]")
                return
        ver_snap = bundle["version_snapshots"].get(str(target_ver))
        if ver_snap is None:
            self.console.print(
                f"[red]State v{target_ver} not found (current head is v{head_ver}).[/red]"
            )
            return

        scen = ver_snap["competing_scenarios"]
        branches = scen.get("branches", [])
        coexist_str = (
            "YES (Multi-Branch Coexistence)" if scen.get("coexisting_active_scenarios") else "NO"
        )
        table = Table(
            title=(
                f"Competing Scenarios Board (Bull / Base / Bear) @ State v{target_ver} "
                f"[Active: {scen['active_branch_count']} | Retracted: {scen['retracted_branch_count']} | Coexisting: {coexist_str}]"
            ),
            show_header=True,
        )
        table.add_column("Branch Role", no_wrap=True)
        table.add_column("Object ID (Rev)", style="cyan", no_wrap=True)
        table.add_column("Validity", no_wrap=True)
        table.add_column("Confidence", no_wrap=True)
        table.add_column("+Sup / -Con / Net", justify="right", no_wrap=True)
        table.add_column("Hypothesis / Statement")
        table.add_column("Registered Falsifiers / Retraction Reason")

        role_colors = {
            "BULL": "bold green",
            "BASE": "bold cyan",
            "BEAR": "bold red",
            "PRIMARY_THESIS": "bold magenta",
            "VARIANT": "bold yellow",
        }
        for b in branches:
            role = str(b.get("branch_role", "VARIANT"))
            r_col = role_colors.get(role, "white")
            val = str(b.get("validity", "active"))
            v_col = "green" if val == "active" else "red"
            sup = int(b.get("supports_count", 0))
            con = int(b.get("contradicts_count", 0))
            net = int(b.get("net_support_score", 0))
            net_str = f"[green]+{sup}[/green] / [red]-{con}[/red] ([bold]{net:+d}[/bold])"
            falsifiers = b.get("falsifiers") or []
            ret_reason = b.get("retraction_reason")
            if ret_reason:
                fals_cell = f"[bold red]RETRACTED:[/bold red] {rich_escape(str(ret_reason))}"
            elif falsifiers:
                fals_cell = "; ".join(rich_escape(str(f)) for f in falsifiers)
            else:
                fals_cell = "-"
            table.add_row(
                f"[{r_col}]{role}[/{r_col}]",
                f"{b['object_id']} (r{b['revision']})",
                f"[{v_col}]{val}[/{v_col}]",
                str(b.get("confidence", "unknown")),
                net_str,
                rich_escape(str(b.get("statement") or b.get("hypothesis") or "")[:90]),
                fals_cell,
            )
        self.console.print(table)

    def _cmd_matrix(self, args: list[str]) -> None:
        ws = self._require_ws()
        if ws is None:
            return
        try:
            bundle = build_workspace_visualization_bundle(ws)
        except Exception as exc:
            self.console.print(f"[red]Metric matrix query failed: {exc}[/red]")
            return

        head_ver = int(bundle["workspace"]["current_state_version"])
        target_ver = head_ver
        if args:
            try:
                target_ver = int(args[0].lstrip("vV"))
            except ValueError:
                self.console.print(f"[red]Invalid state version '{args[0]}'.[/red]")
                return
        ver_snap = bundle["version_snapshots"].get(str(target_ver))
        if ver_snap is None:
            self.console.print(
                f"[red]State v{target_ver} not found (current head is v{head_ver}).[/red]"
            )
            return

        matrix = ver_snap["metric_matrix"]
        periods: list[str] = list(matrix.get("periods", []))
        rows: list[dict[str, Any]] = list(matrix.get("rows", []))

        periods_summary = ", ".join(str(p) for p in periods) or "none"
        table = Table(
            title=(
                f"Cross-Period Metric Matrix (Entity × Metric × CY Period) @ State v{target_ver} "
                f"{rich_escape(f'[{len(rows)} rows | Periods: {periods_summary}]')}"
            ),
            show_header=True,
        )
        table.add_column("Entity", style="bold cyan", no_wrap=True)
        table.add_column("Metric", style="white")
        table.add_column("Unit", style="magenta", no_wrap=True)
        for p in periods:
            table.add_column(rich_escape(str(p)), justify="right")
        table.add_column("Latest Delta", justify="right", no_wrap=True)

        for r in rows:
            cells_by_p: dict[str, dict[str, Any]] = r.get("cells_by_period") or {}
            period_cells: list[str] = []
            for p in periods:
                c = cells_by_p.get(p)
                if c is None:
                    period_cells.append("[dim]-[/dim]")
                else:
                    raw_p = rich_escape(str(c.get("raw_period") or ""))
                    aligned_p = rich_escape(str(c.get("aligned_period") or p))
                    val_s = rich_escape(str(c.get("value") or ""))
                    if raw_p and raw_p != aligned_p:
                        period_cells.append(
                            f"[bold]{val_s}[/bold] [dim]({raw_p}->{aligned_p})[/dim]"
                        )
                    else:
                        period_cells.append(f"[bold]{val_s}[/bold]")
            delta = r.get("delta_pct")
            if delta is not None:
                delta_s = rich_escape(str(delta))
                delta_str = (
                    f"[green]+{delta_s}%[/green]"
                    if not str(delta).startswith("-")
                    else f"[red]{delta_s}%[/red]"
                )
            else:
                delta_str = "[dim]-[/dim]"
            table.add_row(
                rich_escape(str(r.get("entity", ""))),
                rich_escape(str(r.get("metric", ""))),
                rich_escape(str(r.get("unit", ""))),
                *period_cells,
                delta_str,
            )
        self.console.print(table)

    def _resolve_showcase_base_and_flagship(self) -> tuple[Path, Path]:
        """Resolve (base_dir, flagship_semi_ws) for /showcase commands."""
        existing_flagship: Path | None = getattr(self, "_flagship_showcase_ws", None)
        if existing_flagship is not None:
            return existing_flagship.parent, existing_flagship
        if self.workspace_path is not None:
            ws = self.workspace_path.resolve()
            if ws.name in ("showcase_patent_dd_ws", "showcase_failure_rca_ws"):
                semi_ws = ws.parent / "showcase_flagship_semi_ws"
                self._flagship_showcase_ws = semi_ws
                return ws.parent, semi_ws
            self._flagship_showcase_ws = ws
            return ws.parent, ws
        base_dir = Path.cwd().resolve()
        semi_ws = base_dir / "showcase_flagship_semi_ws"
        self._flagship_showcase_ws = semi_ws
        return base_dir, semi_ws

    def _cmd_showcase(self, args: list[str]) -> None:
        menu_map = {
            "1": "day1",
            "2": "day2",
            "3": "day3",
            "4": "patent",
            "5": "fa",
            "6": "export",
        }
        if not args:
            menu_table = Table(
                title="IRH 3-Day Flagship & Multi-Domain Showcase Controller (/showcase)",
                show_header=True,
            )
            menu_table.add_column("#", style="bold cyan", justify="right")
            menu_table.add_column("Subcommand", style="green", no_wrap=True)
            menu_table.add_column("Showcase Scenario & Epistemic Highlights")
            menu_table.add_row(
                "1",
                "/showcase day1",
                "Day 1 (Semiconductor): Ingest HBM3E table + Micron FY26Q1->CY2025Q4 (45 kWSPM->45000 WSPM) + Bull/Base/Bear",
            )
            menu_table.add_row(
                "2",
                "/showcase day2",
                "Day 2 (Semiconductor): Syndicated Origin Dedup (QA-DIF-02) + Red-Team 110% Share Interception (QA-NUM-02 FAIL)",
            )
            menu_table.add_row(
                "3",
                "/showcase day3",
                "Day 3 (Semiconductor): Cloud OEM 12-High Cancellation Falsifier -> Retract Bull Only + Report Correction Alert",
            )
            menu_table.add_row(
                "4",
                "/showcase patent",
                "Cross-Industry A (patent-tech-dd): Priority Date Cutoff Interception (QA-SRC-08 FAIL: 2025-01-15 > 2024-06-01)",
            )
            menu_table.add_row(
                "5",
                "/showcase fa",
                "Cross-Industry B (failure-rca-qa): 1500 dppm = 0.15% Conversion (QA-NUM-01) + 8D Control Hypothesis Retraction",
            )
            menu_table.add_row(
                "6",
                "/showcase export",
                "Run All & Export GitHub Pages Showcase Portal (index.html + 5 HTML Dashboards + Dify OpenAPI 3.1 JSON)",
            )
            self.console.print(menu_table)
            if sys.stdin.isatty():
                self.flush_altscreen_viewport(reserve_bottom_lines=3)
                try:
                    choice = input("Select showcase step [1-6] (or Enter to cancel): ").strip()
                except (EOFError, KeyboardInterrupt):
                    return
                if choice in menu_map:
                    self._cmd_showcase([menu_map[choice]])
            return

        step_raw = args[0].lower()
        step = menu_map.get(step_raw, step_raw)
        rest = args[1:]

        live_query: str | None = None
        if "--search" in rest:
            s_idx = rest.index("--search")
            if s_idx + 1 < len(rest):
                live_query = " ".join(rest[s_idx + 1 :]).strip()

        base_dir, semi_ws = self._resolve_showcase_base_and_flagship()

        try:
            if step == "day1":
                res = run_showcase_day1(semi_ws, live_search_query=live_query)
                self.workspace_path = semi_ws
                self.console.print(
                    Panel(
                        f"[bold green]✔ Flagship Showcase Day 1 Complete (State v{res['state_version']})[/bold green]\n"
                        f"• [bold cyan]Active Workspace:[/bold cyan] {res['workspace_path']} (domain={res['domain']})\n"
                        f"• [bold cyan]Ingested Baseline Snapshots:[/bold cyan] {', '.join(res['ingested_snapshots'])}\n"
                        f"• [bold cyan]Normalization & Conservation:[/bold cyan] Micron FY26Q1 -> CY2025Q4, 45 kWSPM -> 45000 WSPM (QA-NUM-01 PASS), Shares 18%+52%+30%=100% (QA-NUM-02 PASS)\n"
                        f"• [bold cyan]Competing Scenarios:[/bold cyan] {res['active_scenarios_count']} coexisting ACTIVE branches (BULL / BASE / BEAR)\n"
                        f"• [bold cyan]Daily Pulse Built:[/bold cyan] {res['pulse_report_path']}",
                        title="Flagship Showcase · Day 1: Baseline, Fiscal/Unit Alignment & 3-Way Scenarios",
                        border_style="green",
                    )
                )
                self._cmd_scenarios([])
                self._cmd_matrix([])

            elif step == "day2":
                res = run_showcase_day2(semi_ws, live_search_query=live_query)
                self.workspace_path = semi_ws
                self.console.print(
                    Panel(
                        f"[bold red]✖ RED-TEAM INTERCEPTION: QA-NUM-02 ({res['qa_num_02_verdict']}) & QA-DIF-02 ({res['qa_dif_02_verdict']})[/bold red]\n"
                        f"• [bold yellow]Highlight A — Syndicated Origin Dedup (QA-DIF-02):[/bold yellow] {rich_escape(res['qa_dif_02_reason'])}\n"
                        f"• [bold red]Highlight B — Share Conservation Interception (QA-NUM-02):[/bold red] {rich_escape(res['qa_num_02_reason'])}\n"
                        f"• [bold magenta]WP3 Failure Attribution Recorded:[/bold magenta] {res['wp3_failure_id']} (Run={res['redteam_run_id']}, category=qa)\n"
                        f"• [bold green]Highlight C — Corroborated State Commit:[/bold green] Advanced to [bold]State v{res['state_version']}[/bold] "
                        f"with aligned periods {', '.join(res['aligned_periods'])}",
                        title="Flagship Showcase · Day 2: Syndication Dedup (QA-DIF-02) & Red-Team Share Guard (QA-NUM-02)",
                        border_style="red",
                    )
                )
                self._cmd_scenarios([])
                self._cmd_matrix([])

            elif step == "day3":
                res = run_showcase_day3(semi_ws, live_search_query=live_query)
                self.workspace_path = semi_ws
                self.console.print(
                    Panel(
                        f"[bold red]⚠ POST-PUBLICATION RETRACTION ALERT (has_correction_alert={res['has_correction_alert']})[/bold red]\n"
                        f"• [bold red]Retracted Scenario Branch:[/bold red] {res['retracted_branch']} -> [bold red]retracted[/bold red]\n"
                        f"• [bold cyan]Falsifier Trigger Reason:[/bold cyan] {rich_escape(res['retraction_reason'])}\n"
                        f"• [bold green]Surviving Active Branches:[/bold green] {', '.join(res['active_branches'])} (remain [bold green]active[/bold green] at State v{res['state_version']})\n"
                        f"• [bold yellow]Historical Day 1 Daily Pulse Alert Count:[/bold yellow] {res['post_publication_alert_count']}",
                        title="Flagship Showcase · Day 3: Falsifier Retraction & Dynamic Post-Publication Alert",
                        border_style="red",
                    )
                )
                self._cmd_scenarios([])

            elif step == "patent":
                patent_ws = (
                    self.workspace_path
                    if (
                        self.workspace_path is not None
                        and (self.workspace_path / "workspace.toml").is_file()
                        and "patent-tech-dd"
                        in (self.workspace_path / "workspace.toml").read_text(encoding="utf-8")
                    )
                    else (base_dir / "showcase_patent_dd_ws")
                )
                res = run_showcase_patent_dd(patent_ws)
                self.workspace_path = patent_ws
                self.console.print(
                    Panel(
                        f"[bold red]✖ PATENT PRIORITY CUTOFF INTERCEPTION: QA-SRC-08 ({res['qa_src_08_verdict']})[/bold red]\n"
                        f"• [bold cyan]Active Workspace:[/bold cyan] {res['workspace_path']} (domain=[bold magenta]{res['domain']}[/bold magenta], State v{res['state_version']})\n"
                        f"• [bold red]QA-SRC-08 Verdict:[/bold red] {rich_escape(res['qa_src_08_reason'])}\n"
                        f"• [bold green]Valid Claim Chart (QA-NUM-01 {res['qa_num_01_verdict']}):[/bold green] Prior Art A (2023-11-20 <= 2024-06-01) 1.5 um == 1500 nm pitch verified",
                        title="Cross-Industry Showcase A · Patent Invalidity & Tech DD (patent-tech-dd)",
                        border_style="magenta",
                    )
                )
                self._cmd_scenarios([])
                self._cmd_matrix([])

            elif step == "fa":
                fa_ws = (
                    self.workspace_path
                    if (
                        self.workspace_path is not None
                        and (self.workspace_path / "workspace.toml").is_file()
                        and "failure-rca-qa"
                        in (self.workspace_path / "workspace.toml").read_text(encoding="utf-8")
                    )
                    else (base_dir / "showcase_failure_rca_ws")
                )
                res = run_showcase_failure_rca(fa_ws)
                self.workspace_path = fa_ws
                self.console.print(
                    Panel(
                        f"[bold green]✔ HARDWARE 8D FAILURE RCA COMPLETE (State v{res['state_version']})[/bold green]\n"
                        f"• [bold cyan]Active Workspace:[/bold cyan] {res['workspace_path']} (domain=[bold green]{res['domain']}[/bold green])\n"
                        f"• [bold green]Defect Ratio Unit Conversion (QA-NUM-01 {res['qa_num_01_verdict']}):[/bold green] Lot #FA-2026-09 1500 dppm == 0.15 % verified\n"
                        f"• [bold red]8D D4 Control Retraction:[/bold red] Hypothesis '{res['retracted_hypothesis']}' retracted (cannot reproduce under 85C/85%RH)\n"
                        f"• [bold green]Confirmed Root Cause:[/bold green] '{res['confirmed_root_cause']}' (X-ray solder delamination; CAPA 1500 -> 120 dppm)",
                        title="Cross-Industry Showcase B · Hardware 8D Failure RCA (failure-rca-qa)",
                        border_style="green",
                    )
                )
                self._cmd_scenarios([])
                self._cmd_matrix([])

            elif step in ("all", "export"):
                out_dir = (
                    Path(rest[0]).expanduser().resolve()
                    if rest and not rest[0].startswith("-")
                    else (base_dir / "showcase_portal")
                )
                res = export_showcase_portal(base_dir, out_dir, flagship_workspace=semi_ws)
                self.workspace_path = semi_ws
                art_table = Table(
                    title=f"GitHub Pages Showcase Portal Exported -> {res['portal_dir']}",
                    show_header=True,
                )
                art_table.add_column("Artifact", style="bold cyan", no_wrap=True)
                art_table.add_column("File Path", style="white")
                art_table.add_column("Size (Bytes)", justify="right", style="green")
                for label, fpath in res["artifacts"].items():
                    p = Path(fpath)
                    sz = p.stat().st_size if p.is_file() else 0
                    art_table.add_row(label, str(p), f"{sz:,}")
                self.console.print(art_table)
            else:
                self.console.print(
                    "[yellow]Usage: /showcase [day1 | day2 | day3 | patent | fa | all | export][/yellow]"
                )
        except Exception as exc:
            self.console.print(f"[red]Showcase execution failed: {exc}[/red]")
