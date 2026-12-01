"""Terminal I/O, display width calculation, and line editor for the IRH shell."""

from __future__ import annotations

import os
import select
import shutil
import sys
import threading
import time
import unicodedata
from collections.abc import AsyncGenerator, Callable, Iterable
from pathlib import Path
from typing import Any, TextIO, TypeVar

from prompt_toolkit.application import Application
from prompt_toolkit.application.current import get_app
from prompt_toolkit.application.run_in_terminal import run_in_terminal
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.completion import CompleteEvent, Completer, Completion, ThreadedCompleter
from prompt_toolkit.document import Document
from prompt_toolkit.enums import DEFAULT_BUFFER, SEARCH_BUFFER
from prompt_toolkit.filters import Condition, has_completions, has_focus, is_done
from prompt_toolkit.formatted_text import (
    ANSI,
    AnyFormattedText,
    FormattedText,
    StyleAndTextTuples,
    to_formatted_text,
)
from prompt_toolkit.history import History
from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent
from prompt_toolkit.layout import (
    AnyContainer,
    ConditionalContainer,
    HSplit,
    Layout,
    Window,
)
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl, UIContent, UIControl
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.layout.menus import CompletionsMenu
from prompt_toolkit.layout.processors import (
    AfterInput,
    ConditionalProcessor,
    HighlightIncrementalSearchProcessor,
    HighlightSelectionProcessor,
)
from prompt_toolkit.mouse_events import MouseEvent, MouseEventType
from prompt_toolkit.output.base import Output
from prompt_toolkit.output.color_depth import ColorDepth
from prompt_toolkit.output.vt100 import Vt100_Output
from prompt_toolkit.styles import Style
from prompt_toolkit.widgets import SearchToolbar
from rich.console import Console

from irh.application.cli_config import (
    CLIConfig,
    load_effective_cli_config,
    set_cli_config_value,
)
from irh.application.shell.constants import (
    COMMAND_GROUP_BY_ID,
    COMMAND_GROUPS,
    COMMAND_LOOKUP,
    COMMAND_REGISTRY,
    SLASH_COMMANDS_EN,
    SLASH_COMMANDS_ZH,
    CommandSpec,
)
from irh.application.state_authority import StateAuthority
from irh.application.workspace_status import build_workspace_status
from irh.infrastructure.executors.call_ledger import (
    get_real_call_ledger,
    is_real_execution_opted_in,
)
from irh.infrastructure.executors.capabilities import (
    VERIFIED_CAPABILITIES,
    LiveModelEntry,
    discover_live_model_catalog,
    discover_model_reasoning_efforts,
)

_T = TypeVar("_T")

_ALTSCREEN_MOUSE_OFF_AND_LEAVE = "\x1b[?1000l\x1b[?1003l\x1b[?1006l\x1b[?1015l\x1b[?25h\x1b[?1049l"


def parse_model_search_tokens(query: str) -> list[str]:
    """Split a model search query into normalized lowercase non-empty tokens."""
    return [tok for tok in query.strip().lower().split() if tok]


def match_live_model_entry(entry: LiveModelEntry, tokens: list[str]) -> bool:
    """Return True if all search tokens match the entry's provider, model, tier, billing, or efforts."""
    if not tokens:
        return True
    prov = entry.provider.lower()
    mod = entry.model.lower()
    tier = entry.tier.lower()
    tier_zh = "免费" if tier == "free" else "付费"
    parts = [prov, mod, f"{prov}:{mod}", tier, tier_zh]
    if prov == "cline" and (entry.billing == "subscription" or mod.startswith("cline-pass/")):
        parts.append("pass subscription")
    if entry.efforts:
        parts.append(" ".join(e.lower() for e in entry.efforts))
    haystack = " ".join(parts)
    return all(tok in haystack for tok in tokens)


def entry_matches_model_profile(entry: LiveModelEntry, provider: str, model: str) -> bool:
    """Return True if a catalog entry corresponds to the configured provider/model."""
    prov = provider.lower()
    if entry.provider.lower() != prov:
        return False
    if entry.model == model:
        return True
    if prov == "opencode":
        return entry.model.removeprefix("opencode/") == model.removeprefix("opencode/")
    return False


def model_pin_rank(entry: LiveModelEntry, cfg: CLIConfig) -> int:
    """Return pin-sort rank putting configured Executor/Reviewer models first (0..2, else 3)."""
    is_exec = entry_matches_model_profile(entry, cfg.executor.provider, cfg.executor.model)
    is_rev = entry_matches_model_profile(entry, cfg.reviewer.provider, cfg.reviewer.model)
    if is_exec and is_rev:
        return 0
    if is_exec:
        return 1
    if is_rev:
        return 2
    return 3


class _SharedAltScreenOutput(Vt100_Output):
    """Vt100 output wrapper that stays inside an outer-owned alternate screen buffer."""

    def enter_alternate_screen(self) -> None:
        self.erase_screen()
        self.cursor_goto(0, 0)

    def quit_alternate_screen(self) -> None:
        return None


def create_shared_alt_output(stdout: TextIO | None = None) -> Output | None:
    """Create a shared Vt100 altscreen output for POSIX TTY sessions, or None otherwise."""
    target = sys.stdout if stdout is None else stdout
    if sys.platform == "win32" or not target.isatty():
        return None
    return _SharedAltScreenOutput.from_pty(
        target,
        term=os.environ.get("TERM") or None,
        default_color_depth=ColorDepth.from_env(),
        enable_bell=os.environ.get("PROMPT_TOOLKIT_BELL", "true").lower() in ("1", "true"),
    )


class _TranscriptWriter:
    """Line-buffered ANSI text sink backing the in-memory scrollable transcript."""

    def __init__(
        self,
        lines: list[str],
        *,
        on_append: Callable[[], None] | None = None,
        max_lines: int = 5000,
    ) -> None:
        self._lines = lines
        self._on_append = on_append
        self._max_lines = max(1, max_lines)
        self._partial = ""

    def write(self, text: str) -> int:
        if not text:
            return 0
        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        combined = self._partial + normalized
        parts = combined.split("\n")
        self._partial = parts.pop()
        if parts:
            self._lines.extend(parts)
            overflow = len(self._lines) - self._max_lines
            if overflow > 0:
                del self._lines[:overflow]
            if self._on_append is not None:
                self._on_append()
        return len(text)

    def flush(self) -> None:
        return None

    def isatty(self) -> bool:
        return False


class _TranscriptControl(UIControl):
    """Scrollable ANSI transcript viewport with mouse-wheel support."""

    def __init__(self, session: TerminalIoMixin) -> None:
        self._session = session

    def create_content(self, width: int, height: int) -> UIContent:
        del width
        view_h = max(1, height)
        self._session._last_transcript_height = view_h
        lines = self._session._transcript_lines
        max_scroll = max(0, len(lines) - view_h)
        if self._session._transcript_scroll > max_scroll:
            self._session._transcript_scroll = max_scroll
        offset = self._session._transcript_scroll
        end = len(lines) - offset
        start = max(0, end - view_h)
        visible = lines[start:end]
        parsed = [self._session._parse_ansi_line(ln) for ln in visible]

        def get_line(idx: int) -> StyleAndTextTuples:
            if 0 <= idx < len(parsed):
                return parsed[idx]
            return []

        return UIContent(get_line=get_line, line_count=len(parsed), show_cursor=False)

    def mouse_handler(self, mouse_event: MouseEvent) -> Any:
        if mouse_event.event_type == MouseEventType.SCROLL_UP:
            self._session._scroll_transcript(3)
            return None
        if mouse_event.event_type == MouseEventType.SCROLL_DOWN:
            self._session._scroll_transcript(-3)
            return None
        return NotImplemented


class TerminalIoMixin:
    """Base mixin providing terminal I/O, status bar rendering, and slash completion."""

    workspace_path: Path | None
    console: Console
    lang: str
    confirm_commit_enabled: bool
    history_path: Path
    history: list[str]
    _input_byte_buffer: bytearray
    _pt_app: Application[str] | None = None
    _pt_buffer: Buffer | None = None
    _pt_search_buffer: Buffer | None = None
    _current_status_metrics: dict[str, Any] | None = None
    _status_render_cache: tuple[int, str, ANSI] | None = None
    _show_help_panel: bool = False
    _completion_cache_enabled: bool = False
    _completion_objects_cache: list[tuple[str, str]] | None = None
    _completion_models_cache: list[LiveModelEntry] | None = None
    _in_alt_screen: bool = False
    _shared_alt_output: Output | None = None
    _transcript_lines: list[str]
    _transcript_writer: _TranscriptWriter | None = None
    _transcript_scroll: int = 0
    _last_transcript_height: int = 16
    _ansi_line_cache: dict[str, StyleAndTextTuples]
    _live_console: Console | None = None

    def _on_transcript_append(self) -> None:
        self._transcript_scroll = 0

    def _parse_ansi_line(self, raw_line: str) -> StyleAndTextTuples:
        if not hasattr(self, "_ansi_line_cache"):
            self._ansi_line_cache = {}
        cache = self._ansi_line_cache
        cached = cache.get(raw_line)
        if cached is not None:
            return cached
        parsed: StyleAndTextTuples = list(to_formatted_text(ANSI(raw_line)))
        if len(cache) >= 4000:
            cache.clear()
        cache[raw_line] = parsed
        return parsed

    def _scroll_transcript(self, delta: int) -> None:
        lines = getattr(self, "_transcript_lines", [])
        view_h = max(1, getattr(self, "_last_transcript_height", 16))
        max_scroll = max(0, len(lines) - view_h)
        cur = getattr(self, "_transcript_scroll", 0)
        self._transcript_scroll = max(0, min(max_scroll, cur + delta))

    def get_shared_alt_output(self) -> Output | None:
        """Return shared Vt100 altscreen output when active, else None."""
        if getattr(self, "_in_alt_screen", False):
            return getattr(self, "_shared_alt_output", None)
        return None

    def flush_altscreen_viewport(self, *, reserve_bottom_lines: int = 6) -> None:
        """Render the latest transcript slice directly onto stdout for transient TTY overlays."""
        if not getattr(self, "_in_alt_screen", False):
            return
        cols, rows = self._get_terminal_size()
        del cols
        keep = max(1, rows - max(1, reserve_bottom_lines))
        lines = getattr(self, "_transcript_lines", [])[-keep:]
        body = ("\n".join(lines) + "\n") if lines else ""
        sys.stdout.write(f"\x1b[2J\x1b[H{body}")
        sys.stdout.flush()

    def run_outside_alt_screen(self, fn: Callable[[], _T]) -> _T:
        """Temporarily leave altscreen for external full-TTY commands, then restore."""
        if not getattr(self, "_in_alt_screen", False):
            return fn()
        sys.stdout.write(_ALTSCREEN_MOUSE_OFF_AND_LEAVE)
        sys.stdout.flush()
        try:
            return fn()
        finally:
            sys.stdout.write("\x1b[?1049h\x1b[2J\x1b[H")
            sys.stdout.flush()

    def render_welcome_banner(self) -> int:
        return 0

    def clear_and_render_banner(
        self,
        *,
        push_scrollback: bool = False,
        sink_to_bottom: bool | None = None,
        extra_input_lines: int = 1,
        extra_panel_lines: int = 0,
    ) -> None:
        return None

    def get_slash_catalog(self) -> tuple[tuple[str, str], ...]:
        return SLASH_COMMANDS_ZH if self.lang == "zh" else SLASH_COMMANDS_EN

    def current_state_version(self) -> int | None:
        if self.workspace_path is None:
            return None
        try:
            st = build_workspace_status(self.workspace_path)
            return int(st["state"]["state_version"])
        except Exception:
            return None

    def current_object_ids(self) -> list[str]:
        if self.workspace_path is None:
            return []
        try:
            auth = StateAuthority(self.workspace_path)
            try:
                revs = auth.get_current_state()
                return [r.object_id for r in revs]
            finally:
                auth.close()
        except Exception:
            return []

    def current_objects_with_summary(self) -> list[tuple[str, str]]:
        """Return (object_id, kind + short text) for live TUI argument filtering."""
        if self.workspace_path is None:
            return []
        try:
            auth = StateAuthority(self.workspace_path)
            try:
                revs = auth.get_current_state()
                items: list[tuple[str, str]] = []
                for r in revs:
                    text = str(
                        r.payload.get("statement")
                        or r.payload.get("title")
                        or r.payload.get("extracted_text")
                        or ""
                    )
                    short = text[:48] + ("..." if len(text) > 48 else "")
                    items.append((r.object_id, f"[{r.kind.value}] {short}"))
                return items
            finally:
                auth.close()
        except Exception:
            return []

    def prompt_label(self) -> str:
        ver = self.current_state_version()
        if ver is not None and self.workspace_path is not None:
            return f"irh ({self.workspace_path.name}:v{ver}) > "
        return "irh (no-ws) > "

    def _collect_status_metrics(self) -> dict[str, Any]:
        cfg = load_effective_cli_config(workspace_path=self.workspace_path)
        live_on = is_real_execution_opted_in()
        ledger = get_real_call_ledger(workspace_path=self.workspace_path)
        budget_str = f"{ledger.calls_count}/{ledger.max_calls}"
        has_ws = self.workspace_path is not None
        state_ver: int | None = None
        if self.workspace_path is not None:
            try:
                st = build_workspace_status(self.workspace_path)
                ws_name = self.workspace_path.name
                state_ver = int(st["state"]["state_version"])
                mat_cnt = int(st["materials"]["snapshots"])
                obj_cnt = int(st["state"]["total_objects"])
            except Exception:
                ws_name = self.workspace_path.name
                mat_cnt = 0
                obj_cnt = 0
        else:
            ws_name = ""
            mat_cnt = 0
            obj_cnt = 0
        return {
            "live_on": live_on,
            "budget_str": budget_str,
            "has_ws": has_ws,
            "ws_name": ws_name,
            "state_version": state_ver,
            "mat_cnt": mat_cnt,
            "obj_cnt": obj_cnt,
            "confirm_on": bool(self.confirm_commit_enabled),
            "exec_model": f"{cfg.executor.provider}:{cfg.executor.model}",
            "exec_effort": cfg.executor.reasoning_effort or "",
            "rev_model": f"{cfg.reviewer.provider}:{cfg.reviewer.model}",
            "rev_effort": cfg.reviewer.reasoning_effort or "",
        }

    def _require_ws(self) -> Path | None:
        if self.workspace_path is None:
            self.console.print(
                "[yellow]No active workspace. Run [bold]/ws <path>[/bold] or [bold]/init <path>[/bold] first.[/yellow]"
            )
            return None
        return self.workspace_path

    def _persist_tui_setting(self, key: str, value: str) -> None:
        try:
            set_cli_config_value(key, value, workspace_path=self.workspace_path, scope="user")
        except Exception:
            pass

    def filter_slash_candidates(
        self, buf: str, *, limit: int | None = 8
    ) -> list[tuple[str, str, str]]:
        """Return (insert_token, display_syntax, description) matching current buffer.

        ``limit`` caps root-command, object-id, model, and help matches; ``None`` returns all.
        """
        stripped = buf.lstrip()
        if not stripped.startswith("/"):
            return []

        if " " not in stripped:
            query = stripped.lower()
            if query == "/":
                out: list[tuple[str, str, str]] = []
                for spec in COMMAND_REGISTRY:
                    group = COMMAND_GROUP_BY_ID[spec.group]
                    if group.secondary:
                        continue
                    out.append(
                        (
                            spec.name,
                            spec.syntax,
                            f"[{group.badge(self.lang)}] {spec.description(self.lang)}",
                        )
                    )
                return out[:limit]

            q_body = query.lstrip("/")
            # Priority tiers: (1) canonical prefix, (2) alias prefix, (3) substring match;
            # within each tier primary groups precede secondary groups in registry order.
            tiers: tuple[list[CommandSpec], ...] = ([], [], [], [], [], [])
            for spec in COMMAND_REGISTRY:
                group = COMMAND_GROUP_BY_ID[spec.group]
                sec = 1 if group.secondary else 0
                name_low = spec.name.lower()
                if name_low.startswith(query):
                    tiers[0 + sec].append(spec)
                elif any(alias.lower().startswith(query) for alias in spec.aliases):
                    tiers[2 + sec].append(spec)
                else:
                    haystack = " ".join(
                        (
                            name_low,
                            *(a.lower() for a in spec.aliases),
                            spec.desc_zh.lower(),
                            spec.desc_en.lower(),
                            group.id.lower(),
                            group.title_zh.lower(),
                            group.title_en.lower(),
                        )
                    )
                    if q_body in haystack:
                        tiers[4 + sec].append(spec)

            seen: set[str] = set()
            results: list[tuple[str, str, str]] = []
            for bucket in tiers:
                for spec in bucket:
                    if spec.name in seen:
                        continue
                    seen.add(spec.name)
                    group = COMMAND_GROUP_BY_ID[spec.group]
                    results.append(
                        (
                            spec.name,
                            spec.syntax,
                            f"[{group.badge(self.lang)}] {spec.description(self.lang)}",
                        )
                    )
            return results[:limit]

        cmd_head, arg_raw = stripped.split(" ", 1)
        matched_spec = COMMAND_LOOKUP.get(cmd_head.lower())
        if matched_spec is None:
            return []

        arg_lstrip = arg_raw.lstrip()
        arg_prefix = " ".join(arg_lstrip.lower().split())

        if matched_spec.arg_completer == "objects":
            objs = self._objects_for_completion()
            matches: list[tuple[str, str, str]] = []
            for oid, summary in objs:
                if not arg_prefix or arg_prefix in oid.lower() or arg_prefix in summary.lower():
                    matches.append((f"{matched_spec.name} {oid}", oid, summary))
            return matches[:limit]

        if matched_spec.arg_completer == "model":
            live_entries = self._live_models_for_completion()
            cfg = load_effective_cli_config(workspace_path=self.workspace_path)
            if " " not in arg_lstrip and not arg_lstrip.endswith(" "):
                role_items: list[tuple[str, str]] = [
                    (
                        "executor",
                        "切换执行器模型角色" if self.lang == "zh" else "Switch executor model role",
                    ),
                    (
                        "reviewer",
                        "切换评审器模型角色" if self.lang == "zh" else "Switch reviewer model role",
                    ),
                    (
                        "both",
                        "同时切换执行器与评审器"
                        if self.lang == "zh"
                        else "Switch both executor and reviewer",
                    ),
                    (
                        "search",
                        "搜索实时模型目录" if self.lang == "zh" else "Search live models",
                    ),
                    (
                        "list",
                        "查看编号模型目录" if self.lang == "zh" else "Show numbered model catalog",
                    ),
                    (
                        "free",
                        "仅查看全部免费实时模型"
                        if self.lang == "zh"
                        else "Show all free live models",
                    ),
                    (
                        "paid",
                        "仅查看全部付费实时模型"
                        if self.lang == "zh"
                        else "Show all paid live models",
                    ),
                    (
                        "all",
                        "显示全部实时模型列表" if self.lang == "zh" else "Show all live models",
                    ),
                ]
                counts_by_prov: dict[str, int] = {}
                for entry in live_entries:
                    counts_by_prov[entry.provider] = counts_by_prov.get(entry.provider, 0) + 1
                for prov in VERIFIED_CAPABILITIES:
                    cnt = counts_by_prov.get(prov, 0)
                    role_items.append(
                        (
                            prov,
                            f"筛选 {prov} 供应源 ({cnt} 个实时模型)"
                            if self.lang == "zh"
                            else f"Filter {prov} provider ({cnt} live models)",
                        )
                    )
                prefix_hits: list[tuple[str, str, str]] = []
                sub_hits: list[tuple[str, str, str]] = []
                for token, desc in role_items:
                    if not arg_prefix or token.startswith(arg_prefix):
                        prefix_hits.append((f"{matched_spec.name} {token}", token, desc))
                    elif arg_prefix in token or arg_prefix in desc.lower():
                        sub_hits.append((f"{matched_spec.name} {token}", token, desc))
                if prefix_hits or sub_hits or not arg_prefix:
                    return (prefix_hits + sub_hits)[:limit]

                tokens = parse_model_search_tokens(arg_prefix)
                s_prefix_hits: list[tuple[int, tuple[str, str, str]]] = []
                s_sub_hits: list[tuple[int, tuple[str, str, str]]] = []
                for entry in live_entries:
                    if not match_live_model_entry(entry, tokens):
                        continue
                    pm = f"{entry.provider}:{entry.model}"
                    if self.lang == "zh":
                        tier_tag = "[免费]" if entry.tier == "free" else "[付费]"
                    else:
                        tier_tag = "[Free]" if entry.tier == "free" else "[Paid]"
                    desc = f"{tier_tag} {entry.provider}"
                    pm_low = pm.lower()
                    item = (f"{matched_spec.name} executor {pm}", f"executor {pm}", desc)
                    rank = model_pin_rank(entry, cfg)
                    if pm_low.startswith(arg_prefix) or entry.model.lower().startswith(arg_prefix):
                        s_prefix_hits.append((rank, item))
                    else:
                        s_sub_hits.append((rank, item))
                s_prefix_hits.sort(key=lambda pair: pair[0])
                s_sub_hits.sort(key=lambda pair: pair[0])
                return [item for _, item in (s_prefix_hits + s_sub_hits)][:limit]

            role_tok, rest_raw = arg_lstrip.split(" ", 1)
            role_low = role_tok.lower()
            if role_low not in ("executor", "reviewer", "both", "search", "find"):
                return []
            insert_role = "executor" if role_low in ("search", "find") else role_low
            tokens = parse_model_search_tokens(rest_raw)
            model_query = " ".join(tokens)
            m_prefix_hits: list[tuple[int, tuple[str, str, str]]] = []
            m_sub_hits: list[tuple[int, tuple[str, str, str]]] = []
            for entry in live_entries:
                if not match_live_model_entry(entry, tokens):
                    continue
                pm = f"{entry.provider}:{entry.model}"
                if self.lang == "zh":
                    tier_tag = "[免费]" if entry.tier == "free" else "[付费]"
                else:
                    tier_tag = "[Free]" if entry.tier == "free" else "[Paid]"
                desc = f"{tier_tag} {entry.provider}"
                pm_low = pm.lower()
                item = (f"{matched_spec.name} {insert_role} {pm}", pm, desc)
                rank = model_pin_rank(entry, cfg)
                if (
                    not tokens
                    or pm_low.startswith(model_query)
                    or entry.model.lower().startswith(model_query)
                ):
                    m_prefix_hits.append((rank, item))
                else:
                    m_sub_hits.append((rank, item))
            m_prefix_hits.sort(key=lambda pair: pair[0])
            m_sub_hits.sort(key=lambda pair: pair[0])
            return [item for _, item in (m_prefix_hits + m_sub_hits)][:limit]

        if matched_spec.arg_completer == "effort":
            cfg = load_effective_cli_config(workspace_path=self.workspace_path)
            if " " not in arg_lstrip and not arg_lstrip.endswith(" "):
                ex_eff = cfg.executor.reasoning_effort or "default"
                rv_eff = cfg.reviewer.reasoning_effort or "default"
                effort_stage1: list[tuple[str, str]] = [
                    (
                        "executor",
                        f"执行器 ({cfg.executor.provider}:{cfg.executor.model} [{ex_eff}])"
                        if self.lang == "zh"
                        else f"Executor ({cfg.executor.provider}:{cfg.executor.model} [{ex_eff}])",
                    ),
                    (
                        "reviewer",
                        f"评审器 ({cfg.reviewer.provider}:{cfg.reviewer.model} [{rv_eff}])"
                        if self.lang == "zh"
                        else f"Reviewer ({cfg.reviewer.provider}:{cfg.reviewer.model} [{rv_eff}])",
                    ),
                    (
                        "both",
                        "同时设置执行器与评审器推理强度"
                        if self.lang == "zh"
                        else "Set reasoning effort for both roles",
                    ),
                    (
                        "show",
                        "查看两个角色模型当前与可用推理强度"
                        if self.lang == "zh"
                        else "Show available reasoning efforts for both roles",
                    ),
                ]
                e_prefix: list[tuple[str, str, str]] = []
                e_sub: list[tuple[str, str, str]] = []
                for token, desc in effort_stage1:
                    item = (f"{matched_spec.name} {token}", token, desc)
                    if not arg_prefix or token.startswith(arg_prefix):
                        e_prefix.append(item)
                    elif arg_prefix in token or arg_prefix in desc.lower():
                        e_sub.append(item)
                return (e_prefix + e_sub)[:limit]

            role_tok, rest_raw = arg_lstrip.split(" ", 1)
            role_low = role_tok.lower()
            if role_low not in ("executor", "reviewer", "both"):
                return []
            eff_prefix = rest_raw.strip().lower()
            if role_low == "executor":
                ex_avail = discover_model_reasoning_efforts(
                    cfg.executor.provider, cfg.executor.model
                )
                candidates = ["default", *ex_avail] if ex_avail else []
                cur_eff = cfg.executor.reasoning_effort or "default"
                model_tag = f"{cfg.executor.provider}:{cfg.executor.model}"
            elif role_low == "reviewer":
                rv_avail = discover_model_reasoning_efforts(
                    cfg.reviewer.provider, cfg.reviewer.model
                )
                candidates = ["default", *rv_avail] if rv_avail else []
                cur_eff = cfg.reviewer.reasoning_effort or "default"
                model_tag = f"{cfg.reviewer.provider}:{cfg.reviewer.model}"
            else:
                ex_avail = discover_model_reasoning_efforts(
                    cfg.executor.provider, cfg.executor.model
                )
                rv_avail = discover_model_reasoning_efforts(
                    cfg.reviewer.provider, cfg.reviewer.model
                )
                common = [e for e in ex_avail if e in rv_avail]
                candidates = ["default", *common] if (ex_avail or rv_avail) else []
                cur_eff = ""
                model_tag = "executor & reviewer"

            lv_prefix: list[tuple[str, str, str]] = []
            lv_sub: list[tuple[str, str, str]] = []
            for lv in candidates:
                is_cur = lv == cur_eff
                star = " ★" if is_cur else ""
                if lv == "default":
                    desc = (
                        f"恢复模型默认强度 ({model_tag}){star}"
                        if self.lang == "zh"
                        else f"Reset to model default ({model_tag}){star}"
                    )
                else:
                    desc = f"{model_tag}{star}"
                item = (f"{matched_spec.name} {role_low} {lv}", lv, desc)
                lv_low = lv.lower()
                if not eff_prefix or lv_low.startswith(eff_prefix):
                    lv_prefix.append(item)
                elif eff_prefix in lv_low:
                    lv_sub.append(item)
            return (lv_prefix + lv_sub)[:limit]

        if matched_spec.arg_completer == "help":
            help_query = arg_prefix.lstrip("/")
            help_items: list[tuple[str, str]] = [
                (
                    "all",
                    "显示全部 6 个分组与命令"
                    if self.lang == "zh"
                    else "Show all 6 groups and commands",
                )
            ]
            for g in COMMAND_GROUPS:
                help_items.append(
                    (
                        g.id,
                        f"[{'分组' if self.lang == 'zh' else 'Group'}] {g.title(self.lang)}",
                    )
                )
            for s in COMMAND_REGISTRY:
                g = COMMAND_GROUP_BY_ID[s.group]
                help_items.append(
                    (
                        s.name.lstrip("/"),
                        f"[{g.badge(self.lang)}] {s.description(self.lang)}",
                    )
                )
            h_prefix: list[tuple[str, str, str]] = []
            h_sub: list[tuple[str, str, str]] = []
            for token, desc in help_items:
                item = (f"{matched_spec.name} {token}", token, desc)
                if not help_query or token.startswith(help_query):
                    h_prefix.append(item)
                elif help_query in token or help_query in desc.lower():
                    h_sub.append(item)
            return (h_prefix + h_sub)[:limit]

        if matched_spec.arg_options:
            o_prefix: list[tuple[str, str, str]] = []
            o_sub: list[tuple[str, str, str]] = []
            for opt in matched_spec.arg_options:
                val_low = opt.value.lower()
                desc = opt.description(self.lang)
                item = (f"{matched_spec.name} {opt.value}", opt.value, desc)
                if not arg_prefix or val_low.startswith(arg_prefix):
                    o_prefix.append(item)
                elif (
                    arg_prefix in val_low
                    or arg_prefix in opt.desc_zh.lower()
                    or arg_prefix in opt.desc_en.lower()
                ):
                    o_sub.append(item)
            return (o_prefix + o_sub)[:limit]

        return []

    def _get_terminal_size(self) -> tuple[int, int]:
        for stream in (sys.stdout, sys.stdin, sys.stderr):
            try:
                if stream.isatty():
                    sz = os.get_terminal_size(stream.fileno())
                    if sz.columns >= 40 and sz.lines >= 8:
                        return sz.columns, sz.lines
            except Exception:
                pass
        fallback = shutil.get_terminal_size((88, 24))
        return fallback.columns, fallback.lines

    def _live_models_for_completion(self) -> list[LiveModelEntry]:
        """Live model catalog for argument completion, fetched at most once per prompt."""
        if not self._completion_cache_enabled:
            return discover_live_model_catalog(
                workspace_path=self.workspace_path,
                include_cli_probe=True,
                force_refresh=False,
            )
        cached = self._completion_models_cache
        if cached is None:
            cached = discover_live_model_catalog(
                workspace_path=self.workspace_path,
                include_cli_probe=True,
                force_refresh=False,
            )
            self._completion_models_cache = cached
        return cached

    def _objects_for_completion(self) -> list[tuple[str, str]]:
        """Object summaries for argument completion, fetched at most once per prompt."""
        if not self._completion_cache_enabled:
            return self.current_objects_with_summary()
        cached = self._completion_objects_cache
        if cached is None:
            cached = self.current_objects_with_summary()
            self._completion_objects_cache = cached
        return cached

    def _get_prompt_app(self) -> tuple[Application[str], Buffer, Buffer]:
        if (
            self._pt_app is not None
            and self._pt_buffer is not None
            and self._pt_search_buffer is not None
        ):
            return self._pt_app, self._pt_buffer, self._pt_search_buffer

        def accept(buff: Buffer) -> bool:
            get_app().exit(result=buff.document.text, style="class:accepted")
            return True

        default_buffer = Buffer(
            name=DEFAULT_BUFFER,
            history=_SessionHistory(lambda: self.history),
            completer=ThreadedCompleter(_SlashCompleter(self)),
            complete_while_typing=True,
            multiline=True,
            accept_handler=accept,
        )
        search_buffer = Buffer(name=SEARCH_BUFFER)
        search_toolbar = SearchToolbar(search_buffer, ignore_case=True)

        @Condition
        def display_placeholder() -> bool:
            return default_buffer.text == "" and not get_app().is_done

        def get_placeholder() -> FormattedText:
            text = (
                "输入研究问题，/ 打开命令，? 查看快捷键"
                if self.lang == "zh"
                else "Ask a research question, / for commands, ? for shortcuts"
            )
            return FormattedText([("class:placeholder", text)])

        def get_line_prefix(line_number: int, wrap_count: int) -> AnyFormattedText:
            if line_number == 0 and wrap_count == 0:
                style = "class:prompt-done" if get_app().is_done else "class:prompt"
                return FormattedText([(style, "› ")])
            return FormattedText([("class:prompt-continuation", "… ")])

        input_control = BufferControl(
            buffer=default_buffer,
            search_buffer_control=search_toolbar.control,
            input_processors=[
                HighlightIncrementalSearchProcessor(),
                HighlightSelectionProcessor(),
                ConditionalProcessor(
                    AfterInput(get_placeholder),
                    filter=display_placeholder,
                ),
            ],
            include_default_input_processors=False,
            preview_search=True,
        )
        input_window = Window(
            input_control,
            height=Dimension(min=1, max=8) if self._in_alt_screen else None,
            dont_extend_height=True,
            wrap_lines=True,
            get_line_prefix=get_line_prefix,
        )

        def get_status_formatted_text() -> ANSI:
            app_now = get_app()
            cols = max(20, app_now.output.get_size().columns)
            if (
                self._in_alt_screen
                and app_now.is_done
                and app_now.exit_style not in ("class:aborting", "class:exiting")
            ):
                loading_msg = _loading_status_text(default_buffer.text, self.lang)
                if loading_msg:
                    return ANSI(f" \x1b[33m{_trim_display(loading_msg, max(1, cols - 1))}\x1b[0m")
            cached = self._status_render_cache
            if cached is not None and cached[0] == cols and cached[1] == self.lang:
                return cached[2]
            metrics = self._current_status_metrics
            if metrics is None:
                metrics = self._collect_status_metrics()
                self._current_status_metrics = metrics
            rows = format_compact_status(metrics, cols, self.lang)
            ansi_val = ANSI("\n".join(rows))
            self._status_render_cache = (cols, self.lang, ansi_val)
            return ansi_val

        def get_shortcut_panel_text() -> FormattedText:
            cols = max(20, get_app().output.get_size().columns)
            if self.lang == "zh":
                line1 = " Enter 发送 · Alt+Enter 换行 · Tab 补全 · ↑↓ 历史/菜单 · PgUp/PgDn 滚屏 · Ctrl+R 搜历史"
                line2 = " Esc 取消/清空 · Ctrl+L 清屏 · Ctrl+D 退出 · ? 隐藏快捷键"
            else:
                line1 = (
                    " Enter send · Alt+Enter newline · Tab complete"
                    " · Up/Down history · PgUp/PgDn scroll · Ctrl+R search"
                )
                line2 = " Esc cancel/clear · Ctrl+L clear · Ctrl+D quit · ? hide shortcuts"
            return FormattedText(
                [
                    (
                        "class:shortcut-panel",
                        f"{_trim_display(line1, cols)}\n{_trim_display(line2, cols)}",
                    )
                ]
            )

        menu_visible = has_focus(default_buffer) & has_completions

        def get_top_sep_text() -> FormattedText:
            cols = max(10, get_app().output.get_size().columns)
            off = getattr(self, "_transcript_scroll", 0)
            if off <= 0:
                return FormattedText([("class:separator", "─" * cols)])
            hint = (
                f" ↑ 已向上滚动 {off} 行 · PgDn / 滚轮回到底部 "
                if self.lang == "zh"
                else f" ↑ Scrolled up {off} lines · PgDn / wheel for bottom "
            )
            hint_trimmed = _trim_display(hint, max(4, cols - 4))
            hw = _display_width(hint_trimmed)
            if hw >= cols:
                return FormattedText([("class:scroll-badge", hint_trimmed)])
            left_n = min(3, (cols - hw) // 2)
            right_n = max(0, cols - left_n - hw)
            return FormattedText(
                [
                    ("class:separator", "─" * left_n),
                    ("class:scroll-badge", hint_trimmed),
                    ("class:separator", "─" * right_n),
                ]
            )

        top_sep: AnyContainer
        bottom_sep: AnyContainer
        if self._in_alt_screen:
            top_sep = Window(
                FormattedTextControl(get_top_sep_text),
                height=1,
                dont_extend_height=True,
            )
            bottom_sep = Window(
                height=1,
                char="─",
                style="class:separator",
                dont_extend_height=True,
            )
            status_bar = ConditionalContainer(
                Window(
                    FormattedTextControl(get_status_formatted_text),
                    dont_extend_height=True,
                    wrap_lines=False,
                ),
                filter=is_done | ~menu_visible,
            )
        else:
            top_sep = ConditionalContainer(
                Window(height=1, char="─", style="class:separator", dont_extend_height=True),
                filter=~is_done,
            )
            bottom_sep = ConditionalContainer(
                Window(height=1, char="─", style="class:separator", dont_extend_height=True),
                filter=~is_done,
            )
            status_bar = ConditionalContainer(
                Window(
                    FormattedTextControl(get_status_formatted_text),
                    dont_extend_height=True,
                    wrap_lines=False,
                ),
                filter=~is_done & ~menu_visible,
            )
        completions_menu = ConditionalContainer(
            CompletionsMenu(max_height=8, scroll_offset=1),
            filter=menu_visible & ~is_done,
        )
        search_bar = ConditionalContainer(search_toolbar, filter=~is_done)
        shortcut_panel = ConditionalContainer(
            Window(
                FormattedTextControl(get_shortcut_panel_text),
                dont_extend_height=True,
                wrap_lines=False,
            ),
            filter=Condition(lambda: self._show_help_panel) & ~is_done & ~menu_visible,
        )

        bottom_chrome: list[AnyContainer] = [
            top_sep,
            input_window,
            bottom_sep,
            status_bar,
            completions_menu,
            search_bar,
            shortcut_panel,
        ]
        if self._in_alt_screen:

            def get_transcript_height() -> Dimension:
                rows = max(6, get_app().output.get_size().rows)
                if get_app().is_done:
                    in_lines = min(8, max(1, default_buffer.document.line_count))
                    avail = max(1, rows - (in_lines + 4))
                    return Dimension(min=1, preferred=avail, max=avail)
                return Dimension(min=1, preferred=max(1, rows - 4), weight=1)

            transcript_window = Window(
                content=_TranscriptControl(self),
                height=get_transcript_height,
                dont_extend_height=False,
                wrap_lines=False,
            )
            root_container = HSplit([transcript_window, *bottom_chrome])
        else:
            root_container = HSplit(bottom_chrome)
        layout = Layout(root_container, focused_element=input_window)

        def on_toggle_help() -> None:
            self._show_help_panel = not self._show_help_panel

        def on_clear_screen() -> None:
            if self._in_alt_screen:
                self._transcript_lines.clear()
                self._ansi_line_cache.clear()
                self._transcript_scroll = 0
                cols, _ = self._get_terminal_size()
                self.console.width = max(40, cols)
                self.render_welcome_banner()
                get_app().invalidate()
                return
            input_lines = max(1, default_buffer.document.line_count)
            panel_lines = 2 if self._show_help_panel else 0

            def _do_clear() -> None:
                self.clear_and_render_banner(
                    push_scrollback=False,
                    sink_to_bottom=True,
                    extra_input_lines=input_lines,
                    extra_panel_lines=panel_lines,
                )

            run_in_terminal(_do_clear)

        def on_reset_scroll() -> None:
            self._transcript_scroll = 0

        kb = _build_prompt_key_bindings(
            default_buffer,
            on_toggle_help=on_toggle_help,
            on_clear_screen=on_clear_screen,
            is_help_visible=lambda: self._show_help_panel,
            on_scroll=self._scroll_transcript if self._in_alt_screen else None,
            get_page_step=(lambda: max(1, self._last_transcript_height - 2))
            if self._in_alt_screen
            else None,
            is_scrolled=(lambda: self._transcript_scroll > 0) if self._in_alt_screen else None,
            on_reset_scroll=on_reset_scroll if self._in_alt_screen else None,
        )

        app: Application[str] = Application(
            layout=layout,
            key_bindings=kb,
            style=_PROMPT_STYLE,
            full_screen=self._in_alt_screen,
            erase_when_done=False,
            mouse_support=self._in_alt_screen,
            output=self.get_shared_alt_output(),
        )
        # Bare Esc shares a prefix with Alt+<key>; keep its resolution delay short.
        app.ttimeoutlen = 0.05
        app.timeoutlen = 0.25

        self._pt_app = app
        self._pt_buffer = default_buffer
        self._pt_search_buffer = search_buffer
        return app, default_buffer, search_buffer

    def read_tui_line(self) -> str:
        """Read one (possibly multi-line) input with completion menu and compact status line."""
        if not sys.stdin.isatty() or not sys.stdout.isatty():
            return input(self.prompt_label())

        typeahead = _take_printable_typeahead(self._input_byte_buffer)
        self._completion_objects_cache = None
        self._completion_models_cache = None
        self._completion_cache_enabled = True
        self._current_status_metrics = self._collect_status_metrics()
        self._status_render_cache = None
        self._show_help_panel = False
        app, default_buffer, search_buffer = self._get_prompt_app()
        default_buffer.reset(Document(typeahead))
        search_buffer.reset()
        try:
            return app.run()
        finally:
            self._completion_cache_enabled = False
            self._completion_objects_cache = None
            self._completion_models_cache = None


_PROMPT_STYLE = Style.from_dict(
    {
        "separator": "ansibrightblack",
        "scroll-badge": "bold ansiyellow",
        "prompt": "bold ansicyan",
        "prompt-done": "ansibrightblack",
        "placeholder": "#808080",
        "prompt-continuation": "#808080",
        "shortcut-panel": "#808080",
    }
)


class _SessionHistory(History):
    """Expose the session's sanitized history to prompt_toolkit without a second store.

    Persistence and secret redaction stay in ``InteractiveShellSession.record_history``;
    raw accepted input is never kept here, so redacted keys cannot be recalled with Up.
    """

    def __init__(self, entries: Callable[[], list[str]]) -> None:
        super().__init__()
        self._entries = entries

    def load_history_strings(self) -> Iterable[str]:
        return list(reversed(self._entries()))

    async def load(self) -> AsyncGenerator[str, None]:
        for item in reversed(list(self._entries())):
            yield item

    def get_strings(self) -> list[str]:
        return list(self._entries())

    def append_string(self, string: str) -> None:
        return None

    def store_string(self, string: str) -> None:
        return None


class _SlashCompleter(Completer):
    """Adapt ``filter_slash_candidates`` (whole-line replacements) to prompt_toolkit."""

    def __init__(self, session: TerminalIoMixin) -> None:
        self._session = session

    def get_completions(
        self, document: Document, complete_event: CompleteEvent
    ) -> Iterable[Completion]:
        text = document.text_before_cursor
        if "\n" in document.text or document.text_after_cursor.strip():
            return
        if not text.lstrip().startswith("/"):
            return
        for insert, syntax, desc in self._session.filter_slash_candidates(text, limit=None):
            yield Completion(
                insert,
                start_position=-len(text),
                display=syntax,
                display_meta=desc,
            )


def _build_prompt_key_bindings(
    default_buffer: Buffer,
    *,
    on_toggle_help: Callable[[], None] | None = None,
    on_clear_screen: Callable[[], None] | None = None,
    is_help_visible: Callable[[], bool] | None = None,
    on_scroll: Callable[[int], None] | None = None,
    get_page_step: Callable[[], int] | None = None,
    is_scrolled: Callable[[], bool] | None = None,
    on_reset_scroll: Callable[[], None] | None = None,
) -> KeyBindings:
    kb = KeyBindings()
    default_focused = has_focus(default_buffer)

    @kb.add("enter", filter=default_focused)
    def _submit(event: KeyPressEvent) -> None:
        buf = event.current_buffer
        state = buf.complete_state
        if state is not None and state.current_completion is not None:
            # A menu item was explicitly chosen: apply it and let the user add arguments.
            buf.complete_state = None
            return
        buf.validate_and_handle()

    # Ctrl+J keeps prompt_toolkit's default (acts as Enter): a cooked-mode tty turns an Enter
    # typed during a running command into '\n', which must still submit.
    @kb.add("escape", "enter", filter=default_focused)
    def _newline(event: KeyPressEvent) -> None:
        event.current_buffer.insert_text("\n")

    @kb.add("escape", filter=default_focused)
    def _escape(event: KeyPressEvent) -> None:
        buf = event.current_buffer
        if buf.complete_state is not None:
            buf.cancel_completion()
        elif buf.text:
            buf.reset()
        elif is_help_visible is not None and is_help_visible() and on_toggle_help is not None:
            on_toggle_help()
        elif is_scrolled is not None and is_scrolled() and on_reset_scroll is not None:
            on_reset_scroll()

    if on_scroll is not None:

        @kb.add("pageup", filter=default_focused)
        def _scroll_page_up(_event: KeyPressEvent) -> None:
            step = get_page_step() if get_page_step is not None else 10
            on_scroll(step)

        @kb.add("pagedown", filter=default_focused)
        def _scroll_page_down(_event: KeyPressEvent) -> None:
            step = get_page_step() if get_page_step is not None else 10
            on_scroll(-step)

        @kb.add("s-up", filter=default_focused)
        def _scroll_line_up(_event: KeyPressEvent) -> None:
            on_scroll(3)

        @kb.add("s-down", filter=default_focused)
        def _scroll_line_down(_event: KeyPressEvent) -> None:
            on_scroll(-3)

    @kb.add("?", filter=default_focused & Condition(lambda: default_buffer.text == ""))
    def _toggle_help(event: KeyPressEvent) -> None:
        if on_toggle_help is not None:
            on_toggle_help()

    @kb.add("c-l", filter=default_focused)
    def _clear_screen(event: KeyPressEvent) -> None:
        if on_clear_screen is not None:
            on_clear_screen()

    @kb.add("c-c", filter=default_focused)
    @kb.add("<sigint>")
    def _keyboard_interrupt(event: KeyPressEvent) -> None:
        event.app.exit(exception=KeyboardInterrupt(), style="class:aborting")

    @kb.add("c-d", filter=default_focused & Condition(lambda: not default_buffer.text))
    def _eof(event: KeyPressEvent) -> None:
        event.app.exit(exception=EOFError(), style="class:exiting")

    return kb


def _loading_status_text(raw_text: str, lang: str) -> str | None:
    """Return immediate single-line progress text shown after submitting a command."""
    stripped = raw_text.strip().lower()
    if not stripped:
        return None
    cmd = stripped.split(None, 1)[0]
    if cmd in ("/quit", "/exit", "/q"):
        return None
    is_zh = lang != "en"
    if cmd in ("/model", "/models"):
        return "⏳ 正在实时拉取模型目录..." if is_zh else "⏳ Loading live model catalog..."
    if cmd in ("/effort", "/reasoning", "/thinking"):
        return (
            "⏳ 正在读取模型可用推理强度..." if is_zh else "⏳ Loading model reasoning efforts..."
        )
    if cmd in ("/settings", "/setting"):
        return (
            "⏳ 正在打开设置中心并同步实时模型..."
            if is_zh
            else "⏳ Opening Settings & syncing live models..."
        )
    if cmd == "/probe" or stripped.startswith("/auth status"):
        return "⏳ 正在探测供应源状态..." if is_zh else "⏳ Probing provider status..."
    return "⏳ 正在执行..." if is_zh else "⏳ Running..."


def _short_model_name(spec: str) -> str:
    """Extract short model name from 'provider:model' or 'provider:org/model'."""
    s = spec.strip()
    if ":" in s and ("/" not in s or s.index(":") < s.index("/")):
        s = s.split(":", 1)[1]
    if "/" in s:
        s = s.rsplit("/", 1)[-1]
    return s


def _segments_display_width(segs: list[tuple[str, str]]) -> int:
    return sum(_display_width(text) for _, text in segs)


def _render_segments(segs: list[tuple[str, str]]) -> str:
    return "".join(f"{style}{text}\x1b[0m" if style else text for style, text in segs)


def _trim_segments(segs: list[tuple[str, str]], max_width: int) -> list[tuple[str, str]]:
    if _segments_display_width(segs) <= max_width:
        return segs
    if max_width <= 0:
        return []
    if max_width == 1:
        return [("", "…")]
    budget = max_width - 1
    out: list[tuple[str, str]] = []
    used = 0
    for style, text in segs:
        if used >= budget:
            break
        acc: list[str] = []
        for ch in text:
            cw = _char_width(ch)
            if used + cw > budget:
                break
            acc.append(ch)
            used += cw
        if acc:
            out.append((style, "".join(acc)))
        if used >= budget and len("".join(acc)) < len(text):
            break
    out.append(("\x1b[2m", "…"))
    return out


def _trim_display_with_ellipsis(text: str, max_width: int) -> str:
    if max_width <= 0:
        return ""
    if _display_width(text) <= max_width:
        return text
    if max_width == 1:
        return "…"
    return _trim_display(text, max_width - 1) + "…"


def format_compact_status(metrics: dict[str, Any], width: int, lang: str = "zh") -> list[str]:
    """Render compact 1-2 line ANSI status bar that never wraps past ``width``."""
    width = max(1, int(width))
    is_zh = lang != "en"

    live_on = bool(metrics["live_on"])
    budget_str = str(metrics["budget_str"])
    has_ws = bool(metrics["has_ws"])
    raw_ws_name = str(metrics["ws_name"])
    state_ver = metrics.get("state_version")
    mat_cnt = int(metrics["mat_cnt"])
    obj_cnt = int(metrics["obj_cnt"])
    confirm_on = bool(metrics["confirm_on"])

    exec_model = str(metrics["exec_model"])
    exec_effort = str(metrics["exec_effort"])
    rev_model = str(metrics["rev_model"])
    rev_effort = str(metrics["rev_effort"])

    left_segs: list[tuple[str, str]] = [("", " ")]
    if live_on:
        left_segs.append(("\x1b[32m", "● LIVE"))
    else:
        left_segs.append(("\x1b[33m", "○ OFFLINE"))
    left_segs.append(("", "  "))

    if has_ws:
        ws_label = f"{raw_ws_name} v{state_ver}" if state_ver is not None else raw_ws_name
        left_segs.append(("", ws_label))
        left_segs.append(("\x1b[2m", " · "))
        left_segs.append(
            ("", f"资料 {mat_cnt} · 结论 {obj_cnt}" if is_zh else f"Mat {mat_cnt} · Obj {obj_cnt}")
        )
    else:
        left_segs.append(("\x1b[2;33m", "未挂载" if is_zh else "no workspace"))

    if live_on:
        left_segs.append(("\x1b[2m", " · "))
        left_segs.append(("", f"预算 {budget_str}" if is_zh else f"Budget {budget_str}"))

    if confirm_on:
        left_segs.append(("\x1b[2m", " · "))
        left_segs.append(("\x1b[36m", "确认入库" if is_zh else "confirm"))

    exec_short = _short_model_name(exec_model)
    rev_short = _short_model_name(rev_model)

    exec_with_eff = f"{exec_short} [{exec_effort}]" if (exec_short and exec_effort) else exec_short
    rev_with_eff = f"{rev_short} [{rev_effort}]" if (rev_short and rev_effort) else rev_short

    if exec_with_eff and rev_with_eff:
        right_with_eff = (
            exec_with_eff if exec_with_eff == rev_with_eff else f"{exec_with_eff} · {rev_with_eff}"
        )
    else:
        right_with_eff = exec_with_eff or rev_with_eff

    if exec_short and rev_short:
        right_no_eff = exec_short if exec_short == rev_short else f"{exec_short} · {rev_short}"
    else:
        right_no_eff = exec_short or rev_short

    left_w = _segments_display_width(left_segs)
    min_gap = 2

    if right_with_eff:
        rw = _display_width(right_with_eff)
        if left_w + min_gap + rw <= width:
            gap = " " * (width - left_w - rw)
            return [f"{_render_segments(left_segs)}{gap}\x1b[2m{right_with_eff}\x1b[0m"]

    if right_no_eff:
        rnw = _display_width(right_no_eff)
        if left_w + min_gap + rnw <= width:
            gap = " " * (width - left_w - rnw)
            return [f"{_render_segments(left_segs)}{gap}\x1b[2m{right_no_eff}\x1b[0m"]

    line1 = _render_segments(_trim_segments(left_segs, width))
    if not right_no_eff:
        return [line1]
    if width == 1:
        return [line1, "\x1b[2m…\x1b[0m"]
    trimmed_right = _trim_display_with_ellipsis(right_no_eff, width - 1)
    line2 = f" \x1b[2m{trimmed_right}\x1b[0m"
    return [line1, line2]


def _take_printable_typeahead(buffer: bytearray) -> str:
    """Turn keys typed during a run into a pre-filled draft (never auto-submitted)."""
    if not buffer:
        return ""
    text = bytes(buffer).decode("utf-8", errors="ignore")
    buffer.clear()
    out: list[str] = []
    for ch in text:
        if ch in "\r\n" or not ch.isprintable():
            break
        out.append(ch)
    return "".join(out)


def _readline_completion_options(session: TerminalIoMixin, line_buf: str, text: str) -> list[str]:
    """Compute prefix-safe, deduplicated readline completion strings for current token."""
    line_stripped = line_buf.lstrip()
    options: list[str] = []
    seen: set[str] = set()
    if not line_stripped or (line_stripped.startswith("/") and " " not in line_stripped):
        query = line_stripped if line_stripped else "/"
        cands = session.filter_slash_candidates(query, limit=None)
        for insert, _, _ in cands:
            if text and not insert.startswith(text):
                continue
            opt = f"{insert} "
            if opt not in seen:
                seen.add(opt)
                options.append(opt)
        return options

    if line_stripped.startswith("/"):
        cands = session.filter_slash_candidates(line_stripped, limit=None)
        before_word = line_stripped[: len(line_stripped) - len(text)] if text else line_stripped
        typed_arg_words = before_word.split()[1:]
        text_low = text.lower()
        for insert, _, _ in cands:
            insert_arg_words = insert.split()[1:]
            if not insert_arg_words:
                continue
            if len(insert_arg_words) >= len(typed_arg_words) and [
                w.lower() for w in insert_arg_words[: len(typed_arg_words)]
            ] == [w.lower() for w in typed_arg_words]:
                remainder = " ".join(insert_arg_words[len(typed_arg_words) :])
                if not remainder:
                    continue
                if text and not remainder.lower().startswith(text_low):
                    continue
                if remainder not in seen:
                    seen.add(remainder)
                    options.append(remainder)
    return options


def _setup_readline_completion(session: TerminalIoMixin) -> None:
    try:
        import readline
    except ImportError:
        return

    def completer(text: str, state: int) -> str | None:
        options = _readline_completion_options(session, readline.get_line_buffer(), text)
        if state < len(options):
            return options[state]
        return None

    readline.set_completer_delims(" \t\n")
    readline.set_completer(completer)
    if "libedit" in getattr(readline, "__doc__", ""):
        readline.parse_and_bind("bind ^I rl_complete")
    else:
        readline.parse_and_bind("tab: complete")


def _char_width(ch: str) -> int:
    if unicodedata.combining(ch):
        return 0
    eaw = unicodedata.east_asian_width(ch)
    return 2 if eaw in ("W", "F") else 1


def _display_width(text: str) -> int:
    return sum(_char_width(c) for c in text)


def _trim_display(text: str, max_width: int) -> str:
    w = 0
    out: list[str] = []
    for ch in text:
        cw = _char_width(ch)
        if w + cw > max_width:
            break
        out.append(ch)
        w += cw
    return "".join(out)


def _pad_or_trim_display(text: str, target_width: int) -> str:
    trimmed = _trim_display(text, target_width)
    w = _display_width(trimmed)
    if w < target_width:
        return trimmed + (" " * (target_width - w))
    return trimmed


def _esc_interrupt_monitor_loop(
    cancel_event: threading.Event,
    stop_monitor: threading.Event,
    cancel_callbacks: list[Callable[[], Any]],
    input_byte_buffer: bytearray | None = None,
    on_cancel: Callable[[], None] | None = None,
) -> None:
    """Monitor stdin during long-running pipeline stages so bare Esc cancels immediately."""
    if not sys.stdin.isatty():
        return
    try:
        import termios
        import tty

        fd = sys.stdin.fileno()
        old = termios.tcgetattr(fd)
    except Exception:
        return

    def _trigger_cancel() -> None:
        cancel_event.set()
        if on_cancel is not None:
            try:
                on_cancel()
            except Exception:
                pass
        else:
            sys.stdout.write(
                "\r\x1b[2K  \x1b[1;33m⚡ 已收到 Esc 中断信号，正在终止当前子进程... (Esc received, cancelling...)\x1b[0m\r\n"
            )
            sys.stdout.flush()
        for cb in list(cancel_callbacks):
            try:
                cb()
            except Exception:
                pass

    try:
        tty.setcbreak(fd, termios.TCSANOW)
        while not stop_monitor.is_set():
            if cancel_event.is_set():
                for cb in list(cancel_callbacks):
                    try:
                        cb()
                    except Exception:
                        pass
                time.sleep(0.04)
                continue
            rlist, _, _ = select.select([fd], [], [], 0.04)
            if not rlist:
                continue
            chunk = os.read(fd, 1024)
            if not chunk:
                continue
            # Disambiguate bare Esc from split escape sequences (\x1b followed shortly by [A, O, Alt+key).
            if chunk.endswith(b"\x1b"):
                r_peek, _, _ = select.select([fd], [], [], 0.025)
                if r_peek:
                    more = os.read(fd, 1024)
                    if more:
                        chunk += more
                        if more in (b"[", b"O"):
                            r_tail, _, _ = select.select([fd], [], [], 0.015)
                            if r_tail:
                                tail = os.read(fd, 1024)
                                if tail:
                                    chunk += tail

            if b"\x1b" in chunk:
                if all(b == 0x1B for b in chunk):
                    _trigger_cancel()
                    continue
                if chunk.startswith(b"\x1b"):
                    # CSI/SS3/Alt escape sequence: neither cancel nor pollute typeahead buffer.
                    continue
                esc_idx = chunk.index(b"\x1b")
                prefix = chunk[:esc_idx]
                esc_tail = chunk[esc_idx:]
                if input_byte_buffer is not None and prefix:
                    input_byte_buffer.extend(prefix)
                if all(b == 0x1B for b in esc_tail):
                    _trigger_cancel()
                continue

            if input_byte_buffer is not None:
                input_byte_buffer.extend(chunk)
    except Exception:
        pass
    finally:
        try:
            termios.tcsetattr(fd, termios.TCSANOW, old)
        except Exception:
            pass
