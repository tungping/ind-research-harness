"""Interactive /settings, /model, /auth, /lang, and /confirm TUI handlers."""

from __future__ import annotations

import getpass
import os
import sys
from typing import cast

from rich.table import Table

from irh.application.auth_manager import (
    DEFAULT_OLLAMA_BASE_URL,
    HTTP_API_PROVIDERS,
    PROVIDER_DEFAULT_BASE_URLS,
    build_auth_status_overview,
    configure_api_endpoint,
    configure_ollama_endpoint,
    launch_cli_provider_login,
    mask_api_key,
    remove_endpoint_credentials,
)
from irh.application.cli_config import (
    get_user_config_path,
    load_effective_cli_config,
    register_custom_model,
    set_cli_config_value,
    unset_cli_config_value,
)
from irh.application.shell.settings_app import (
    ModelTarget,
    SettingsAppState,
    run_effort_app,
    run_model_app,
    run_settings_app,
)
from irh.application.shell.terminal_io import (
    TerminalIoMixin,
    entry_matches_model_profile,
    match_live_model_entry,
    model_pin_rank,
    parse_model_search_tokens,
)
from irh.infrastructure.executors.call_ledger import get_real_call_ledger
from irh.infrastructure.executors.capabilities import (
    VERIFIED_CAPABILITIES,
    LiveModelEntry,
    discover_live_model_catalog,
    discover_model_reasoning_efforts,
    get_effective_provider_models,
    get_last_catalog_statuses,
    split_live_model_catalog,
)


class SettingsTuiMixin(TerminalIoMixin):
    """Mixin for persistent settings center, model catalog, and authentication."""

    def _cmd_lang(self, args: list[str]) -> None:
        if not args:
            self.lang = "en" if self.lang == "zh" else "zh"
        else:
            target = args[0].strip().lower()
            if target in ("zh", "cn", "chinese", "中文"):
                self.lang = "zh"
            elif target in ("en", "eng", "english", "英文"):
                self.lang = "en"
            else:
                self.console.print("[yellow]Usage: /lang [zh|en][/yellow]")
                return
        self._persist_tui_setting("tui.lang", self.lang)
        if self.lang == "zh":
            self.console.print(
                "[bold green]✔ 已切换并保存为中文界面 (下次启动将自动保持中文，输入 /lang en 可切换英文)[/bold green]"
            )
        else:
            self.console.print(
                "[bold green]✔ Switched and saved TUI language to English (type /lang zh for Chinese)[/bold green]"
            )

    def _cmd_confirm(self, args: list[str]) -> None:
        if not args:
            self.confirm_commit_enabled = not self.confirm_commit_enabled
        else:
            val = args[0].strip().lower()
            if val in ("on", "true", "1", "yes"):
                self.confirm_commit_enabled = True
            elif val in ("off", "false", "0", "no"):
                self.confirm_commit_enabled = False
            else:
                self.console.print("[yellow]Usage: /confirm [on|off][/yellow]")
                return
        self._persist_tui_setting(
            "tui.confirm_commit", "on" if self.confirm_commit_enabled else "off"
        )
        if self.lang == "zh":
            state_txt = (
                "开启 (写入 State 前将弹出预览确认)"
                if self.confirm_commit_enabled
                else "关闭 (质检通过后自动入库)"
            )
            self.console.print(
                f"[bold green]✔ 入库前 StateDiff 预览确认已设为并保存: {state_txt}[/bold green]"
            )
        else:
            state_txt = (
                "ON (prompt before committing StateDiff)"
                if self.confirm_commit_enabled
                else "OFF (auto-commit on QA PASS)"
            )
            self.console.print(
                f"[bold green]✔ Pre-commit StateDiff confirmation saved: {state_txt}[/bold green]"
            )

    def _models_for_provider(self, provider: str, *, force_refresh: bool = False) -> list[str]:
        prov = provider.lower()
        if prov not in VERIFIED_CAPABILITIES:
            return []
        return get_effective_provider_models(
            prov,
            workspace_path=self.workspace_path,
            include_live_local=True,
            include_cli_probe=(prov == "opencode"),
            force_refresh=force_refresh,
            include_builtin=False,
        )

    def _render_settings_table(self) -> None:
        cfg = load_effective_cli_config(workspace_path=self.workspace_path)
        title = (
            f"IRH 持久化设置中心 (/settings) — 配置文件: {get_user_config_path()}"
            if self.lang == "zh"
            else f"IRH Persistent Settings (/settings) — File: {get_user_config_path()}"
        )
        table = Table(title=title, show_header=True, header_style="bold")
        table.add_column("#", justify="right", style="bold yellow")
        table.add_column("配置项 (Setting)" if self.lang == "zh" else "Setting", style="cyan")
        table.add_column(
            "当前持久化值 (Saved Value)" if self.lang == "zh" else "Saved Value", style="bold green"
        )
        table.add_column("快捷修改命令 (Command)" if self.lang == "zh" else "Command", style="dim")

        rows = [
            (
                "1",
                "界面语言 (UI Language)" if self.lang == "zh" else "UI Language",
                "中文 (zh)" if cfg.tui.lang == "zh" else "English (en)",
                "/settings lang <zh|en>",
            ),
            (
                "2",
                "启动默认开启 LIVE 模式 (Live on Startup)"
                if self.lang == "zh"
                else "Live Mode on Startup",
                "ON (开启)" if cfg.tui.live_on_startup else "OFF (关闭)",
                "/settings live <on|off>",
            ),
            (
                "3",
                "单会话默认调用预算 (Default Call Budget)"
                if self.lang == "zh"
                else "Default Session Call Budget",
                str(cfg.tui.default_max_calls),
                "/settings budget <N>",
            ),
            (
                "4",
                "入库前 StateDiff 预览确认 (Pre-Commit Confirm)"
                if self.lang == "zh"
                else "Pre-Commit Confirmation",
                "ON (开启)" if cfg.tui.confirm_commit else "OFF (关闭)",
                "/settings confirm <on|off>",
            ),
            (
                "5",
                "空库提问自动联网搜索 (Auto Web Search)"
                if self.lang == "zh"
                else "Auto Web Search When Empty",
                "ON (开启)" if cfg.tui.auto_search_when_empty else "OFF (关闭)",
                "/settings auto-search <on|off>",
            ),
            (
                "6",
                "执行器供应源 (Executor Provider)" if self.lang == "zh" else "Executor Provider",
                cfg.executor.provider,
                "/settings executor-provider <codex|opencode|cline|api|ollama>",
            ),
            (
                "7",
                "执行器模型 (Executor Model)" if self.lang == "zh" else "Executor Model",
                cfg.executor.model,
                "/settings executor-model <model_id>",
            ),
            (
                "8",
                "执行器思考强度 (Executor Reasoning Effort)"
                if self.lang == "zh"
                else "Executor Reasoning Effort",
                (
                    (
                        f"{cfg.executor.reasoning_effort or 'default'} (可选: {'/'.join(discover_model_reasoning_efforts(cfg.executor.provider, cfg.executor.model))})"
                        if self.lang == "zh"
                        else f"{cfg.executor.reasoning_effort or 'default'} (available: {'/'.join(discover_model_reasoning_efforts(cfg.executor.provider, cfg.executor.model))})"
                    )
                    if discover_model_reasoning_efforts(cfg.executor.provider, cfg.executor.model)
                    else (
                        "该模型无可选思考强度"
                        if self.lang == "zh"
                        else "(not configurable for this model)"
                    )
                ),
                "/settings executor-effort <effort|default>",
            ),
            (
                "9",
                "评审器供应源 (Reviewer Provider)" if self.lang == "zh" else "Reviewer Provider",
                cfg.reviewer.provider,
                "/settings reviewer-provider <codex|opencode|cline|api|ollama>",
            ),
            (
                "10",
                "评审器模型 (Reviewer Model)" if self.lang == "zh" else "Reviewer Model",
                cfg.reviewer.model,
                "/settings reviewer-model <model_id>",
            ),
            (
                "11",
                "评审器思考强度 (Reviewer Reasoning Effort)"
                if self.lang == "zh"
                else "Reviewer Reasoning Effort",
                (
                    (
                        f"{cfg.reviewer.reasoning_effort or 'default'} (可选: {'/'.join(discover_model_reasoning_efforts(cfg.reviewer.provider, cfg.reviewer.model))})"
                        if self.lang == "zh"
                        else f"{cfg.reviewer.reasoning_effort or 'default'} (available: {'/'.join(discover_model_reasoning_efforts(cfg.reviewer.provider, cfg.reviewer.model))})"
                    )
                    if discover_model_reasoning_efforts(cfg.reviewer.provider, cfg.reviewer.model)
                    else (
                        "该模型无可选思考强度"
                        if self.lang == "zh"
                        else "(not configurable for this model)"
                    )
                ),
                "/settings reviewer-effort <effort|default>",
            ),
            (
                "12",
                "默认启动工作区 (Default Workspace)" if self.lang == "zh" else "Default Workspace",
                cfg.default_workspace or "(none)",
                "/settings workspace <path|clear>",
            ),
            (
                "13",
                "单阶段最长等待时间 (Stage Timeout)"
                if self.lang == "zh"
                else "Per-Stage Execution Timeout",
                (
                    f"{cfg.tui.timeout_seconds} 秒 ({cfg.tui.timeout_seconds // 60} 分钟)"
                    if self.lang == "zh"
                    else f"{cfg.tui.timeout_seconds}s ({cfg.tui.timeout_seconds // 60}m)"
                ),
                "/settings timeout <seconds>",
            ),
        ]
        for r in rows:
            table.add_row(*r)
        self.console.print(table)

    def _cmd_settings(self, args: list[str]) -> None:
        if not args:
            if sys.stdin.isatty() and sys.stdout.isatty():
                self._run_interactive_settings_page()
                return
            self._render_settings_table()
            return

        sub = args[0].strip().lower()
        rest = args[1:]
        if sub in ("show", "list"):
            self._render_settings_table()
            return
        try:
            if sub in ("lang", "language") and rest:
                self._cmd_lang(rest)
                return
            if sub in ("live", "live_on_startup") and rest:
                set_cli_config_value(
                    "tui.live_on_startup", rest[0], workspace_path=self.workspace_path
                )
                cfg = load_effective_cli_config(workspace_path=self.workspace_path)
                if cfg.tui.live_on_startup:
                    os.environ["IRH_REAL_EXECUTION"] = "1"
                    get_real_call_ledger(
                        workspace_path=self.workspace_path, max_calls=cfg.tui.default_max_calls
                    )
                else:
                    os.environ.pop("IRH_REAL_EXECUTION", None)
            elif sub in ("budget", "max_calls", "default_max_calls") and rest:
                set_cli_config_value(
                    "tui.default_max_calls", rest[0], workspace_path=self.workspace_path
                )
                cfg = load_effective_cli_config(workspace_path=self.workspace_path)
                get_real_call_ledger(
                    workspace_path=self.workspace_path, max_calls=cfg.tui.default_max_calls
                )
            elif sub in ("timeout", "timeout_seconds", "tui.timeout_seconds") and rest:
                set_cli_config_value(
                    "tui.timeout_seconds", rest[0], workspace_path=self.workspace_path
                )
            elif sub in ("confirm", "confirm_commit") and rest:
                self._cmd_confirm(rest)
                return
            elif sub in ("auto-search", "auto_search", "auto_search_when_empty") and rest:
                set_cli_config_value(
                    "tui.auto_search_when_empty", rest[0], workspace_path=self.workspace_path
                )
            elif sub in ("executor-provider", "executor.provider") and rest:
                set_cli_config_value(
                    "executor.provider", rest[0], workspace_path=self.workspace_path
                )
            elif sub in ("executor-model", "executor.model") and rest:
                set_cli_config_value("executor.model", rest[0], workspace_path=self.workspace_path)
            elif sub in ("executor-effort", "executor.reasoning_effort") and rest:
                set_cli_config_value(
                    "executor.reasoning_effort", rest[0], workspace_path=self.workspace_path
                )
            elif sub in ("reviewer-provider", "reviewer.provider") and rest:
                set_cli_config_value(
                    "reviewer.provider", rest[0], workspace_path=self.workspace_path
                )
            elif sub in ("reviewer-model", "reviewer.model") and rest:
                set_cli_config_value("reviewer.model", rest[0], workspace_path=self.workspace_path)
            elif sub in ("reviewer-effort", "reviewer.reasoning_effort") and rest:
                set_cli_config_value(
                    "reviewer.reasoning_effort", rest[0], workspace_path=self.workspace_path
                )
            elif sub in ("workspace", "default_workspace") and rest:
                if rest[0].lower() in ("clear", "none", "off"):
                    unset_cli_config_value("default_workspace", workspace_path=self.workspace_path)
                else:
                    set_cli_config_value(
                        "default_workspace", rest[0], workspace_path=self.workspace_path
                    )
            else:
                self._render_settings_table()
                return
        except Exception as exc:
            self.console.print(f"[red]✘ Settings update failed: {exc}[/red]")
            return

        self._render_settings_table()

    def _run_interactive_settings_page(self) -> None:
        """Interactive full-screen keyboard settings center (/settings)."""
        if not sys.stdin.isatty() or not sys.stdout.isatty():
            self._render_settings_table()
            return
        try:
            run_settings_app(self)
        except OSError:
            self._render_settings_table()

    def _build_numbered_model_catalog(
        self, *, force_refresh: bool = True
    ) -> list[tuple[int, LiveModelEntry]]:
        entries = discover_live_model_catalog(
            workspace_path=self.workspace_path,
            include_cli_probe=True,
            force_refresh=force_refresh,
        )
        free_entries, paid_entries = split_live_model_catalog(entries)
        ordered = [*free_entries, *paid_entries]
        return [(idx, entry) for idx, entry in enumerate(ordered, start=1)]

    def _print_model_picker_summary(self, state: SettingsAppState) -> None:
        cfg = load_effective_cli_config(workspace_path=self.workspace_path)
        scope = "workspace" if self.workspace_path is not None else "user"
        if state.model_changed:
            target_roles = (
                ("executor", "reviewer") if state.model_target == "both" else (state.role,)
            )
            for r in target_roles:
                role_cfg = cfg.executor if r == "executor" else cfg.reviewer
                eff_note = (
                    f" [yellow]{role_cfg.reasoning_effort}[/yellow]"
                    if role_cfg.reasoning_effort
                    else ""
                )
                self.console.print(
                    f"[bold green]✔ Updated {r}[/bold green] -> "
                    f"[cyan]{role_cfg.provider}:{role_cfg.model}[/cyan]{eff_note} ({scope} scope)"
                )
            return
        self.console.print(
            f"[dim]Active Roles: Executor={cfg.executor.provider}:{cfg.executor.model} | "
            f"Reviewer={cfg.reviewer.provider}:{cfg.reviewer.model}[/dim]"
        )

    def _cmd_model(self, args: list[str]) -> None:
        if args and args[0].lower() in ("sync", "refresh"):
            args = args[1:]

        is_tty = sys.stdin.isatty() and sys.stdout.isatty()
        if is_tty:
            interactive_target: ModelTarget | None = None
            interactive_query = ""
            if not args:
                interactive_target = "executor"
            else:
                arg0 = args[0].strip().lower()
                if len(args) == 1 and arg0 in ("executor", "reviewer", "both"):
                    interactive_target = cast(ModelTarget, arg0)
                elif arg0 in ("search", "find"):
                    interactive_target = "executor"
                    interactive_query = " ".join(args[1:]).strip()
                elif (
                    arg0 in ("executor", "reviewer", "both")
                    and len(args) >= 2
                    and args[1].strip().lower() in ("search", "find")
                ):
                    interactive_target = cast(ModelTarget, arg0)
                    interactive_query = " ".join(args[2:]).strip()
                elif arg0 not in (
                    "executor",
                    "reviewer",
                    "both",
                    "list",
                    "show",
                    "all",
                    "free",
                    "paid",
                ):
                    interactive_target = "executor"
                    interactive_query = " ".join(args).strip()

            if interactive_target is not None:
                try:
                    picker_state = run_model_app(
                        self,
                        initial_target=interactive_target,
                        initial_query=interactive_query,
                    )
                except OSError:
                    pass
                else:
                    self._print_model_picker_summary(picker_state)
                    return

        cfg = load_effective_cli_config(workspace_path=self.workspace_path)
        catalog = self._build_numbered_model_catalog(force_refresh=True)
        catalog_statuses = get_last_catalog_statuses()
        failed_provs = [p for p, st in catalog_statuses.items() if st.source == "error"]

        filter_prov: str | None = None
        filter_tier: str | None = None
        filter_tokens: list[str] = []
        show_all = False
        render_table = False

        if not args:
            render_table = True
        else:
            arg0 = args[0].strip().lower()
            if len(args) == 1 and arg0 in ("list", "show"):
                render_table = True
            elif arg0 in ("search", "find"):
                filter_tokens = parse_model_search_tokens(" ".join(args[1:]))
                show_all = True
                render_table = True
            elif len(args) == 1 and arg0 == "all":
                show_all = True
                render_table = True
            elif len(args) == 1 and arg0 in ("free", "paid"):
                filter_tier = arg0
                show_all = True
                render_table = True
            elif len(args) == 1 and arg0 in VERIFIED_CAPABILITIES:
                filter_prov = arg0
                show_all = True
                render_table = True
            elif (
                arg0 in ("executor", "reviewer", "both")
                and len(args) >= 2
                and args[1].strip().lower() in ("search", "find")
            ):
                filter_tokens = parse_model_search_tokens(" ".join(args[2:]))
                show_all = True
                render_table = True
            elif arg0 not in ("executor", "reviewer", "both"):
                filter_tokens = parse_model_search_tokens(" ".join(args))
                show_all = True
                render_table = True

        if render_table:
            self.console.print(
                f"[bold]Active Roles:[/bold]  "
                f"Executor=[bold green]{cfg.executor.provider}:{cfg.executor.model}[/bold green]  |  "
                f"Reviewer=[bold magenta]{cfg.reviewer.provider}:{cfg.reviewer.model}[/bold magenta]"
            )
            self.console.print(
                "[bold cyan]Numbered Model Selector Catalog (/model <executor|reviewer|both> <# or provider:model>)[/bold cyan]"
            )
            if failed_provs:
                warn_msg = (
                    f"[yellow]⚠ 远端实时目录拉取失败（已拒绝混入过期本地缓存）: {', '.join(failed_provs)}[/yellow]"
                    if self.lang == "zh"
                    else f"[yellow]⚠ Live remote catalog fetch failed (stale local caches excluded): {', '.join(failed_provs)}[/yellow]"
                )
                self.console.print(warn_msg)

            matched = [
                (num, entry)
                for num, entry in catalog
                if (not filter_prov or entry.provider == filter_prov)
                and (not filter_tokens or match_live_model_entry(entry, filter_tokens))
            ]
            tiers_to_render = [filter_tier] if filter_tier else ["free", "paid"]
            for tier_name in tiers_to_render:
                tier_entries = [(num, e) for num, e in matched if e.tier == tier_name]
                if tier_name == "free":
                    grp_title = (
                        f"◆ 免费模型 (Free) — 共 {len(tier_entries)} 个"
                        if self.lang == "zh"
                        else f"◆ Free Models — {len(tier_entries)} total"
                    )
                else:
                    grp_title = (
                        f"◆ 付费模型 (Paid) — 共 {len(tier_entries)} 个"
                        if self.lang == "zh"
                        else f"◆ Paid Models — {len(tier_entries)} total"
                    )

                if not tier_entries:
                    empty_txt = (
                        f"  暂无{('免费' if tier_name == 'free' else '付费')}实时模型 — 请检查联网状态或通过 /auth key <provider> <api_key> 配置，或使用 /model <executor|reviewer> <provider>:<model>"
                        if self.lang == "zh"
                        else f"  No {tier_name} live models found — check network connectivity, run /auth key <provider> <api_key>, or use /model <executor|reviewer> <provider>:<model>"
                    )
                    self.console.print(f"[bold]{grp_title}[/bold]")
                    self.console.print(f"[dim]{empty_txt}[/dim]")
                    continue

                table = Table(title=grp_title, show_header=True)
                table.add_column("#", justify="right", style="bold yellow")
                table.add_column("Provider", style="cyan")
                table.add_column("Model ID", style="green")
                table.add_column("Reasoning Efforts", style="yellow")
                table.add_column("Active Role", style="bold")

                # Pin currently configured Executor/Reviewer models to the top of each tier table
                tier_entries = sorted(tier_entries, key=lambda pair: model_pin_rank(pair[1], cfg))
                visible_entries = tier_entries if show_all else tier_entries[:20]

                for num, entry in visible_entries:
                    roles: list[str] = []
                    if entry_matches_model_profile(
                        entry, cfg.executor.provider, cfg.executor.model
                    ):
                        e_tag = (
                            f" ({cfg.executor.reasoning_effort})"
                            if cfg.executor.reasoning_effort
                            else ""
                        )
                        roles.append(f"[green]EXECUTOR{e_tag}[/green]")
                    if entry_matches_model_profile(
                        entry, cfg.reviewer.provider, cfg.reviewer.model
                    ):
                        r_tag = (
                            f" ({cfg.reviewer.reasoning_effort})"
                            if cfg.reviewer.reasoning_effort
                            else ""
                        )
                        roles.append(f"[magenta]REVIEWER{r_tag}[/magenta]")
                    eff_cell = "/".join(entry.efforts) if entry.efforts else "-"
                    table.add_row(str(num), entry.provider, entry.model, eff_cell, " ".join(roles))
                if not show_all and len(tier_entries) > len(visible_entries):
                    hidden_cnt = len(tier_entries) - len(visible_entries)
                    more_msg = (
                        f"... 另有 {hidden_cnt} 个{('免费' if tier_name == 'free' else '付费')}模型 (输入 /model {tier_name} 或 /model all 查看全部)"
                        if self.lang == "zh"
                        else f"... +{hidden_cnt} more {tier_name} models (run '/model {tier_name}' or '/model all' to view all)"
                    )
                    table.add_row("...", "", f"[dim]{more_msg}[/dim]", "", "")
                self.console.print(table)
            hint_msg = (
                "[dim]快捷用法: [bold]/model[/bold] (交互搜索选择) | [bold]/model executor <#>[/bold] | "
                "[bold]/model search <关键词>[/bold] | [bold]/model free[/bold] / [bold]/model paid[/bold] | [bold]/settings[/bold][/dim]"
                if self.lang == "zh"
                else "[dim]Quick usage: [bold]/model[/bold] (interactive search picker) | [bold]/model executor <#>[/bold] | "
                "[bold]/model search <query>[/bold] | [bold]/model free[/bold] / [bold]/model paid[/bold] | [bold]/settings[/bold][/dim]"
            )
            self.console.print(hint_msg)
            return

        if len(args) < 2 or args[0].lower() not in ("executor", "reviewer", "both"):
            self.console.print(
                "[yellow]Usage: /model [list|all|free|paid|search <kw>|<provider>|<keyword>] OR /model <executor|reviewer|both> <# or provider:model>[/yellow]"
            )
            return

        role_arg = args[0].lower()
        spec_str = args[1].strip()
        scope = "workspace" if self.workspace_path is not None else "user"

        # Check if spec_str is a 1-based catalog number
        if spec_str.isdigit():
            choice_idx = int(spec_str)
            matched_num = [entry for num, entry in catalog if num == choice_idx]
            if not matched_num:
                self.console.print(
                    f"[red]Invalid model number '{choice_idx}'. Choose between 1 and {len(catalog)} (run /model to list).[/red]"
                )
                return
            prov = matched_num[0].provider
            mod = matched_num[0].model
        elif ":" in spec_str and spec_str.split(":", 1)[0].lower() in VERIFIED_CAPABILITIES:
            prov, mod = spec_str.split(":", 1)
            prov = prov.strip().lower()
            mod = mod.strip()
        else:
            prov = cfg.executor.provider if role_arg != "reviewer" else cfg.reviewer.provider
            mod = spec_str

        target_roles = ("executor", "reviewer") if role_arg == "both" else (role_arg,)
        try:
            if prov in VERIFIED_CAPABILITIES:
                known_effective = get_effective_provider_models(
                    prov,
                    workspace_path=self.workspace_path,
                    include_live_local=True,
                    include_cli_probe=(prov == "opencode"),
                )
                if mod not in known_effective:
                    register_custom_model(
                        prov, mod, workspace_path=self.workspace_path, scope=scope
                    )
            updated = cfg
            for r in target_roles:
                set_cli_config_value(
                    f"{r}.provider", prov, workspace_path=self.workspace_path, scope=scope
                )
                updated = set_cli_config_value(
                    f"{r}.model", mod, workspace_path=self.workspace_path, scope=scope
                )
        except Exception as exc:
            self.console.print(f"[red]Model config failed: {exc}[/red]")
            return

        for r in target_roles:
            role_cfg = updated.executor if r == "executor" else updated.reviewer
            self.console.print(
                f"[bold green]✔ Updated {r}[/bold green] -> [cyan]{role_cfg.provider}:{role_cfg.model}[/cyan] ({scope} scope)"
            )

    def _render_effort_table(self) -> None:
        cfg = load_effective_cli_config(workspace_path=self.workspace_path)
        is_zh = self.lang == "zh"
        title = (
            "模型推理强度配置 (/effort) — 双角色独立选择"
            if is_zh
            else "Model Reasoning Effort Configuration (/effort) — Independent Per-Role Picker"
        )
        table = Table(title=title, show_header=True, header_style="bold")
        table.add_column("角色 (Role)" if is_zh else "Role", style="cyan", no_wrap=True)
        table.add_column("当前模型 (Model)" if is_zh else "Model", style="green")
        table.add_column(
            "当前推理强度 (Current)" if is_zh else "Current Effort", style="bold yellow"
        )
        table.add_column(
            "可用推理强度 (Available)" if is_zh else "Available Efforts", style="white"
        )

        role_rows = (
            ("Executor (执行器)" if is_zh else "Executor", cfg.executor),
            ("Reviewer (评审器)" if is_zh else "Reviewer", cfg.reviewer),
        )
        for role_label, prof in role_rows:
            avail = discover_model_reasoning_efforts(prof.provider, prof.model)
            cur_eff = prof.reasoning_effort or "default"
            if avail:
                avail_txt = ", ".join(["default", *avail])
            else:
                avail_txt = (
                    "[dim](该模型无可配置推理强度)[/dim]"
                    if is_zh
                    else "[dim](not configurable for this model)[/dim]"
                )
            table.add_row(role_label, f"{prof.provider}:{prof.model}", cur_eff, avail_txt)

        self.console.print(table)
        hint_msg = (
            "[dim]快捷用法: [bold]/effort[/bold] (双栏交互选择) | "
            "[bold]/effort executor <档位|default>[/bold] | [bold]/effort reviewer <档位|default>[/bold] | "
            "[bold]/effort both <档位|default>[/bold][/dim]"
            if is_zh
            else "[dim]Quick usage: [bold]/effort[/bold] (interactive dual-role picker) | "
            "[bold]/effort executor <level|default>[/bold] | [bold]/effort reviewer <level|default>[/bold] | "
            "[bold]/effort both <level|default>[/bold][/dim]"
        )
        self.console.print(hint_msg)

    def _cmd_effort(self, args: list[str]) -> None:
        if not args:
            if sys.stdin.isatty() and sys.stdout.isatty():
                try:
                    run_effort_app(self, initial_role="executor")
                except OSError:
                    pass
            self._render_effort_table()
            return

        sub = args[0].strip().lower()
        rest = args[1:]
        if sub in ("show", "list"):
            self._render_effort_table()
            return

        if len(args) == 1 and sub in ("executor", "reviewer"):
            if sys.stdin.isatty() and sys.stdout.isatty():
                target_role: str = "executor" if sub == "executor" else "reviewer"
                try:
                    run_effort_app(
                        self,
                        initial_role="executor" if target_role == "executor" else "reviewer",
                    )
                except OSError:
                    pass
            self._render_effort_table()
            return

        if len(rest) >= 1 and sub in ("executor", "reviewer", "both"):
            level_arg = rest[0].strip()
            scope = "workspace" if self.workspace_path is not None else "user"
            target_roles = ("executor", "reviewer") if sub == "both" else (sub,)
            for r in target_roles:
                try:
                    updated = set_cli_config_value(
                        f"{r}.reasoning_effort",
                        level_arg,
                        workspace_path=self.workspace_path,
                        scope=scope,
                    )
                except Exception as exc:
                    self.console.print(
                        f"[red]✘ Failed to set {r} reasoning effort '{level_arg}': {exc}[/red]"
                    )
                    continue
                role_cfg = updated.executor if r == "executor" else updated.reviewer
                eff_disp = role_cfg.reasoning_effort or "default"
                self.console.print(
                    f"[bold green]✔ Updated {r} reasoning effort[/bold green] -> "
                    f"[cyan]{role_cfg.provider}:{role_cfg.model}[/cyan] [yellow]{eff_disp}[/yellow] ({scope} scope)"
                )
            return

        self.console.print(
            "[yellow]Usage: /effort [show | <executor|reviewer|both> [level|default]][/yellow]"
        )
        self._render_effort_table()

    def _cmd_auth(self, args: list[str]) -> None:
        sub = args[0].lower() if args else "status"
        rest = args[1:]

        if sub == "status":
            ov = build_auth_status_overview(workspace_path=self.workspace_path)
            table = Table(
                title="Dual-Track Authentication Status (CLI Subscriptions + API/Ollama)",
                show_header=True,
            )
            table.add_column("Provider", style="cyan")
            table.add_column("Track", style="magenta")
            table.add_column("Auth Status")
            table.add_column("Default Model", style="green")
            table.add_column("Endpoint / Binary", style="dim")
            table.add_column("Credential", style="yellow")
            for prov, rep in ov["providers"].items():
                a_st = rep["auth_status"]
                a_fmt = (
                    f"[green]{a_st}[/green]"
                    if a_st == "CONFIGURED"
                    else f"[yellow]{a_st}[/yellow]"
                    if a_st == "UNVERIFIED"
                    else f"[red]{a_st}[/red]"
                )
                ep_str = (
                    str(rep.get("base_url") or "-")
                    if rep.get("track") == "http_endpoint"
                    else str(rep.get("binary_path") or "-")
                )
                table.add_row(
                    prov,
                    str(rep.get("track", "")),
                    a_fmt,
                    str(rep.get("default_model") or "-"),
                    ep_str,
                    str(rep.get("masked_key") or "-"),
                )
            self.console.print(table)
            self.console.print(
                "[dim]Commands: /auth key [openrouter|opencode|cline|codex|api] <api_key> [base_url] [model] [role]  |  "
                "/auth ollama [model] [base_url] [role]  |  /auth login <codex|opencode|cline>  |  "
                "/auth logout <api|openrouter|ollama|opencode|cline|codex>[/dim]"
            )
        elif sub in ("key", "set-key") and rest:
            if len(rest) == 1 and rest[0].lower() in HTTP_API_PROVIDERS:
                target_prov = rest[0].lower()
                if not sys.stdin.isatty():
                    self.console.print(
                        "[yellow]Usage: /auth key <openrouter|opencode|cline|codex|api> <api_key> [base_url] [model] [role][/yellow]"
                    )
                    return
                self.flush_altscreen_viewport(reserve_bottom_lines=3)
                try:
                    api_key = getpass.getpass(f"API key for '{target_prov}': ").strip()
                except (EOFError, KeyboardInterrupt):
                    self.console.print("[yellow]Cancelled.[/yellow]")
                    return
                if not api_key:
                    self.console.print("[red]Auth key error: API key must not be empty.[/red]")
                    return
                base_url = PROVIDER_DEFAULT_BASE_URLS[target_prov]
                model = "gpt-4o-mini" if target_prov == "api" else None
                role = None
            elif len(rest) >= 2 and rest[0].lower() in HTTP_API_PROVIDERS:
                target_prov = rest[0].lower()
                api_key = rest[1]
                base_url = rest[2] if len(rest) > 2 else PROVIDER_DEFAULT_BASE_URLS[target_prov]
                model = (
                    rest[3] if len(rest) > 3 else ("gpt-4o-mini" if target_prov == "api" else None)
                )
                role = rest[4].lower() if len(rest) > 4 else None
            else:
                target_prov = "api"
                api_key = rest[0]
                base_url = rest[1] if len(rest) > 1 else PROVIDER_DEFAULT_BASE_URLS["api"]
                model = rest[2] if len(rest) > 2 else "gpt-4o-mini"
                role = rest[3].lower() if len(rest) > 3 else None
            try:
                cred = configure_api_endpoint(
                    api_key,
                    provider=target_prov,
                    base_url=base_url,
                    default_model=model,
                    workspace_path=self.workspace_path,
                    activate_role=role,
                )
            except Exception as exc:
                self.console.print(f"[red]Auth key error: {exc}[/red]")
                return
            masked_display = (
                "public (free-only)"
                if (cred.provider == "opencode" and cred.api_key == "public")
                else mask_api_key(cred.api_key)
            )
            model_part = (
                f", model=[green]{cred.default_model}[/green]" if cred.default_model else ""
            )
            self.console.print(
                f"[bold green]✔ Configured '{cred.provider}' endpoint[/bold green] "
                f"(url=[cyan]{cred.base_url}[/cyan], key=[yellow]{masked_display}[/yellow]{model_part})"
            )
        elif sub == "ollama":
            model = rest[0] if rest else "qwen2.5:14b"
            base_url = rest[1] if len(rest) > 1 else DEFAULT_OLLAMA_BASE_URL
            role = rest[2].lower() if len(rest) > 2 else None
            try:
                cred = configure_ollama_endpoint(
                    model,
                    base_url=base_url,
                    workspace_path=self.workspace_path,
                    activate_role=role,
                )
            except Exception as exc:
                self.console.print(f"[red]Ollama config error: {exc}[/red]")
                return
            self.console.print(
                f"[bold green]✔ Configured local 'ollama' endpoint[/bold green] "
                f"(url=[cyan]{cred.base_url}[/cyan], model=[green]{cred.default_model}[/green])"
            )
        elif sub == "login" and rest:
            try:
                code, cmd_str = self.run_outside_alt_screen(
                    lambda: launch_cli_provider_login(rest[0])
                )
                if code == 0:
                    self.console.print(
                        f"[bold green]✔ CLI login completed for '{rest[0]}'.[/bold green]"
                    )
                else:
                    self.console.print(
                        f"[yellow]Login command '{cmd_str}' exited with code {code}.[/yellow]"
                    )
            except Exception as exc:
                self.console.print(f"[red]CLI login failed: {exc}[/red]")
        elif sub == "logout" and rest:
            removed = remove_endpoint_credentials(rest[0])
            if removed:
                self.console.print(
                    f"[yellow]Removed stored credentials for '{rest[0].lower()}'.[/yellow]"
                )
            else:
                self.console.print(
                    f"[dim]No stored credentials found for '{rest[0].lower()}'.[/dim]"
                )
        else:
            self.console.print(
                "[yellow]Usage:\n"
                "  /auth status\n"
                "  /auth key [opencode|cline|codex|api] <api_key> [base_url] [model] [executor|reviewer|both]\n"
                "  /auth ollama [model] [base_url] [executor|reviewer|both]\n"
                "  /auth login <codex|opencode|cline>\n"
                "  /auth logout <api|ollama|opencode|cline|codex>[/yellow]"
            )
