"""Full-screen prompt_toolkit interactive settings center (/settings)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal, Protocol

from prompt_toolkit.application import Application
from prompt_toolkit.application.current import get_app
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.document import Document
from prompt_toolkit.filters import Condition
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent
from prompt_toolkit.layout import ConditionalContainer, HSplit, Layout, Window
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
from prompt_toolkit.layout.processors import (
    AfterInput,
    BeforeInput,
    ConditionalProcessor,
    HighlightSelectionProcessor,
)
from prompt_toolkit.styles import Style

from irh.application.cli_config import (
    SUPPORTED_PROVIDERS,
    CLIConfig,
    load_effective_cli_config,
    set_cli_config_value,
    unset_cli_config_value,
)
from irh.application.shell.terminal_io import (
    _display_width,
    _pad_or_trim_display,
    _trim_display,
    _trim_display_with_ellipsis,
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
    get_last_catalog_statuses,
    split_live_model_catalog,
)

SettingsView = Literal["main", "provider", "model", "effort"]
RoleName = Literal["executor", "reviewer"]
ModelTarget = Literal["executor", "reviewer", "both"]

_BUDGET_PRESETS: tuple[int, ...] = (4, 8, 12, 20, 30, 50)
_TIMEOUT_PRESETS: tuple[int, ...] = (120, 180, 300, 600, 900)

_SETTINGS_STYLE = Style.from_dict(
    {
        "title": "bold ansicyan",
        "separator": "ansibrightblack",
        "section": "bold #808080",
        "selected": "bg:ansicyan fg:ansiblack bold",
        "label": "ansicyan",
        "value": "ansigreen",
        "value-bold": "bold ansigreen",
        "hint": "ansiyellow",
        "status": "bold ansigreen",
        "dim": "#808080",
        "search-label": "bold ansiyellow",
        "placeholder": "#808080",
        "tab-active": "bg:ansicyan fg:ansiblack bold",
        "tab-inactive": "#808080",
        "empty": "ansiyellow",
        "match": "bold ansiyellow underline",
        "selected-match": "bg:ansicyan fg:ansiblack bold underline",
        "badge-exec": "bold ansigreen",
        "badge-rev": "bold ansimagenta",
        "badge-both": "bold ansiyellow",
    }
)


class SettingsSession(Protocol):
    """Minimal session interface required by the interactive settings application."""

    workspace_path: Path | None
    lang: str
    confirm_commit_enabled: bool

    def _persist_tui_setting(self, key: str, value: str) -> None: ...


def _fit_segments(
    segs: list[tuple[str, str]],
    max_width: int,
    *,
    ellipsis_style: str = "class:dim",
    pad_style: str | None = None,
) -> list[tuple[str, str]]:
    """Trim a single line of (style, text) pairs so display width is <= max_width."""
    if max_width <= 0:
        return []
    total = sum(_display_width(text) for _, text in segs)
    if total <= max_width:
        if pad_style is not None and total < max_width:
            return [*segs, (pad_style, " " * (max_width - total))]
        return segs
    if max_width == 1:
        return [(ellipsis_style, "…")]
    budget = max_width - 1
    out: list[tuple[str, str]] = []
    used = 0
    for style, text in segs:
        if used >= budget:
            break
        trimmed = _trim_display(text, budget - used)
        if trimmed:
            out.append((style, trimmed))
            used += _display_width(trimmed)
        if len(trimmed) < len(text):
            break
    out.append((ellipsis_style, "…"))
    if pad_style is not None:
        used_final = sum(_display_width(text) for _, text in out)
        if used_final < max_width:
            out.append((pad_style, " " * (max_width - used_final)))
    return out


def _append_line(
    fragments: list[tuple[str, str]],
    line_segs: list[tuple[str, str]],
    *,
    newline: bool = True,
) -> None:
    fragments.extend(line_segs)
    if newline:
        fragments.append(("", "\n"))


def _compute_scroll_top(
    cursor_pos: int, prev_scroll: int, visible_rows: int, total_rows: int
) -> int:
    """Keep cursor_pos visible within [scroll_top, scroll_top + visible_rows)."""
    if total_rows <= visible_rows or visible_rows <= 0:
        return 0
    scroll = max(0, min(prev_scroll, total_rows - visible_rows))
    if cursor_pos < scroll:
        scroll = cursor_pos
    elif cursor_pos >= scroll + visible_rows:
        scroll = cursor_pos - visible_rows + 1
    return max(0, min(scroll, total_rows - visible_rows))


def _entry_matches_profile(entry: LiveModelEntry, provider: str, model: str) -> bool:
    """Return True if a catalog entry corresponds to the configured provider/model."""
    return entry_matches_model_profile(entry, provider, model)


def _highlight_text_segments(
    text: str,
    base_style: str,
    match_style: str,
    tokens: list[str],
) -> list[tuple[str, str]]:
    """Split ``text`` into base and highlighted segments for matching search tokens."""
    if not text or not tokens:
        return [(base_style, text)] if text else []
    low = text.lower()
    if len(low) != len(text):
        return [(base_style, text)]
    spans: list[tuple[int, int]] = []
    for tok in tokens:
        if not tok:
            continue
        start = 0
        t_len = len(tok)
        while start < len(low):
            pos = low.find(tok, start)
            if pos == -1:
                break
            spans.append((pos, pos + t_len))
            start = pos + t_len
    if not spans:
        return [(base_style, text)]
    spans.sort()
    merged: list[tuple[int, int]] = []
    cur_start, cur_end = spans[0]
    for s, e in spans[1:]:
        if s <= cur_end:
            cur_end = max(cur_end, e)
        else:
            merged.append((cur_start, cur_end))
            cur_start, cur_end = s, e
    merged.append((cur_start, cur_end))

    out: list[tuple[str, str]] = []
    pos = 0
    for s, e in merged:
        if s > pos:
            out.append((base_style, text[pos:s]))
        out.append((match_style, text[s:e]))
        pos = e
    if pos < len(text):
        out.append((base_style, text[pos:]))
    return out


class SettingsAppState:
    """Stateful controller, live-catalog cache, and pure renderer for '/settings'."""

    def __init__(
        self,
        session: SettingsSession,
        *,
        standalone_model: bool = False,
        initial_target: ModelTarget = "executor",
    ) -> None:
        self.session = session
        self.standalone_model: bool = standalone_model
        self.model_target: ModelTarget = initial_target
        self.model_changed: bool = False
        self.effort_changed: bool = False
        self.selected_entry: LiveModelEntry | None = None
        self.view: SettingsView = "main"
        self.main_idx: int = 0
        self.main_scroll: int = 0
        self.role: RoleName = "reviewer" if initial_target == "reviewer" else "executor"
        self.provider_idx: int = 0
        self.provider_scroll: int = 0
        self.active_tier: Literal["free", "paid"] = "free"
        self.free_idx: int = 0
        self.free_scroll: int = 0
        self.paid_idx: int = 0
        self.paid_scroll: int = 0
        self.last_model_page_size: int = 10
        self.search_query: str = ""
        self.effort_idx: int = 0
        self.effort_scroll: int = 0
        self.status_message: str = ""

        self._cfg: CLIConfig = load_effective_cli_config(workspace_path=session.workspace_path)
        self._catalog: list[LiveModelEntry] = discover_live_model_catalog(
            workspace_path=session.workspace_path,
            include_cli_probe=True,
            force_refresh=True,
        )
        self._free_models, self._paid_models = split_live_model_catalog(self._catalog)
        self._efforts_cache: dict[tuple[str, str], list[str]] = {
            (e.provider, e.model): list(e.efforts) for e in self._catalog
        }

    @property
    def lang(self) -> str:
        return self.session.lang

    def _reload_cfg(self) -> None:
        self._cfg = load_effective_cli_config(workspace_path=self.session.workspace_path)

    def get_live_entries(self, provider: str) -> list[LiveModelEntry]:
        prov = provider.lower()
        return [e for e in self._catalog if e.provider == prov]

    def get_models(self, provider: str) -> list[str]:
        return [e.model for e in self.get_live_entries(provider)]

    def get_efforts(self, provider: str, model: str | None) -> list[str]:
        prov = provider.lower()
        mod = (model or "").strip()
        key = (prov, mod)
        if key in self._efforts_cache:
            return self._efforts_cache[key]
        if prov not in VERIFIED_CAPABILITIES:
            self._efforts_cache[key] = []
            return []
        effs = discover_model_reasoning_efforts(prov, mod or None)
        self._efforts_cache[key] = effs
        return effs

    def refresh_catalog(self) -> None:
        self._reload_cfg()
        self._catalog = discover_live_model_catalog(
            workspace_path=self.session.workspace_path,
            include_cli_probe=True,
            force_refresh=True,
        )
        self._free_models, self._paid_models = split_live_model_catalog(self._catalog)
        self._efforts_cache = {(e.provider, e.model): list(e.efforts) for e in self._catalog}
        free_filtered = self.filtered_tier_models("free")
        paid_filtered = self.filtered_tier_models("paid")
        self.free_idx = max(0, min(self.free_idx, len(free_filtered) - 1)) if free_filtered else 0
        self.paid_idx = max(0, min(self.paid_idx, len(paid_filtered) - 1)) if paid_filtered else 0
        self.status_message = (
            f"已刷新全量实时模型目录 (免费 {len(self._free_models)} 个 | 付费 {len(self._paid_models)} 个)"
            if self.lang == "zh"
            else f"Refreshed live model catalog ({len(self._free_models)} free | {len(self._paid_models)} paid)"
        )
        failed = [p for p, st in get_last_catalog_statuses().items() if st.source == "error"]
        if failed:
            self.status_message += (
                f" ⚠ 远端拉取失败: {', '.join(failed)}"
                if self.lang == "zh"
                else f" ⚠ Remote fetch failed: {', '.join(failed)}"
            )

    def refresh_main(self) -> None:
        self.refresh_catalog()

    def refresh_model_catalog(self) -> None:
        self.refresh_catalog()

    def main_items(self) -> list[tuple[str, str, str]]:
        cfg = self._cfg
        exec_efforts = self.get_efforts(cfg.executor.provider, cfg.executor.model)
        rev_efforts = self.get_efforts(cfg.reviewer.provider, cfg.reviewer.model)
        exec_models_cnt = len(self.get_models(cfg.executor.provider))
        rev_models_cnt = len(self.get_models(cfg.reviewer.provider))

        if self.lang == "zh":
            exec_eff_val = (
                f"{cfg.executor.reasoning_effort or '默认 (default)'}  [可选: {' / '.join(exec_efforts)}]"
                if exec_efforts
                else "该模型无可选思考强度 (不可调节)"
            )
            rev_eff_val = (
                f"{cfg.reviewer.reasoning_effort or '默认 (default)'}  [可选: {' / '.join(rev_efforts)}]"
                if rev_efforts
                else "该模型无可选思考强度 (不可调节)"
            )
            return [
                (
                    "1. 界面语言 (UI Language)",
                    "中文 (zh)" if self.lang == "zh" else "English (en)",
                    "按 Enter 或 ←/→ 切换中英文并持久保存（下次启动自动保持）",
                ),
                (
                    "2. 启动默认开启 LIVE 模式",
                    "开启 (ON)" if cfg.tui.live_on_startup else "关闭 (OFF)",
                    "下次启动 irh 时是否自动开启真实模型调用",
                ),
                (
                    "3. 单会话默认调用预算上限",
                    f"{cfg.tui.default_max_calls} 次",
                    "按 ←/→ 或 Enter 在 4 / 8 / 12 / 20 / 30 / 50 之间切换",
                ),
                (
                    "4. 入库前 StateDiff 预览确认",
                    "开启 (ON)" if self.session.confirm_commit_enabled else "关闭 (OFF)",
                    "通过 5 道质检后写入 SQLite 前是否弹出确认面板",
                ),
                (
                    "5. 空库提问自动联网检索资料",
                    "开启 (ON)" if cfg.tui.auto_search_when_empty else "关闭 (OFF)",
                    "工作区无资料时提问是否自动交由 AI Agent 自主检索与研究",
                ),
                (
                    "6. 执行器供应源 (Executor Provider)",
                    f"{cfg.executor.provider} (实时 {exec_models_cnt} 个)",
                    "按 Enter 打开供应源选择列表 (codex / opencode / cline / api / ollama)",
                ),
                (
                    "7. 执行器模型 (Executor Model)",
                    cfg.executor.model,
                    "按 Enter 打开免费 / 付费双栏实时模型选择器（支持实时搜索）",
                ),
                (
                    "8. 执行器思考强度 (Executor Effort)",
                    exec_eff_val,
                    (
                        f"按 Enter 从该模型支持的 {len(exec_efforts)} 个思考档位中选择: {', '.join(exec_efforts)}"
                        if exec_efforts
                        else "当前模型未提供可选思考强度档位（无需设置）"
                    ),
                ),
                (
                    "9. 评审器供应源 (Reviewer Provider)",
                    f"{cfg.reviewer.provider} (实时 {rev_models_cnt} 个)",
                    "按 Enter 打开供应源选择列表 (codex / opencode / cline / api / ollama)",
                ),
                (
                    "10. 评审器模型 (Reviewer Model)",
                    cfg.reviewer.model,
                    "按 Enter 打开免费 / 付费双栏实时模型选择器（支持实时搜索）",
                ),
                (
                    "11. 评审器思考强度 (Reviewer Effort)",
                    rev_eff_val,
                    (
                        f"按 Enter 从该模型支持的 {len(rev_efforts)} 个思考档位中选择: {', '.join(rev_efforts)}"
                        if rev_efforts
                        else "当前模型未提供可选思考强度档位（无需设置）"
                    ),
                ),
                (
                    "12. 默认启动工作区 (Default Workspace)",
                    cfg.default_workspace or "(未绑定)",
                    "按 Enter 将当前工作区设为默认工作区（或清除绑定）",
                ),
                (
                    "13. 单阶段最长等待时间 (Stage Timeout)",
                    f"{cfg.tui.timeout_seconds} 秒 ({cfg.tui.timeout_seconds // 60} 分钟)",
                    "按 ←/→ 或 Enter 在 120s / 180s / 300s / 600s / 900s 之间切换",
                ),
            ]

        exec_eff_val_en = (
            f"{cfg.executor.reasoning_effort or 'default'}  [available: {' / '.join(exec_efforts)}]"
            if exec_efforts
            else "(not configurable for this model)"
        )
        rev_eff_val_en = (
            f"{cfg.reviewer.reasoning_effort or 'default'}  [available: {' / '.join(rev_efforts)}]"
            if rev_efforts
            else "(not configurable for this model)"
        )
        return [
            (
                "1. UI Language",
                "English (en)" if self.lang == "en" else "中文 (zh)",
                "Press Enter or Left/Right to toggle & persist language",
            ),
            (
                "2. Default LIVE Mode on Startup",
                "ON" if cfg.tui.live_on_startup else "OFF",
                "Automatically enable live LLM execution when starting irh",
            ),
            (
                "3. Default Session Call Budget",
                f"{cfg.tui.default_max_calls} calls",
                "Press Left/Right or Enter to cycle (4 / 8 / 12 / 20 / 30 / 50)",
            ),
            (
                "4. Pre-Commit StateDiff Confirmation",
                "ON" if self.session.confirm_commit_enabled else "OFF",
                "Prompt with StateDiff preview before committing to State",
            ),
            (
                "5. Auto Web Search When Workspace Empty",
                "ON" if cfg.tui.auto_search_when_empty else "OFF",
                "Pass prompt to AI Agent for autonomous search & research when snapshots=0",
            ),
            (
                "6. Executor Provider",
                f"{cfg.executor.provider} ({exec_models_cnt} live)",
                "Press Enter to open Provider selection list",
            ),
            (
                "7. Executor Model",
                cfg.executor.model,
                "Press Enter to open Free / Paid live model catalog (type to search)",
            ),
            (
                "8. Executor Reasoning Effort",
                exec_eff_val_en,
                (
                    f"Press Enter to select from model's {len(exec_efforts)} supported efforts: {', '.join(exec_efforts)}"
                    if exec_efforts
                    else "Current model has no configurable reasoning effort levels"
                ),
            ),
            (
                "9. Reviewer Provider",
                f"{cfg.reviewer.provider} ({rev_models_cnt} live)",
                "Press Enter to open Provider selection list",
            ),
            (
                "10. Reviewer Model",
                cfg.reviewer.model,
                "Press Enter to open Free / Paid live model catalog (type to search)",
            ),
            (
                "11. Reviewer Reasoning Effort",
                rev_eff_val_en,
                (
                    f"Press Enter to select from model's {len(rev_efforts)} supported efforts: {', '.join(rev_efforts)}"
                    if rev_efforts
                    else "Current model has no configurable reasoning effort levels"
                ),
            ),
            (
                "12. Default Workspace on Startup",
                cfg.default_workspace or "(none)",
                "Press Enter to bind current workspace as default (or clear)",
            ),
            (
                "13. Per-Stage Execution Timeout",
                f"{cfg.tui.timeout_seconds}s ({cfg.tui.timeout_seconds // 60}m)",
                "Press Left/Right or Enter to cycle (120s / 180s / 300s / 600s / 900s)",
            ),
        ]

    def move_main(self, delta: int) -> None:
        self.main_idx = (self.main_idx + delta) % 13
        self.status_message = ""

    def mutate_item(self, item_idx: int, step: int) -> None:
        cfg = self._cfg
        providers = list(SUPPORTED_PROVIDERS)
        self.status_message = ""

        if item_idx == 0:
            self.session.lang = "en" if self.session.lang == "zh" else "zh"
            self.session._persist_tui_setting("tui.lang", self.session.lang)
        elif item_idx == 1:
            new_val = not cfg.tui.live_on_startup
            self.session._persist_tui_setting("tui.live_on_startup", "on" if new_val else "off")
            if new_val:
                os.environ["IRH_REAL_EXECUTION"] = "1"
                get_real_call_ledger(
                    workspace_path=self.session.workspace_path,
                    max_calls=cfg.tui.default_max_calls,
                )
            else:
                os.environ.pop("IRH_REAL_EXECUTION", None)
        elif item_idx == 2:
            cur = cfg.tui.default_max_calls
            cur_pos = _BUDGET_PRESETS.index(cur) if cur in _BUDGET_PRESETS else 2
            next_val = _BUDGET_PRESETS[(cur_pos + step) % len(_BUDGET_PRESETS)]
            self.session._persist_tui_setting("tui.default_max_calls", str(next_val))
            get_real_call_ledger(workspace_path=self.session.workspace_path, max_calls=next_val)
        elif item_idx == 3:
            self.session.confirm_commit_enabled = not self.session.confirm_commit_enabled
            self.session._persist_tui_setting(
                "tui.confirm_commit", "on" if self.session.confirm_commit_enabled else "off"
            )
        elif item_idx == 4:
            new_auto = not cfg.tui.auto_search_when_empty
            self.session._persist_tui_setting(
                "tui.auto_search_when_empty", "on" if new_auto else "off"
            )
        elif item_idx in (5, 8):
            role = "executor" if item_idx == 5 else "reviewer"
            cur_p = cfg.executor.provider if role == "executor" else cfg.reviewer.provider
            p_pos = providers.index(cur_p) if cur_p in providers else 0
            next_p = providers[(p_pos + step) % len(providers)]
            self.session._persist_tui_setting(f"{role}.provider", next_p)
        elif item_idx in (6, 9):
            role = "executor" if item_idx == 6 else "reviewer"
            prof = cfg.executor if role == "executor" else cfg.reviewer
            models = self.get_models(prof.provider)
            if models:
                m_pos = models.index(prof.model) if prof.model in models else 0
                next_m = models[(m_pos + step) % len(models)]
                self.session._persist_tui_setting(f"{role}.model", next_m)
            else:
                self.status_message = (
                    f"供应源 [{prof.provider}] 暂无实时模型，请按 Enter 打开实时目录或按 Ctrl+R 刷新"
                    if self.lang == "zh"
                    else f"Provider [{prof.provider}] has no live models — press Enter or Ctrl+R to refresh"
                )
        elif item_idx in (7, 10):
            role = "executor" if item_idx == 7 else "reviewer"
            prof = cfg.executor if role == "executor" else cfg.reviewer
            avail_e = self.get_efforts(prof.provider, prof.model)
            if avail_e:
                opts_e: list[str] = ["default", *avail_e]
                cur_e = prof.reasoning_effort or "default"
                e_pos = opts_e.index(cur_e) if cur_e in opts_e else 0
                next_e = opts_e[(e_pos + step) % len(opts_e)]
                self.session._persist_tui_setting(f"{role}.reasoning_effort", next_e)
            else:
                self.status_message = (
                    f"当前模型 {prof.provider}:{prof.model} 无可选思考强度档位"
                    if self.lang == "zh"
                    else f"Model {prof.provider}:{prof.model} has no configurable reasoning effort"
                )
        elif item_idx == 11:
            if cfg.default_workspace:
                try:
                    unset_cli_config_value(
                        "default_workspace", workspace_path=self.session.workspace_path
                    )
                except Exception:
                    pass
            elif self.session.workspace_path is not None:
                self.session._persist_tui_setting(
                    "default_workspace", str(self.session.workspace_path)
                )
            else:
                self.status_message = (
                    "当前未挂载工作区，无法绑定默认启动工作区"
                    if self.lang == "zh"
                    else "No active workspace mounted to bind as default"
                )
        elif item_idx == 12:
            cur_t = cfg.tui.timeout_seconds
            t_pos = _TIMEOUT_PRESETS.index(cur_t) if cur_t in _TIMEOUT_PRESETS else 2
            next_t = _TIMEOUT_PRESETS[(t_pos + step) % len(_TIMEOUT_PRESETS)]
            self.session._persist_tui_setting("tui.timeout_seconds", str(next_t))

        self._reload_cfg()

    def open_provider(self, role: RoleName) -> None:
        self.role = role
        cur_prov = (
            self._cfg.executor.provider if role == "executor" else self._cfg.reviewer.provider
        )
        self.provider_idx = (
            SUPPORTED_PROVIDERS.index(cur_prov) if cur_prov in SUPPORTED_PROVIDERS else 0
        )
        self.provider_scroll = 0
        self.status_message = ""
        self.view = "provider"

    def move_provider(self, delta: int) -> None:
        self.provider_idx = (self.provider_idx + delta) % len(SUPPORTED_PROVIDERS)

    def confirm_provider(self) -> str:
        chosen_p = SUPPORTED_PROVIDERS[self.provider_idx]
        self.session._persist_tui_setting(f"{self.role}.provider", chosen_p)
        self._reload_cfg()
        return chosen_p

    def open_model(
        self,
        role: RoleName,
        initial_provider: str | None = None,
        *,
        target: ModelTarget | None = None,
        initial_query: str = "",
        initial_tier: Literal["free", "paid"] | None = None,
    ) -> None:
        self.role = role
        self.model_target = target if target is not None else role
        self.search_query = ""
        self.free_scroll = 0
        self.paid_scroll = 0
        self.status_message = ""
        self.reset_model_cursor_to_active(initial_provider=initial_provider)
        if initial_tier in ("free", "paid"):
            self.active_tier = initial_tier
        if initial_query.strip():
            self.set_search_query(initial_query)
        self.view = "model"

    def cycle_model_target(self) -> None:
        order: tuple[ModelTarget, ...] = ("executor", "reviewer", "both")
        nxt = order[(order.index(self.model_target) + 1) % len(order)]
        self.model_target = nxt
        self.role = "reviewer" if nxt == "reviewer" else "executor"
        self.status_message = ""

    def reset_model_cursor_to_active(self, initial_provider: str | None = None) -> None:
        free_list = self.filtered_tier_models("free")
        paid_list = self.filtered_tier_models("paid")
        self.free_scroll = 0
        self.paid_scroll = 0

        if initial_provider is not None:
            p_low = initial_provider.lower()
            for idx, entry in enumerate(free_list):
                if entry.provider == p_low:
                    self.active_tier = "free"
                    self.free_idx = idx
                    self.paid_idx = 0
                    return
            for idx, entry in enumerate(paid_list):
                if entry.provider == p_low:
                    self.active_tier = "paid"
                    self.paid_idx = idx
                    self.free_idx = 0
                    return
        else:
            prof = self._cfg.executor if self.role == "executor" else self._cfg.reviewer
            for idx, entry in enumerate(free_list):
                if _entry_matches_profile(entry, prof.provider, prof.model):
                    self.active_tier = "free"
                    self.free_idx = idx
                    self.paid_idx = 0
                    return
            for idx, entry in enumerate(paid_list):
                if _entry_matches_profile(entry, prof.provider, prof.model):
                    self.active_tier = "paid"
                    self.paid_idx = idx
                    self.free_idx = 0
                    return

        self.free_idx = 0
        self.paid_idx = 0
        if free_list:
            self.active_tier = "free"
        elif paid_list:
            self.active_tier = "paid"
        else:
            self.active_tier = "free"

    def set_search_query(self, query: str) -> None:
        if query == self.search_query:
            return
        self.search_query = query
        self.free_idx = 0
        self.free_scroll = 0
        self.paid_idx = 0
        self.paid_scroll = 0
        self.status_message = ""
        cur_list = self.filtered_tier_models(self.active_tier)
        other_tier: Literal["free", "paid"] = "paid" if self.active_tier == "free" else "free"
        other_list = self.filtered_tier_models(other_tier)
        if len(cur_list) == 0 and len(other_list) > 0:
            self.active_tier = other_tier

    def filtered_tier_models(self, tier: Literal["free", "paid"]) -> list[LiveModelEntry]:
        source = self._free_models if tier == "free" else self._paid_models
        tokens = parse_model_search_tokens(self.search_query)
        matched = (
            [e for e in source if match_live_model_entry(e, tokens)] if tokens else list(source)
        )
        matched.sort(key=lambda e: model_pin_rank(e, self._cfg))
        return matched

    def toggle_tier(self) -> None:
        self.active_tier = "paid" if self.active_tier == "free" else "free"
        self.status_message = ""

    def move_model(self, delta: int) -> None:
        filtered = self.filtered_tier_models(self.active_tier)
        if not filtered:
            if self.active_tier == "free":
                self.free_idx = 0
            else:
                self.paid_idx = 0
            return
        if self.active_tier == "free":
            self.free_idx = (self.free_idx + delta) % len(filtered)
        else:
            self.paid_idx = (self.paid_idx + delta) % len(filtered)
        self.status_message = ""

    def page_model(self, direction: int) -> None:
        filtered = self.filtered_tier_models(self.active_tier)
        if not filtered:
            if self.active_tier == "free":
                self.free_idx = 0
            else:
                self.paid_idx = 0
            return
        step = max(1, min(10, self.last_model_page_size))
        if self.active_tier == "free":
            self.free_idx = max(0, min(len(filtered) - 1, self.free_idx + direction * step))
        else:
            self.paid_idx = max(0, min(len(filtered) - 1, self.paid_idx + direction * step))
        self.status_message = ""

    def confirm_model(self) -> Literal["effort", "main"] | None:
        filtered = self.filtered_tier_models(self.active_tier)
        if not filtered:
            self.status_message = (
                "当前栏无匹配模型，请修改搜索词或按 Tab 切换免费/付费栏"
                if self.lang == "zh"
                else "No matching models in active column — edit search or press Tab to switch Free/Paid"
            )
            return None
        cur_idx = self.free_idx if self.active_tier == "free" else self.paid_idx
        idx = max(0, min(cur_idx, len(filtered) - 1))
        entry = filtered[idx]
        target_roles: tuple[RoleName, ...] = (
            ("executor", "reviewer") if self.model_target == "both" else (self.role,)
        )
        if self.standalone_model:
            scope = "workspace" if self.session.workspace_path is not None else "user"
            try:
                for r in target_roles:
                    set_cli_config_value(
                        f"{r}.provider",
                        entry.provider,
                        workspace_path=self.session.workspace_path,
                        scope=scope,
                    )
                    set_cli_config_value(
                        f"{r}.model",
                        entry.model,
                        workspace_path=self.session.workspace_path,
                        scope=scope,
                    )
            except Exception as exc:
                self.status_message = f"✘ {exc}"
                return None
        else:
            for r in target_roles:
                self.session._persist_tui_setting(f"{r}.provider", entry.provider)
                self.session._persist_tui_setting(f"{r}.model", entry.model)
        self.model_changed = True
        self.selected_entry = entry
        self._reload_cfg()
        self.status_message = ""
        if self.get_efforts(entry.provider, entry.model):
            self.open_effort(self.role)
            return "effort"
        if not self.standalone_model:
            self.view = "main"
        return "main"

    def effort_options(self) -> list[tuple[str, str]]:
        prof = self._cfg.executor if self.role == "executor" else self._cfg.reviewer
        avail = self.get_efforts(prof.provider, prof.model)
        if not avail:
            return []
        options: list[tuple[str, str]] = [
            (
                "default",
                "默认 (不显式覆盖，使用模型自身默认思考强度)"
                if self.lang == "zh"
                else "default (use model's built-in default reasoning effort)",
            )
        ]
        for eff in avail:
            options.append(
                (
                    eff,
                    f"思考强度档位: {eff} (模型原生支持)"
                    if self.lang == "zh"
                    else f"Reasoning effort level: {eff} (model-supported)",
                )
            )
        return options

    def open_effort(self, role: RoleName) -> bool:
        self.role = role
        prof = self._cfg.executor if role == "executor" else self._cfg.reviewer
        avail = self.get_efforts(prof.provider, prof.model)
        if not avail:
            self.status_message = (
                f"当前模型 {prof.provider}:{prof.model} 无可选思考强度档位"
                if self.lang == "zh"
                else f"Model {prof.provider}:{prof.model} has no configurable reasoning effort levels"
            )
            return False
        cur_val = prof.reasoning_effort or "default"
        opt_keys = ["default", *avail]
        self.effort_idx = opt_keys.index(cur_val) if cur_val in opt_keys else 0
        self.effort_scroll = 0
        self.status_message = ""
        self.view = "effort"
        return True

    def move_effort(self, delta: int) -> None:
        opts = self.effort_options()
        if not opts:
            self.effort_idx = 0
            return
        self.effort_idx = (self.effort_idx + delta) % len(opts)

    def confirm_effort(self) -> bool:
        opts = self.effort_options()
        if opts and 0 <= self.effort_idx < len(opts):
            chosen_eff = opts[self.effort_idx][0]
            target_roles: tuple[RoleName, ...] = (
                ("executor", "reviewer") if self.model_target == "both" else (self.role,)
            )
            if self.standalone_model:
                scope = "workspace" if self.session.workspace_path is not None else "user"
                try:
                    for r in target_roles:
                        set_cli_config_value(
                            f"{r}.reasoning_effort",
                            chosen_eff,
                            workspace_path=self.session.workspace_path,
                            scope=scope,
                        )
                except Exception as exc:
                    self.status_message = f"✘ {exc}"
                    return False
            else:
                for r in target_roles:
                    self.session._persist_tui_setting(f"{r}.reasoning_effort", chosen_eff)
            self.effort_changed = True
            self._reload_cfg()
        self.status_message = ""
        if not self.standalone_model:
            self.view = "main"
        return True

    def back_to_main(self) -> None:
        self.status_message = ""
        self.view = "main"

    # ------------------------------------------------------------------
    # Pure width-safe FormattedText rendering
    # ------------------------------------------------------------------

    def render_main(self, cols: int, rows: int) -> FormattedText:
        cols = max(24, int(cols))
        rows = max(8, int(rows))
        items = self.main_items()
        is_zh = self.lang == "zh"

        hdr_title = (
            "⚙ IRH 持久化设置中心 (/settings) — 所有修改实时保存至 ~/.config/irh/config.json"
            if is_zh
            else "⚙ IRH Persistent Settings (/settings) — Auto-saved to ~/.config/irh/config.json"
        )
        rule_line: list[tuple[str, str]] = [("class:separator", "─" * cols)]

        sections: list[tuple[str, range]] = (
            [
                ("通用与运行", range(0, 5)),
                ("执行器与评审器", range(5, 11)),
                ("工作区与超时", range(11, 13)),
            ]
            if is_zh
            else [
                ("General & Runtime", range(0, 5)),
                ("Executor & Reviewer", range(5, 11)),
                ("Workspace & Timeout", range(11, 13)),
            ]
        )

        label_w = max(18, min(38, cols // 2 - 2))
        logical_rows: list[tuple[int | None, list[tuple[str, str]]]] = []
        cursor_row_pos = 0

        for sec_title, idx_range in sections:
            logical_rows.append((None, _fit_segments([("class:section", f"  {sec_title}")], cols)))
            for item_idx in idx_range:
                label, val, _ = items[item_idx]
                lbl_pad = _pad_or_trim_display(label, label_w)
                if item_idx == self.main_idx:
                    cursor_row_pos = len(logical_rows)
                    row_segs = _fit_segments(
                        [("class:selected", f"  > {lbl_pad} │ {val} ")],
                        cols,
                        ellipsis_style="class:selected",
                        pad_style="class:selected",
                    )
                else:
                    row_segs = _fit_segments(
                        [
                            ("", "    "),
                            ("class:label", lbl_pad),
                            ("class:dim", " │ "),
                            ("class:value-bold", val),
                        ],
                        cols,
                    )
                logical_rows.append((item_idx, row_segs))

        # Fixed chrome: header (1) + top rule (1) + hint line (1) + bottom rule (1) + footer (1)
        list_height = max(3, rows - 5)
        self.main_scroll = _compute_scroll_top(
            cursor_row_pos, self.main_scroll, list_height, len(logical_rows)
        )
        # Keep section header visible when cursor sits on the very first item of that section.
        if self.main_scroll > 0 and logical_rows[self.main_scroll - 1][0] is None:
            if cursor_row_pos - (self.main_scroll - 1) < list_height:
                self.main_scroll -= 1
        visible_rows = logical_rows[self.main_scroll : self.main_scroll + list_height]

        active_hint = self.status_message or items[self.main_idx][2]
        hint_style = "class:status" if self.status_message else "class:hint"
        hint_line = _fit_segments([(hint_style, f"  ↳ {active_hint}")], cols)

        footer_txt = (
            " 操作: [↑/↓/j/k] 选择 | [Enter/←/→] 修改 | [r/Ctrl+R] 刷新缓存 | [Esc/q] 退出"
            if is_zh
            else " Keys: [Up/Down/j/k] Select | [Enter/Left/Right] Edit | [r/Ctrl+R] Refresh | [Esc/q] Exit"
        )

        out: list[tuple[str, str]] = []
        _append_line(out, _fit_segments([("class:title", hdr_title)], cols))
        _append_line(out, rule_line)
        for _, row_segs in visible_rows:
            _append_line(out, row_segs)
        _append_line(out, hint_line)
        _append_line(out, rule_line)
        _append_line(out, _fit_segments([("class:dim", footer_txt)], cols), newline=False)
        return FormattedText(out)

    def render_provider(self, cols: int, rows: int) -> FormattedText:
        cols = max(24, int(cols))
        rows = max(8, int(rows))
        is_zh = self.lang == "zh"
        cur_prov = (
            self._cfg.executor.provider if self.role == "executor" else self._cfg.reviewer.provider
        )
        role_zh = "执行器 (Executor)" if self.role == "executor" else "评审器 (Reviewer)"
        role_en = "Executor" if self.role == "executor" else "Reviewer"

        hdr = (
            f"⚙ 选择{role_zh}供应源 — 按 ↑/↓ 选择，Enter 确认并进入模型列表，Esc 返回"
            if is_zh
            else f"⚙ Select {role_en} Provider — Up/Down select, Enter confirm & pick model, Esc back"
        )
        rule_line: list[tuple[str, str]] = [("class:separator", "─" * cols)]

        prov_rows: list[list[tuple[str, str]]] = []
        for idx, p_name in enumerate(SUPPORTED_PROVIDERS):
            live_entries = self.get_live_entries(p_name)
            m_cnt = len(live_entries)
            free_cnt = sum(1 for e in live_entries if e.tier == "free")
            paid_cnt = m_cnt - free_cnt
            is_cur = p_name == cur_prov
            badge = " [当前]" if (is_cur and is_zh) else (" [CURRENT]" if is_cur else "")
            desc = (
                f"实时 {m_cnt} 个模型 (免费 {free_cnt} / 付费 {paid_cnt}){badge}"
                if is_zh
                else f"{m_cnt} live models ({free_cnt} free / {paid_cnt} paid){badge}"
            )
            p_pad = _pad_or_trim_display(p_name, 12)
            if idx == self.provider_idx:
                prov_rows.append(
                    _fit_segments(
                        [("class:selected", f"  > {p_pad} │ {desc} ")],
                        cols,
                        ellipsis_style="class:selected",
                        pad_style="class:selected",
                    )
                )
            else:
                prov_rows.append(
                    _fit_segments(
                        [
                            ("", "    "),
                            ("class:title", p_pad),
                            ("class:dim", " │ "),
                            ("class:value", desc),
                        ],
                        cols,
                    )
                )

        list_height = max(2, rows - 4)
        self.provider_scroll = _compute_scroll_top(
            self.provider_idx, self.provider_scroll, list_height, len(prov_rows)
        )
        visible = prov_rows[self.provider_scroll : self.provider_scroll + list_height]
        ftr = (
            " 操作: [↑/↓/j/k] 选择 | [Enter] 确认并进入模型列表 | [Esc/q] 返回主设置"
            if is_zh
            else " Keys: [Up/Down/j/k] Select | [Enter] Confirm & Pick Model | [Esc/q] Back"
        )

        out: list[tuple[str, str]] = []
        _append_line(out, _fit_segments([("class:title", hdr)], cols))
        _append_line(out, rule_line)
        for r_segs in visible:
            _append_line(out, r_segs)
        _append_line(out, rule_line)
        _append_line(out, _fit_segments([("class:dim", ftr)], cols), newline=False)
        return FormattedText(out)

    def render_model_header(self, cols: int) -> FormattedText:
        cols = max(24, int(cols))
        is_zh = self.lang == "zh"
        if self.standalone_model:
            target_zh = {
                "executor": "执行器 (Executor)",
                "reviewer": "评审器 (Reviewer)",
                "both": "双角色 (Executor+Reviewer)",
            }[self.model_target]
            target_en = {
                "executor": "Executor",
                "reviewer": "Reviewer",
                "both": "Executor + Reviewer",
            }[self.model_target]
            hdr = (
                f"⚙ 选择{target_zh}模型 (/model) — 实时搜索选择 (Tab 切栏，Ctrl+T 切角色)"
                if is_zh
                else f"⚙ Select {target_en} Model (/model) — Live Search (Tab column, Ctrl+T role)"
            )
            return FormattedText(_fit_segments([("class:title", hdr)], cols))
        role_zh = "执行器 (Executor)" if self.role == "executor" else "评审器 (Reviewer)"
        role_en = "Executor" if self.role == "executor" else "Reviewer"
        hdr = (
            f"⚙ 选择{role_zh}模型 — 免费 / 付费实时分栏 (Tab 切栏，输入搜索过滤)"
            if is_zh
            else f"⚙ Select {role_en} Model — Free / Paid Live Catalog (Tab switch, type to filter)"
        )
        return FormattedText(_fit_segments([("class:title", hdr)], cols))

    def _render_model_column_bar(self, cols: int) -> list[tuple[str, str]]:
        is_zh = self.lang == "zh"
        free_cnt = len(self.filtered_tier_models("free"))
        paid_cnt = len(self.filtered_tier_models("paid"))
        free_total = len(self._free_models)
        paid_total = len(self._paid_models)
        has_query = bool(self.search_query.strip())
        free_disp = f"{free_cnt}/{free_total}" if has_query else f"{free_cnt}"
        paid_disp = f"{paid_cnt}/{paid_total}" if has_query else f"{paid_cnt}"

        free_active = self.active_tier == "free"
        f_icon = "●" if free_active else "○"
        p_icon = "○" if free_active else "●"
        f_style = "class:tab-active" if free_active else "class:tab-inactive"
        p_style = "class:tab-inactive" if free_active else "class:tab-active"

        if cols >= 100:
            left_w = (cols - 1) // 2
            right_w = cols - 1 - left_w
            f_txt = (
                f" {f_icon} 免费模型 (Free: {free_disp})"
                if is_zh
                else f" {f_icon} Free Models ({free_disp})"
            )
            p_txt = (
                f" {p_icon} 付费模型 (Paid: {paid_disp})"
                if is_zh
                else f" {p_icon} Paid Models ({paid_disp})"
            )
            left_segs = _fit_segments(
                [(f_style, f_txt)], left_w, ellipsis_style=f_style, pad_style=f_style
            )
            right_segs = _fit_segments(
                [(p_style, p_txt)], right_w, ellipsis_style=p_style, pad_style=p_style
            )
            return [*left_segs, ("class:separator", "│"), *right_segs]

        f_txt = f" {f_icon} 免费 ({free_disp}) " if is_zh else f" {f_icon} Free ({free_disp}) "
        p_txt = f" {p_icon} 付费 ({paid_disp}) " if is_zh else f" {p_icon} Paid ({paid_disp}) "
        tab_segs = [
            ("", " "),
            (f_style, f_txt),
            ("", "  "),
            (p_style, p_txt),
        ]
        return _fit_segments(tab_segs, cols)

    def _format_catalog_entry_row(
        self,
        entry: LiveModelEntry,
        pane_w: int,
        *,
        is_cursor: bool,
        is_executor: bool = False,
        is_reviewer: bool = False,
        pad_to_width: bool,
    ) -> list[tuple[str, str]]:
        prefix = " > " if is_cursor else "   "
        prov_pad = _pad_or_trim_display(entry.provider, 8)
        is_zh = self.lang == "zh"
        role_tag = ""
        role_style = ""
        if is_executor and is_reviewer:
            role_tag = (" ★[执行+审计]" if is_zh else " ★[EXEC+REV]") if pane_w >= 56 else " ★[E+R]"
            role_style = "class:badge-both"
        elif is_executor:
            role_tag = (
                (" ★[执行]" if is_zh else " ★[EXEC]") if pane_w >= (44 if is_zh else 46) else " ★E"
            )
            role_style = "class:badge-exec"
        elif is_reviewer:
            role_tag = (
                (" ★[审计]" if is_zh else " ★[REV]") if pane_w >= (44 if is_zh else 46) else " ★R"
            )
            role_style = "class:badge-rev"
        pass_tag = ""
        if (
            entry.provider == "cline"
            and (entry.billing == "subscription" or entry.model.startswith("cline-pass/"))
            and pane_w >= 40
        ):
            rem_pass = (
                pane_w
                - _display_width(prefix)
                - _display_width(prov_pad)
                - 1
                - _display_width(role_tag)
                - len(" [pass]")
                - 1
            )
            if rem_pass >= 14:
                pass_tag = " [pass]"
        eff_tag = ""
        if entry.efforts and pane_w >= 46:
            cand_eff = f" [{'/'.join(entry.efforts)}]"
            if _display_width(cand_eff) > 14:
                cand_eff = f" [{len(entry.efforts)}e]"
            rem = (
                pane_w
                - _display_width(prefix)
                - _display_width(prov_pad)
                - 1
                - _display_width(pass_tag)
                - _display_width(role_tag)
                - _display_width(cand_eff)
                - 1
            )
            if rem >= 16:
                eff_tag = cand_eff

        model_w = max(
            8,
            pane_w
            - _display_width(prefix)
            - _display_width(prov_pad)
            - 1
            - _display_width(pass_tag)
            - _display_width(role_tag)
            - _display_width(eff_tag)
            - (1 if is_cursor else 0),
        )
        mod_str = _trim_display_with_ellipsis(entry.model, model_w)
        tokens = parse_model_search_tokens(self.search_query)
        if is_cursor:
            if tokens:
                cursor_segs: list[tuple[str, str]] = [
                    ("class:selected", prefix),
                    *_highlight_text_segments(
                        prov_pad, "class:selected", "class:selected-match", tokens
                    ),
                    ("class:selected", " "),
                    *_highlight_text_segments(
                        mod_str, "class:selected", "class:selected-match", tokens
                    ),
                    ("class:selected", f"{pass_tag}{eff_tag}{role_tag} "),
                ]
            else:
                cursor_segs = [
                    (
                        "class:selected",
                        f"{prefix}{prov_pad} {mod_str}{pass_tag}{eff_tag}{role_tag} ",
                    )
                ]
            return _fit_segments(
                cursor_segs,
                pane_w,
                ellipsis_style="class:selected",
                pad_style="class:selected",
            )
        segs: list[tuple[str, str]] = [
            ("", prefix),
            *_highlight_text_segments(prov_pad, "class:label", "class:match", tokens),
            ("", " "),
            *_highlight_text_segments(mod_str, "class:value-bold", "class:match", tokens),
        ]
        if pass_tag:
            segs.append(("class:hint", pass_tag))
        if eff_tag:
            segs.append(("class:dim", eff_tag))
        if role_tag:
            segs.append((role_style, role_tag))
        return _fit_segments(segs, pane_w, pad_style="" if pad_to_width else None)

    def render_model_body(self, cols: int, rows: int) -> FormattedText:
        cols = max(24, int(cols))
        rows = max(8, int(rows))
        is_zh = self.lang == "zh"

        def _role_flags(entry: LiveModelEntry) -> tuple[bool, bool]:
            return (
                _entry_matches_profile(
                    entry, self._cfg.executor.provider, self._cfg.executor.model
                ),
                _entry_matches_profile(
                    entry, self._cfg.reviewer.provider, self._cfg.reviewer.model
                ),
            )

        free_list = self.filtered_tier_models("free")
        paid_list = self.filtered_tier_models("paid")
        total_catalog = len(self._free_models) + len(self._paid_models)

        # Chrome: 2 top lines (title + search) + 5 body chrome (col_header/tabs + top_sep + status/page + bot_sep + footer)
        page_size = max(3, rows - 7)
        self.last_model_page_size = page_size
        rule_line: list[tuple[str, str]] = [("class:separator", "─" * cols)]

        if free_list:
            self.free_idx = max(0, min(self.free_idx, len(free_list) - 1))
            self.free_scroll = _compute_scroll_top(
                self.free_idx, self.free_scroll, page_size, len(free_list)
            )
        else:
            self.free_idx = 0
            self.free_scroll = 0

        if paid_list:
            self.paid_idx = max(0, min(self.paid_idx, len(paid_list) - 1))
            self.paid_scroll = _compute_scroll_top(
                self.paid_idx, self.paid_scroll, page_size, len(paid_list)
            )
        else:
            self.paid_idx = 0
            self.paid_scroll = 0

        out: list[tuple[str, str]] = []
        _append_line(out, self._render_model_column_bar(cols))

        if cols >= 100:
            left_w = (cols - 1) // 2
            right_w = cols - 1 - left_w
            _append_line(out, [("class:separator", ("─" * left_w) + "┼" + ("─" * right_w))])

            free_vis = free_list[self.free_scroll : self.free_scroll + page_size]
            paid_vis = paid_list[self.paid_scroll : self.paid_scroll + page_size]

            if total_catalog == 0:
                empty_all = (
                    "  暂无实时模型 — 请检查本地 CLI 登录状态，或按 Ctrl+R 刷新"
                    if is_zh
                    else "  No live models found — check local CLI login status, or press Ctrl+R to refresh"
                )
                _append_line(out, _fit_segments([("class:empty", empty_all)], cols))
            else:
                row_count = max(1, len(free_vis), len(paid_vis))
                free_empty_txt = (
                    "  (无匹配免费模型)"
                    if (is_zh and self.search_query.strip())
                    else (
                        "  (暂无免费实时模型)"
                        if is_zh
                        else (
                            "  (No matching free models)"
                            if self.search_query.strip()
                            else "  (No free live models)"
                        )
                    )
                )
                paid_empty_txt = (
                    "  (无匹配付费模型)"
                    if (is_zh and self.search_query.strip())
                    else (
                        "  (暂无付费实时模型)"
                        if is_zh
                        else (
                            "  (No matching paid models)"
                            if self.search_query.strip()
                            else "  (No paid live models)"
                        )
                    )
                )
                for r_idx in range(row_count):
                    if r_idx < len(free_vis):
                        fe = free_vis[r_idx]
                        f_abs = self.free_scroll + r_idx
                        f_exec, f_rev = _role_flags(fe)
                        left_segs = self._format_catalog_entry_row(
                            fe,
                            left_w,
                            is_cursor=(self.active_tier == "free" and f_abs == self.free_idx),
                            is_executor=f_exec,
                            is_reviewer=f_rev,
                            pad_to_width=True,
                        )
                    elif r_idx == 0 and not free_vis:
                        left_segs = _fit_segments(
                            [("class:empty", free_empty_txt)], left_w, pad_style=""
                        )
                    else:
                        left_segs = [("", " " * left_w)]

                    if r_idx < len(paid_vis):
                        pe = paid_vis[r_idx]
                        p_abs = self.paid_scroll + r_idx
                        p_exec, p_rev = _role_flags(pe)
                        right_segs = self._format_catalog_entry_row(
                            pe,
                            right_w,
                            is_cursor=(self.active_tier == "paid" and p_abs == self.paid_idx),
                            is_executor=p_exec,
                            is_reviewer=p_rev,
                            pad_to_width=True,
                        )
                    elif r_idx == 0 and not paid_vis:
                        right_segs = _fit_segments(
                            [("class:empty", paid_empty_txt)], right_w, pad_style=""
                        )
                    else:
                        right_segs = [("", " " * right_w)]

                    _append_line(out, [*left_segs, ("class:separator", "│"), *right_segs])

            if self.status_message:
                _append_line(
                    out, _fit_segments([("class:status", f"  {self.status_message}")], cols)
                )
            else:
                f_rng = (
                    f"{self.free_scroll + 1}-{self.free_scroll + len(free_vis)} / {len(free_list)}"
                    if free_vis
                    else "0 / 0"
                )
                p_rng = (
                    f"{self.paid_scroll + 1}-{self.paid_scroll + len(paid_vis)} / {len(paid_list)}"
                    if paid_vis
                    else "0 / 0"
                )
                l_page = f" 免费: {f_rng}" if is_zh else f" Free: {f_rng}"
                r_page = f" 付费: {p_rng}" if is_zh else f" Paid: {p_rng}"
                l_segs = _fit_segments([("class:dim", l_page)], left_w, pad_style="")
                r_segs = _fit_segments([("class:dim", r_page)], right_w, pad_style="")
                _append_line(out, [*l_segs, ("class:separator", "│"), *r_segs])
        else:
            _append_line(out, rule_line)
            active_list = free_list if self.active_tier == "free" else paid_list
            cur_idx = self.free_idx if self.active_tier == "free" else self.paid_idx
            cur_scroll = self.free_scroll if self.active_tier == "free" else self.paid_scroll
            tier_label_zh = "免费模型" if self.active_tier == "free" else "付费模型"
            tier_label_en = "free models" if self.active_tier == "free" else "paid models"

            if total_catalog == 0:
                empty_msg = (
                    "  暂无实时模型 — 请检查本地 CLI 登录状态，或按 Ctrl+R 刷新"
                    if is_zh
                    else "  No live models found — check local CLI login, or press Ctrl+R to refresh"
                )
                _append_line(out, _fit_segments([("class:empty", empty_msg)], cols))
                status_txt = self.status_message or (
                    f"  0 个{tier_label_zh}" if is_zh else f"  0 {tier_label_en}"
                )
            elif not active_list:
                empty_msg = (
                    "  (当前栏无匹配模型，请修改搜索词或按 Tab 切换栏位)"
                    if is_zh
                    else "  (No matching models — edit search or press Tab to switch column)"
                )
                _append_line(out, _fit_segments([("class:empty", empty_msg)], cols))
                status_txt = self.status_message or (
                    f"  0 个匹配{tier_label_zh}" if is_zh else f"  0 matching {tier_label_en}"
                )
            else:
                start = cur_scroll
                end = min(len(active_list), start + page_size)
                for idx_m in range(start, end):
                    entry = active_list[idx_m]
                    e_exec, e_rev = _role_flags(entry)
                    row_segs = self._format_catalog_entry_row(
                        entry,
                        cols,
                        is_cursor=(idx_m == cur_idx),
                        is_executor=e_exec,
                        is_reviewer=e_rev,
                        pad_to_width=False,
                    )
                    _append_line(out, row_segs)
                status_txt = self.status_message or (
                    f"  显示第 {start + 1}-{end} 项 / 共 {len(active_list)} 个{tier_label_zh}"
                    if is_zh
                    else f"  Showing {start + 1}-{end} of {len(active_list)} {tier_label_en}"
                )

            status_style = "class:status" if self.status_message else "class:dim"
            _append_line(out, _fit_segments([(status_style, status_txt)], cols))

        _append_line(out, rule_line)
        if self.standalone_model:
            ftr = (
                " 操作: [输入] 搜索 | [↑/↓/Ctrl+P/N] 移动 | [Tab] 免费/付费 | [Ctrl+T/F2] 切角色 | [Enter] 保存 | [Esc] 清空/退出"
                if is_zh
                else " Keys: [Type] Search | [Up/Down/Ctrl+P/N] Move | [Tab] Free/Paid | [Ctrl+T/F2] Role | [Enter] Save | [Esc] Clear/Exit"
            )
        else:
            ftr = (
                " 操作: [输入] 搜索 | [↑/↓/PgUp/PgDn] 选择 | [Tab/S-Tab] 切换免费/付费 | [Ctrl+U] 清空 | [Ctrl+R] 刷新 | [Enter] 保存 | [Esc] 清空/返回"
                if is_zh
                else " Keys: [Type] Search | [Up/Down/PgUp/PgDn] Select | [Tab/S-Tab] Free/Paid | [Ctrl+U] Clear | [Ctrl+R] Refresh | [Enter] Save | [Esc] Clear/Back"
            )
        _append_line(out, _fit_segments([("class:dim", ftr)], cols), newline=False)
        return FormattedText(out)

    def render_effort(self, cols: int, rows: int) -> FormattedText:
        cols = max(24, int(cols))
        rows = max(8, int(rows))
        is_zh = self.lang == "zh"
        prof = self._cfg.executor if self.role == "executor" else self._cfg.reviewer
        cur_val = prof.reasoning_effort or "default"
        options = self.effort_options()

        if self.model_target == "both":
            role_zh = "双角色 (Executor+Reviewer)"
            role_en = "Executor + Reviewer"
        else:
            role_zh = "执行器 (Executor)" if self.role == "executor" else "评审器 (Reviewer)"
            role_en = "Executor" if self.role == "executor" else "Reviewer"
        hdr = (
            f"⚙ 选择{role_zh}思考强度 — 模型: {prof.provider}:{prof.model}"
            if is_zh
            else f"⚙ Select {role_en} Reasoning Effort — Model: {prof.provider}:{prof.model}"
        )
        rule_line: list[tuple[str, str]] = [("class:separator", "─" * cols)]

        opt_rows: list[list[tuple[str, str]]] = []
        desc_w = max(12, cols - 22)
        for idx, (eff_key, eff_desc) in enumerate(options):
            is_cur = eff_key == cur_val
            badge = " ★ [当前]" if (is_cur and is_zh) else (" ★ [CURRENT]" if is_cur else "")
            k_pad = _pad_or_trim_display(eff_key, 12)
            desc_str = _trim_display_with_ellipsis(eff_desc + badge, desc_w)
            if idx == self.effort_idx:
                opt_rows.append(
                    _fit_segments(
                        [("class:selected", f"  > {k_pad} │ {desc_str} ")],
                        cols,
                        ellipsis_style="class:selected",
                        pad_style="class:selected",
                    )
                )
            else:
                opt_rows.append(
                    _fit_segments(
                        [
                            ("", "    "),
                            ("class:value-bold", k_pad),
                            ("class:dim", f" │ {desc_str}"),
                        ],
                        cols,
                    )
                )

        list_height = max(2, rows - 4)
        self.effort_scroll = _compute_scroll_top(
            self.effort_idx, self.effort_scroll, list_height, len(opt_rows)
        )
        visible = opt_rows[self.effort_scroll : self.effort_scroll + list_height]
        ftr = (
            " 操作: [↑/↓/j/k] 选择思考强度 | [Enter] 确认保存 | [Esc/q] 取消返回"
            if is_zh
            else " Keys: [Up/Down/j/k] Select Effort | [Enter] Confirm & Save | [Esc/q] Back"
        )

        out: list[tuple[str, str]] = []
        _append_line(out, _fit_segments([("class:title", hdr)], cols))
        _append_line(out, rule_line)
        for r_segs in visible:
            _append_line(out, r_segs)
        _append_line(out, rule_line)
        _append_line(out, _fit_segments([("class:dim", ftr)], cols), newline=False)
        return FormattedText(out)


def _run_settings_or_model_app(
    session: SettingsSession,
    *,
    standalone_model: bool = False,
    initial_role: RoleName = "executor",
    initial_target: ModelTarget | None = None,
    initial_query: str = "",
    initial_tier: Literal["free", "paid"] | None = None,
) -> SettingsAppState:
    """Launch the full-screen prompt_toolkit settings center or standalone model picker."""
    effective_target: ModelTarget = initial_target if initial_target is not None else initial_role
    target_role: RoleName = "reviewer" if effective_target == "reviewer" else "executor"
    state = SettingsAppState(
        session,
        standalone_model=standalone_model,
        initial_target=effective_target,
    )
    search_buffer = Buffer(name="settings_model_search", multiline=False)
    if standalone_model:
        state.open_model(
            target_role,
            target=effective_target,
            initial_query=initial_query,
            initial_tier=initial_tier,
        )
        if initial_query:
            search_buffer.set_document(
                Document(initial_query, len(initial_query)), bypass_readonly=True
            )

    def _on_search_changed(_buf: Buffer) -> None:
        state.set_search_query(search_buffer.text)

    search_buffer.on_text_changed += _on_search_changed

    def _get_size() -> tuple[int, int]:
        sz = get_app().output.get_size()
        return max(24, sz.columns), max(8, sz.rows)

    def _search_prefix() -> FormattedText:
        label = " 🔎 搜索: " if state.lang == "zh" else " 🔎 Search: "
        return FormattedText([("class:search-label", label)])

    def _search_placeholder() -> FormattedText:
        cols, _ = _get_size()
        prefix_w = _display_width(" 🔎 搜索: " if state.lang == "zh" else " 🔎 Search: ")
        raw = (
            "(输入关键词搜索，支持多词如 openrouter deepseek / free qwen)"
            if state.lang == "zh"
            else "(type keywords to search, e.g. openrouter deepseek / free qwen)"
        )
        trimmed = _trim_display_with_ellipsis(raw, max(0, cols - prefix_w - 1))
        return FormattedText([("class:placeholder", trimmed)])

    def _search_match_badge() -> FormattedText:
        cols, _ = _get_size()
        prefix_w = _display_width(" 🔎 搜索: " if state.lang == "zh" else " 🔎 Search: ")
        text_w = _display_width(search_buffer.text)
        matched = len(state.filtered_tier_models("free")) + len(state.filtered_tier_models("paid"))
        total = len(state._free_models) + len(state._paid_models)
        badge = f"  [{matched}/{total}]"
        if prefix_w + text_w + _display_width(badge) >= cols:
            return FormattedText([])
        style = "class:hint" if matched > 0 else "class:empty"
        return FormattedText([(style, badge)])

    search_control = BufferControl(
        buffer=search_buffer,
        input_processors=[
            HighlightSelectionProcessor(),
            BeforeInput(_search_prefix),
            ConditionalProcessor(
                AfterInput(_search_placeholder),
                filter=Condition(lambda: search_buffer.text == ""),
            ),
            ConditionalProcessor(
                AfterInput(_search_match_badge),
                filter=Condition(lambda: search_buffer.text != ""),
            ),
        ],
        include_default_input_processors=False,
    )
    search_window = Window(search_control, height=1, dont_extend_height=True, wrap_lines=False)

    model_header_window = Window(
        FormattedTextControl(lambda: state.render_model_header(_get_size()[0])),
        height=1,
        dont_extend_height=True,
        wrap_lines=False,
    )

    is_main = Condition(lambda: state.view == "main")
    is_provider = Condition(lambda: state.view == "provider")
    is_model = Condition(lambda: state.view == "model")
    is_effort = Condition(lambda: state.view == "effort")
    model_search_empty = Condition(lambda: state.view == "model" and search_buffer.text == "")

    def _render_body() -> FormattedText:
        cols, rows = _get_size()
        if state.view == "provider":
            return state.render_provider(cols, rows)
        if state.view == "model":
            return state.render_model_body(cols, rows)
        if state.view == "effort":
            return state.render_effort(cols, rows)
        return state.render_main(cols, rows)

    list_control = FormattedTextControl(_render_body, focusable=True, show_cursor=False)
    list_window = Window(list_control, wrap_lines=False)

    root_container = HSplit(
        [
            ConditionalContainer(
                HSplit([model_header_window, search_window]),
                filter=is_model,
            ),
            list_window,
        ]
    )
    layout = Layout(
        root_container,
        focused_element=search_window if standalone_model else list_window,
    )

    def _enter_model_view(role: RoleName, initial_provider: str | None = None) -> None:
        search_buffer.reset()
        state.open_model(role, initial_provider=initial_provider)
        layout.focus(search_window)

    def _leave_model_view(
        target_view: Literal["main", "effort"] = "main",
        app_instance: Application[None] | None = None,
    ) -> None:
        layout.focus(list_window)
        if target_view == "main":
            if standalone_model and app_instance is not None:
                app_instance.exit()
                return
            state.back_to_main()

    kb = KeyBindings()

    # --- View 1: main ---
    @kb.add("up", filter=is_main)
    @kb.add("k", filter=is_main)
    def _main_up(_event: KeyPressEvent) -> None:
        state.move_main(-1)

    @kb.add("down", filter=is_main)
    @kb.add("j", filter=is_main)
    def _main_down(_event: KeyPressEvent) -> None:
        state.move_main(1)

    @kb.add("left", filter=is_main)
    def _main_left(_event: KeyPressEvent) -> None:
        state.mutate_item(state.main_idx, -1)

    @kb.add("right", filter=is_main)
    def _main_right(_event: KeyPressEvent) -> None:
        state.mutate_item(state.main_idx, 1)

    @kb.add("enter", filter=is_main)
    @kb.add("space", filter=is_main)
    def _main_activate(_event: KeyPressEvent) -> None:
        idx = state.main_idx
        if idx == 5:
            state.open_provider("executor")
        elif idx == 8:
            state.open_provider("reviewer")
        elif idx == 6:
            _enter_model_view("executor")
        elif idx == 9:
            _enter_model_view("reviewer")
        elif idx == 7:
            state.open_effort("executor")
        elif idx == 10:
            state.open_effort("reviewer")
        else:
            state.mutate_item(idx, 1)

    @kb.add("r", filter=is_main)
    @kb.add("c-r", filter=is_main)
    def _main_refresh(_event: KeyPressEvent) -> None:
        state.refresh_main()

    @kb.add("escape", filter=is_main, eager=True)
    @kb.add("q", filter=is_main)
    @kb.add("Q", filter=is_main)
    @kb.add("c-c", filter=is_main)
    @kb.add("c-d", filter=is_main)
    def _main_exit(event: KeyPressEvent) -> None:
        event.app.exit()

    # --- View 2: provider ---
    @kb.add("up", filter=is_provider)
    @kb.add("k", filter=is_provider)
    def _prov_up(_event: KeyPressEvent) -> None:
        state.move_provider(-1)

    @kb.add("down", filter=is_provider)
    @kb.add("j", filter=is_provider)
    def _prov_down(_event: KeyPressEvent) -> None:
        state.move_provider(1)

    @kb.add("enter", filter=is_provider)
    def _prov_confirm(_event: KeyPressEvent) -> None:
        chosen_p = state.confirm_provider()
        _enter_model_view(state.role, initial_provider=chosen_p)

    @kb.add("escape", filter=is_provider, eager=True)
    @kb.add("q", filter=is_provider)
    @kb.add("Q", filter=is_provider)
    @kb.add("c-c", filter=is_provider)
    @kb.add("c-d", filter=is_provider)
    def _prov_back(_event: KeyPressEvent) -> None:
        state.back_to_main()

    # --- View 3: model ---
    @kb.add("up", filter=is_model)
    @kb.add("c-p", filter=is_model)
    def _model_up(_event: KeyPressEvent) -> None:
        state.move_model(-1)

    @kb.add("down", filter=is_model)
    @kb.add("c-n", filter=is_model)
    def _model_down(_event: KeyPressEvent) -> None:
        state.move_model(1)

    @kb.add("pageup", filter=is_model)
    def _model_pgup(_event: KeyPressEvent) -> None:
        state.page_model(-1)

    @kb.add("pagedown", filter=is_model)
    def _model_pgdn(_event: KeyPressEvent) -> None:
        state.page_model(1)

    @kb.add("tab", filter=is_model)
    def _model_next_tier(_event: KeyPressEvent) -> None:
        state.toggle_tier()

    @kb.add("s-tab", filter=is_model)
    def _model_prev_tier(_event: KeyPressEvent) -> None:
        state.toggle_tier()

    if standalone_model:

        @kb.add("c-t", filter=is_model)
        @kb.add("f2", filter=is_model)
        def _model_cycle_role(_event: KeyPressEvent) -> None:
            state.cycle_model_target()

    @kb.add("left", filter=model_search_empty)
    def _model_left_tier(_event: KeyPressEvent) -> None:
        state.toggle_tier()

    @kb.add("right", filter=model_search_empty)
    def _model_right_tier(_event: KeyPressEvent) -> None:
        state.toggle_tier()

    def _clear_search_box() -> None:
        if search_buffer.text:
            search_buffer.reset()
        state.set_search_query("")

    @kb.add("c-u", filter=is_model)
    def _model_clear_search(_event: KeyPressEvent) -> None:
        _clear_search_box()

    @kb.add("c-r", filter=is_model)
    def _model_refresh(_event: KeyPressEvent) -> None:
        state.refresh_model_catalog()

    @kb.add("enter", filter=is_model)
    def _model_confirm(event: KeyPressEvent) -> None:
        outcome = state.confirm_model()
        if outcome is not None:
            _leave_model_view(target_view=outcome, app_instance=event.app)

    @kb.add("escape", filter=is_model, eager=True)
    def _model_escape(event: KeyPressEvent) -> None:
        if search_buffer.text or state.search_query:
            _clear_search_box()
        else:
            _leave_model_view(target_view="main", app_instance=event.app)

    @kb.add("c-c", filter=is_model)
    @kb.add("c-d", filter=is_model)
    def _model_cancel(event: KeyPressEvent) -> None:
        _leave_model_view(target_view="main", app_instance=event.app)

    # --- View 4: effort ---
    @kb.add("up", filter=is_effort)
    @kb.add("k", filter=is_effort)
    def _effort_up(_event: KeyPressEvent) -> None:
        state.move_effort(-1)

    @kb.add("down", filter=is_effort)
    @kb.add("j", filter=is_effort)
    def _effort_down(_event: KeyPressEvent) -> None:
        state.move_effort(1)

    @kb.add("enter", filter=is_effort)
    def _effort_confirm(event: KeyPressEvent) -> None:
        if state.confirm_effort() and standalone_model:
            event.app.exit()

    @kb.add("escape", filter=is_effort, eager=True)
    @kb.add("q", filter=is_effort)
    @kb.add("Q", filter=is_effort)
    @kb.add("c-c", filter=is_effort)
    @kb.add("c-d", filter=is_effort)
    def _effort_back(event: KeyPressEvent) -> None:
        if standalone_model:
            event.app.exit()
            return
        state.back_to_main()

    @kb.add("<sigint>")
    def _sigint(event: KeyPressEvent) -> None:
        if state.view == "main":
            event.app.exit()
        elif state.view == "model":
            _leave_model_view(target_view="main", app_instance=event.app)
        elif standalone_model:
            event.app.exit()
        else:
            state.back_to_main()

    shared_output = getattr(session, "get_shared_alt_output", lambda: None)()
    app: Application[None] = Application(
        layout=layout,
        key_bindings=kb,
        style=_SETTINGS_STYLE,
        full_screen=True,
        mouse_support=False,
        output=shared_output,
    )
    app.ttimeoutlen = 0.05
    app.timeoutlen = 0.25
    app.run()
    return state


def run_settings_app(session: SettingsSession) -> None:
    """Launch the full-screen prompt_toolkit settings center for ``session``."""
    _run_settings_or_model_app(session, standalone_model=False)


def run_model_app(
    session: SettingsSession,
    *,
    initial_role: RoleName = "executor",
    initial_target: ModelTarget | None = None,
    initial_query: str = "",
    initial_tier: Literal["free", "paid"] | None = None,
) -> SettingsAppState:
    """Launch the full-screen prompt_toolkit searchable model picker for ``session``."""
    return _run_settings_or_model_app(
        session,
        standalone_model=True,
        initial_role=initial_role,
        initial_target=initial_target,
        initial_query=initial_query,
        initial_tier=initial_tier,
    )


class DualEffortAppState:
    """Stateful dual-role controller and width-safe renderer for '/effort'."""

    def __init__(self, session: SettingsSession, *, initial_role: RoleName = "executor") -> None:
        self.session = session
        self.active_role: RoleName = initial_role
        self._cfg: CLIConfig = load_effective_cli_config(workspace_path=session.workspace_path)
        self._avail: dict[RoleName, list[str]] = {
            "executor": discover_model_reasoning_efforts(
                self._cfg.executor.provider, self._cfg.executor.model
            ),
            "reviewer": discover_model_reasoning_efforts(
                self._cfg.reviewer.provider, self._cfg.reviewer.model
            ),
        }
        self.indices: dict[RoleName, int] = {
            "executor": self._initial_index("executor"),
            "reviewer": self._initial_index("reviewer"),
        }
        self.scrolls: dict[RoleName, int] = {"executor": 0, "reviewer": 0}
        self.status_message: str = ""
        self.changed: bool = False

    @property
    def lang(self) -> str:
        return self.session.lang

    def _profile(self, role: RoleName) -> tuple[str, str, str | None]:
        prof = self._cfg.executor if role == "executor" else self._cfg.reviewer
        return prof.provider, prof.model, prof.reasoning_effort

    def _initial_index(self, role: RoleName) -> int:
        avail = self._avail[role]
        if not avail:
            return 0
        _, _, cur_eff = self._profile(role)
        cur_val = cur_eff or "default"
        keys = ["default", *avail]
        return keys.index(cur_val) if cur_val in keys else 0

    def options_for(self, role: RoleName) -> list[tuple[str, str]]:
        avail = self._avail[role]
        if not avail:
            return []
        is_zh = self.lang == "zh"
        opts: list[tuple[str, str]] = [
            (
                "default",
                "使用模型默认思考强度" if is_zh else "model built-in default",
            )
        ]
        for eff in avail:
            opts.append((eff, f"档位 {eff}" if is_zh else f"effort {eff}"))
        return opts

    def switch_role(self, target: RoleName | None = None) -> None:
        if target in ("executor", "reviewer"):
            self.active_role = target
        else:
            self.active_role = "reviewer" if self.active_role == "executor" else "executor"
        self.status_message = ""

    def move(self, delta: int) -> None:
        opts = self.options_for(self.active_role)
        if not opts:
            self.indices[self.active_role] = 0
            return
        self.indices[self.active_role] = (self.indices[self.active_role] + delta) % len(opts)
        self.status_message = ""

    def confirm(self) -> bool:
        opts = self.options_for(self.active_role)
        is_zh = self.lang == "zh"
        if not opts:
            prov, mod, _ = self._profile(self.active_role)
            self.status_message = (
                f"模型 {prov}:{mod} 无可配置推理强度档位"
                if is_zh
                else f"Model {prov}:{mod} has no configurable reasoning effort levels"
            )
            return False
        idx = max(0, min(self.indices[self.active_role], len(opts) - 1))
        chosen_eff = opts[idx][0]
        scope = "workspace" if self.session.workspace_path is not None else "user"
        self._cfg = set_cli_config_value(
            f"{self.active_role}.reasoning_effort",
            chosen_eff,
            workspace_path=self.session.workspace_path,
            scope=scope,
        )
        self.changed = True
        role_label = (
            ("执行器" if self.active_role == "executor" else "评审器")
            if is_zh
            else ("Executor" if self.active_role == "executor" else "Reviewer")
        )
        prov, mod, cur_eff = self._profile(self.active_role)
        saved_disp = cur_eff or "default"
        self.status_message = (
            f"✔ 已保存 {role_label} ({prov}:{mod}) 推理强度 -> {saved_disp}"
            if is_zh
            else f"✔ Saved {role_label} ({prov}:{mod}) reasoning effort -> {saved_disp}"
        )
        return True

    def _build_role_rows(
        self, role: RoleName, col_w: int, list_rows: int
    ) -> list[list[tuple[str, str]]]:
        is_zh = self.lang == "zh"
        is_focused = role == self.active_role
        prov, mod, cur_eff = self._profile(role)
        cur_val = cur_eff or "default"
        opts = self.options_for(role)
        cur_idx = self.indices[role]

        role_name = (
            ("Executor 执行器" if role == "executor" else "Reviewer 评审器")
            if is_zh
            else ("Executor" if role == "executor" else "Reviewer")
        )
        focus_tag = " [当前栏]" if (is_focused and is_zh) else (" [ACTIVE]" if is_focused else "")
        hdr_style = "class:tab-active" if is_focused else "class:section"
        hdr_segs = _fit_segments(
            [(hdr_style, f" {role_name}{focus_tag}: {prov}:{mod} [{cur_val}] ")],
            col_w,
            ellipsis_style=hdr_style,
            pad_style=hdr_style if is_focused else "",
        )

        rows_out: list[list[tuple[str, str]]] = [hdr_segs]
        if not opts:
            empty_msg = (
                "  (该模型无可配置推理强度档位)" if is_zh else "  (not configurable for this model)"
            )
            rows_out.append(_fit_segments([("class:dim", empty_msg)], col_w, pad_style=""))
            return rows_out

        eff_w = min(14, max(8, col_w // 3))
        desc_w = max(8, col_w - eff_w - 7)
        opt_rows: list[list[tuple[str, str]]] = []
        for idx, (eff_key, eff_desc) in enumerate(opts):
            is_cur = eff_key == cur_val
            badge = " ★" if is_cur else ""
            k_pad = _pad_or_trim_display(eff_key, eff_w)
            desc_txt = _trim_display_with_ellipsis(f"{eff_desc}{badge}", desc_w)
            if is_focused and idx == cur_idx:
                opt_rows.append(
                    _fit_segments(
                        [("class:selected", f" > {k_pad} │ {desc_txt}")],
                        col_w,
                        ellipsis_style="class:selected",
                        pad_style="class:selected",
                    )
                )
            else:
                opt_rows.append(
                    _fit_segments(
                        [
                            ("", "   "),
                            ("class:value-bold" if is_cur else "class:value", k_pad),
                            ("class:dim", f" │ {desc_txt}"),
                        ],
                        col_w,
                        pad_style="",
                    )
                )

        body_cap = max(1, list_rows)
        self.scrolls[role] = _compute_scroll_top(
            cur_idx, self.scrolls[role], body_cap, len(opt_rows)
        )
        vis = opt_rows[self.scrolls[role] : self.scrolls[role] + body_cap]
        rows_out.extend(vis)
        return rows_out

    def render(self, cols: int, rows: int) -> FormattedText:
        cols = max(24, int(cols))
        rows = max(8, int(rows))
        is_zh = self.lang == "zh"

        hdr = (
            "⚡ 模型推理强度选择器 (/effort) — 双角色模型独立配置"
            if is_zh
            else "⚡ Model Reasoning Effort Picker (/effort) — Independent Per-Role Config"
        )
        rule_line: list[tuple[str, str]] = [("class:separator", "─" * cols)]
        out: list[tuple[str, str]] = []
        _append_line(out, _fit_segments([("class:title", hdr)], cols))
        _append_line(out, rule_line)

        if cols >= 76:
            left_w = (cols - 1) // 2
            right_w = cols - 1 - left_w
            body_h = max(3, rows - 5)
            left_rows = self._build_role_rows("executor", left_w, body_h - 1)
            right_rows = self._build_role_rows("reviewer", right_w, body_h - 1)
            total_body = max(len(left_rows), len(right_rows))
            for i in range(total_body):
                l_segs = left_rows[i] if i < len(left_rows) else [("", " " * left_w)]
                r_segs = right_rows[i] if i < len(right_rows) else [("", " " * right_w)]
                l_fit = _fit_segments(l_segs, left_w, pad_style="")
                r_fit = _fit_segments(r_segs, right_w, pad_style="")
                _append_line(out, [*l_fit, ("class:separator", "│"), *r_fit])
        else:
            each_cap = max(1, (rows - 7) // 2)
            for role_name in ("executor", "reviewer"):
                r_type: RoleName = "executor" if role_name == "executor" else "reviewer"
                for r_segs in self._build_role_rows(r_type, cols, each_cap):
                    _append_line(out, _fit_segments(r_segs, cols))

        _append_line(out, rule_line)
        status_txt = self.status_message or (
            "  提示: 按 [Tab/←/→] 切换执行器/评审器，[Enter] 立即保存，可连续设置两栏"
            if is_zh
            else "  Tip: [Tab/Left/Right] switch role, [Enter] save immediately for each role"
        )
        status_style = "class:status" if self.status_message else "class:dim"
        _append_line(out, _fit_segments([(status_style, status_txt)], cols))
        ftr = (
            " 操作: [↑/↓/j/k] 选择档位 | [Tab/←/→/1/2] 切换角色栏 | [Enter/Space] 保存 | [Esc/q] 完成返回"
            if is_zh
            else " Keys: [Up/Down/j/k] Select | [Tab/Left/Right/1/2] Switch Role | [Enter/Space] Save | [Esc/q] Done"
        )
        _append_line(out, _fit_segments([("class:dim", ftr)], cols), newline=False)
        return FormattedText(out)


def run_effort_app(
    session: SettingsSession, *, initial_role: RoleName = "executor"
) -> DualEffortAppState:
    """Launch full-screen dual-role reasoning effort picker for ``session``."""
    state = DualEffortAppState(session, initial_role=initial_role)

    def _get_size() -> tuple[int, int]:
        sz = get_app().output.get_size()
        return max(24, sz.columns), max(8, sz.rows)

    body_control = FormattedTextControl(
        lambda: state.render(*_get_size()), focusable=True, show_cursor=False
    )
    body_window = Window(body_control, wrap_lines=False)
    layout = Layout(body_window, focused_element=body_window)

    kb = KeyBindings()

    @kb.add("up")
    @kb.add("k")
    def _up(_event: KeyPressEvent) -> None:
        state.move(-1)

    @kb.add("down")
    @kb.add("j")
    def _down(_event: KeyPressEvent) -> None:
        state.move(1)

    @kb.add("tab")
    @kb.add("s-tab")
    def _toggle_role(_event: KeyPressEvent) -> None:
        state.switch_role()

    @kb.add("left")
    @kb.add("h")
    @kb.add("1")
    def _focus_exec(_event: KeyPressEvent) -> None:
        state.switch_role("executor")

    @kb.add("right")
    @kb.add("l")
    @kb.add("2")
    def _focus_rev(_event: KeyPressEvent) -> None:
        state.switch_role("reviewer")

    @kb.add("enter")
    @kb.add("space")
    def _confirm(_event: KeyPressEvent) -> None:
        state.confirm()

    @kb.add("escape", eager=True)
    @kb.add("q")
    @kb.add("Q")
    @kb.add("c-c")
    @kb.add("c-d")
    @kb.add("<sigint>")
    def _exit(event: KeyPressEvent) -> None:
        event.app.exit()

    shared_output = getattr(session, "get_shared_alt_output", lambda: None)()
    app: Application[None] = Application(
        layout=layout,
        key_bindings=kb,
        style=_SETTINGS_STYLE,
        full_screen=True,
        mouse_support=False,
        output=shared_output,
    )
    app.ttimeoutlen = 0.05
    app.timeoutlen = 0.25
    app.run()
    return state
