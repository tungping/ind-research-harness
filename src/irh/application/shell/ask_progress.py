"""Thread-safe Rich Live progress view, log writer, and lifecycle controller for '/ask'."""

from __future__ import annotations

import secrets
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, TextIO

from prompt_toolkit.application import Application
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent
from prompt_toolkit.layout import Layout, Window
from prompt_toolkit.layout.controls import BufferControl
from prompt_toolkit.layout.processors import BeforeInput
from rich.console import Console, ConsoleOptions, Group, RenderableType, RenderResult
from rich.live import Live
from rich.text import Text

from irh.application.shell.terminal_io import (
    _display_width,
    _esc_interrupt_monitor_loop,
    _pad_or_trim_display,
    _short_model_name,
    _trim_display_with_ellipsis,
)

StageStatus = Literal["pending", "running", "done", "cancelled", "failed"]

_CORE_STAGE_ORDER: tuple[str, ...] = (
    "1_CONTRACT",
    "2_EXECUTOR",
    "3_REVIEWER",
    "4_QA_GATE",
    "5_COMMIT",
)

_STAGE_LABELS_ZH: dict[str, str] = {
    "0_AGENT_SEARCH": "0/5 AI 联网检索",
    "1_CONTRACT": "1/5 锁定研究契约",
    "2_EXECUTOR": "2/5 执行器深度研究",
    "3_REVIEWER": "3/5 独立双盲评审",
    "4_QA_GATE": "4/5 确定性质检门禁",
    "5_COMMIT": "5/5 写入知识库",
    "6_SECOND_HOP_SEARCH": "6/7 二跳补采",
    "7_SECOND_HOP_SYNTHESIS": "7/7 二跳综合",
}

_STAGE_LABELS_EN: dict[str, str] = {
    "0_AGENT_SEARCH": "0/5 Agent Web Search",
    "1_CONTRACT": "1/5 Research Contract",
    "2_EXECUTOR": "2/5 Executor Analysis",
    "3_REVIEWER": "3/5 Independent Reviewer",
    "4_QA_GATE": "4/5 5-Stage QA Gate",
    "5_COMMIT": "5/5 Canonical State Commit",
    "6_SECOND_HOP_SEARCH": "6/7 Second-Hop Search",
    "7_SECOND_HOP_SYNTHESIS": "7/7 Second-Hop Synthesis",
}

_STAGE_ALIAS_MAP: dict[str, str] = {
    "3_REVIEWER_BLIND": "3_REVIEWER",
    "3_REVIEWER_COMPARE": "3_REVIEWER",
}


def _utc_iso_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class _StageEntry:
    key: str
    label: str
    status: StageStatus = "pending"
    detail: str = ""
    started_at: float | None = None
    elapsed_s: float | None = None


class AskProgressState:
    """Thread-safe state tracker and width-safe Rich renderer for '/ask' execution."""

    def __init__(
        self,
        question: str,
        executor_label: str,
        reviewer_label: str,
        *,
        lang: str = "zh",
        log_file: TextIO | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._clock = clock or time.monotonic
        self.question = " ".join(question.split())
        self.executor_label = executor_label
        self.reviewer_label = reviewer_label
        self.lang = "en" if str(lang).lower().startswith("en") else "zh"
        self._log_file: TextIO | None = log_file
        self._started_at = self._clock()
        self._finished_elapsed_s: float | None = None
        self._finished = False

        self.cancelling = False
        self.latest_activity = ""
        self.activity_count = 0

        labels = _STAGE_LABELS_EN if self.lang == "en" else _STAGE_LABELS_ZH
        self._stages: list[_StageEntry] = [
            _StageEntry(key=k, label=labels[k]) for k in _CORE_STAGE_ORDER
        ]

    def _stage_label(self, key: str) -> str:
        labels = _STAGE_LABELS_EN if self.lang == "en" else _STAGE_LABELS_ZH
        return labels.get(key, key)

    def _find_stage(self, canonical_key: str) -> _StageEntry | None:
        for st in self._stages:
            if st.key == canonical_key:
                return st
        return None

    def _write_log(self, tag: str, message: str) -> None:
        if self._log_file is None:
            return
        try:
            self._log_file.write(f"[{_utc_iso_now()}] [{tag}] {message}\n")
            self._log_file.flush()
        except Exception:
            pass

    def enter_stage(self, stage_key: str, detail: str = "") -> None:
        """Transition into a pipeline stage, merging sub-stages and writing to log."""
        canonical_key = _STAGE_ALIAS_MAP.get(stage_key, stage_key)
        clean_detail = " ".join(str(detail).split())
        now = self._clock()

        with self._lock:
            hop2 = self._find_stage("7_SECOND_HOP_SYNTHESIS")
            if hop2 is not None and hop2.status == "running" and canonical_key in _CORE_STAGE_ORDER:
                # Hop-2 synthesis invokes _execute_research_hop which re-emits 1..5 stages;
                # keep 7_SECOND_HOP_SYNTHESIS active and surface the sub-step in its detail.
                sub_lbl = self._stage_label(canonical_key)
                hop2.detail = f"{sub_lbl}: {clean_detail}" if clean_detail else sub_lbl
                self._write_log("STAGE", f"{stage_key} -> 7_SECOND_HOP_SYNTHESIS: {clean_detail}")
                return

            for st in self._stages:
                if st.status == "running" and st.key != canonical_key:
                    st.status = "done"
                    if st.started_at is not None:
                        st.elapsed_s = max(0.0, now - st.started_at)

            target = self._find_stage(canonical_key)
            if target is None:
                target = _StageEntry(key=canonical_key, label=self._stage_label(canonical_key))
                if canonical_key == "0_AGENT_SEARCH":
                    self._stages.insert(0, target)
                else:
                    self._stages.append(target)

            if target.status != "running":
                target.status = "running"
                target.started_at = now
                target.elapsed_s = None
            elif target.started_at is None:
                target.started_at = now

            if clean_detail:
                target.detail = clean_detail

            log_msg = (
                f"{canonical_key} ({stage_key}): {clean_detail}"
                if stage_key != canonical_key
                else f"{canonical_key}: {clean_detail}"
            )
            self._write_log("STAGE", log_msg)

    def record_activity(self, line: str) -> None:
        """Collapse a progress line into single-line activity and append to log."""
        clean = " ".join(str(line).split())
        if not clean:
            return
        with self._lock:
            self.latest_activity = clean
            self.activity_count += 1
            self._write_log("TOOL", clean)

    def mark_cancelling(self) -> None:
        """Mark the pipeline as cancelling due to Esc or Ctrl+C."""
        now = self._clock()
        with self._lock:
            self.cancelling = True
            for st in self._stages:
                if st.status == "running":
                    st.status = "cancelled"
                    if st.started_at is not None:
                        st.elapsed_s = max(0.0, now - st.started_at)
            self._write_log("CANCEL", "Cancellation requested by user")

    def finish(self, ok: bool, summary: str = "") -> None:
        """Finalize any still-running stage, write end record, and close log handle."""
        now = self._clock()
        with self._lock:
            if not self._finished:
                self._finished = True
                self._finished_elapsed_s = max(0.0, now - self._started_at)
                for st in self._stages:
                    if st.status == "running":
                        st.status = "cancelled" if self.cancelling else ("done" if ok else "failed")
                        if st.started_at is not None:
                            st.elapsed_s = max(0.0, now - st.started_at)
                status_tag = "cancelled" if self.cancelling else ("ok" if ok else "failed")
                clean_summary = " ".join(summary.split())
                msg = f"status={status_tag} elapsed={self._finished_elapsed_s:.2f}s"
                if clean_summary:
                    msg += f" {clean_summary}"
                self._write_log("END", msg)
            if self._log_file is not None:
                try:
                    self._log_file.close()
                except Exception:
                    pass
                self._log_file = None

    def stage_snapshot(self) -> list[tuple[str, str, StageStatus, str, float | None]]:
        """Return a thread-safe snapshot of visible stages for inspection or tests."""
        with self._lock:
            return [(st.key, st.label, st.status, st.detail, st.elapsed_s) for st in self._stages]

    def render(self, width: int) -> RenderableType:
        """Render the compact fixed-height progress view guaranteed not to wrap past width."""
        max_w = max(1, width - 2) if width > 2 else max(1, width)
        now = self._clock()

        with self._lock:
            total_elapsed = (
                self._finished_elapsed_s
                if self._finished_elapsed_s is not None
                else max(0.0, now - self._started_at)
            )
            stages = [
                _StageEntry(
                    key=st.key,
                    label=st.label,
                    status=st.status,
                    detail=st.detail,
                    started_at=st.started_at,
                    elapsed_s=st.elapsed_s,
                )
                for st in self._stages
            ]
            cancelling = self.cancelling
            latest_activity = self.latest_activity
            activity_count = self.activity_count
            question = self.question
            exec_short = _short_model_name(self.executor_label)
            rev_short = _short_model_name(self.reviewer_label)
            is_zh = self.lang == "zh"

        lines: list[Text] = []

        # 1. Header line
        esc_hint = "Esc 中断" if is_zh else "Esc to cancel"
        meta_parts = [p for p in (exec_short, rev_short, f"{total_elapsed:.1f}s", esc_hint) if p]
        meta_str = f"  ({' · '.join(meta_parts)})"
        header_line = Text(no_wrap=True, overflow="ignore")
        prefix_w = 2  # "▶ "
        meta_w = _display_width(meta_str)
        if prefix_w + _display_width(question) + meta_w <= max_w:
            header_line.append("▶ ", style="cyan")
            header_line.append(question, style="bold")
            header_line.append(meta_str, style="dim")
        elif prefix_w + meta_w + 4 <= max_w:
            q_fit = _trim_display_with_ellipsis(question, max_w - prefix_w - meta_w)
            header_line.append("▶ ", style="cyan")
            header_line.append(q_fit, style="bold")
            header_line.append(meta_str, style="dim")
        else:
            compact_parts = [p for p in (exec_short, rev_short, f"{total_elapsed:.1f}s") if p]
            compact_meta = f"  ({' · '.join(compact_parts)})" if compact_parts else ""
            compact_meta_w = _display_width(compact_meta)
            if prefix_w + compact_meta_w + 4 <= max_w:
                q_fit = _trim_display_with_ellipsis(question, max_w - prefix_w - compact_meta_w)
                header_line.append("▶ ", style="cyan")
                header_line.append(q_fit, style="bold")
                header_line.append(compact_meta, style="dim")
            else:
                full_fit = _trim_display_with_ellipsis(f"▶ {question}{compact_meta}", max_w)
                if full_fit.startswith("▶ "):
                    header_line.append("▶ ", style="cyan")
                    header_line.append(full_fit[2:], style="bold")
                else:
                    header_line.append(full_fit, style="bold")
        lines.append(header_line)

        # 2. Stage rows
        label_col_w = max((_display_width(st.label) for st in stages), default=16)
        for st in stages:
            row = Text(no_wrap=True, overflow="ignore")
            if st.status == "pending":
                icon, icon_style, label_style = "○", "dim", "dim"
                time_str = ""
            elif st.status == "running":
                icon, icon_style, label_style = "◉", "bold cyan", "bold"
                el = max(0.0, now - st.started_at) if st.started_at is not None else 0.0
                time_str = f"{el:.1f}s"
            elif st.status == "done":
                icon, icon_style, label_style = "✔", "green", "green"
                el = st.elapsed_s if st.elapsed_s is not None else 0.0
                time_str = f"{el:.1f}s"
            elif st.status == "cancelled":
                icon, icon_style, label_style = "⚠", "yellow", "yellow"
                time_str = f"{st.elapsed_s:.1f}s" if st.elapsed_s is not None else ""
            else:
                icon, icon_style, label_style = "✖", "red", "red"
                time_str = f"{st.elapsed_s:.1f}s" if st.elapsed_s is not None else ""

            row.append("  ")
            row.append(f"{icon} ", style=icon_style)
            row_prefix_w = 4
            time_w = _display_width(time_str)
            time_gap = 2 if time_str else 0

            if st.status == "pending":
                lbl_fit = _trim_display_with_ellipsis(st.label, max(1, max_w - row_prefix_w))
                row.append(lbl_fit, style=label_style)
                lines.append(row)
                continue

            if row_prefix_w + label_col_w + time_gap + time_w <= max_w:
                padded_lbl = _pad_or_trim_display(st.label, label_col_w)
                row.append(padded_lbl, style=label_style)
                used_w = row_prefix_w + label_col_w
                if time_str:
                    row.append(f"  {time_str}", style="dim")
                    used_w += 2 + time_w
                if st.status in ("running", "cancelled", "failed") and st.detail:
                    rem = max_w - used_w - 2
                    if rem >= 4:
                        row.append("  ")
                        row.append(_trim_display_with_ellipsis(st.detail, rem), style="dim")
            elif row_prefix_w + _display_width(st.label) + time_gap + time_w <= max_w:
                row.append(st.label, style=label_style)
                if time_str:
                    row.append(f"  {time_str}", style="dim")
            else:
                plain = f"{st.label} {time_str}" if time_str else st.label
                row.append(
                    _trim_display_with_ellipsis(plain, max(1, max_w - row_prefix_w)),
                    style=label_style,
                )
            lines.append(row)

        # 3. Bottom single-line activity or cancelling banner
        if cancelling:
            cancel_msg = (
                "  ⚡ 正在中断当前步骤，等待子进程退出…"
                if is_zh
                else "  ⚡ Cancelling current step..."
            )
            cancel_line = Text(no_wrap=True, overflow="ignore")
            cancel_line.append(_trim_display_with_ellipsis(cancel_msg, max_w), style="bold yellow")
            lines.append(cancel_line)
        elif latest_activity:
            act_line = Text(no_wrap=True, overflow="ignore")
            act_prefix = "  ↳ "
            suffix = f" ({activity_count} 条日志)" if is_zh else f" ({activity_count} lines)"
            avail = max_w - _display_width(act_prefix) - _display_width(suffix)
            if avail >= 6:
                act_line.append(act_prefix, style="dim")
                act_line.append(_trim_display_with_ellipsis(latest_activity, avail), style="dim")
                act_line.append(suffix, style="dim")
            else:
                act_line.append(
                    _trim_display_with_ellipsis(f"{act_prefix}{latest_activity}", max_w),
                    style="dim",
                )
            lines.append(act_line)

        return Group(*lines)


class AskProgressView:
    """Rich renderable adapter dynamically sizing AskProgressState to console width."""

    def __init__(self, state: AskProgressState) -> None:
        self._state = state

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        yield self._state.render(options.max_width)


def _prompt_commit_confirmation(prompt_msg: str) -> bool:
    """Prompt for StateDiff commit confirmation without terminal race conditions."""
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        try:
            ans = input(prompt_msg).strip().lower()
        except (EOFError, KeyboardInterrupt):
            return False
        return ans in ("", "y", "yes", "ok", "1", "确认")

    buf = Buffer(multiline=False)
    kb = KeyBindings()

    @kb.add("enter")
    def _accept(event: KeyPressEvent) -> None:
        event.app.exit(result=buf.text)

    @kb.add("escape")
    @kb.add("c-c")
    @kb.add("<sigint>")
    @kb.add("c-d")
    def _reject(event: KeyPressEvent) -> None:
        event.app.exit(result=None)

    control = BufferControl(
        buffer=buf,
        input_processors=[BeforeInput(prompt_msg)],
        include_default_input_processors=False,
    )
    app: Application[str | None] = Application(
        layout=Layout(Window(content=control, height=1, dont_extend_height=True)),
        key_bindings=kb,
        full_screen=False,
        erase_when_done=False,
        mouse_support=False,
    )
    app.ttimeoutlen = 0.05
    try:
        raw = app.run()
    except (EOFError, KeyboardInterrupt):
        return False
    if raw is None:
        return False
    ans = raw.strip().lower()
    return ans in ("", "y", "yes", "ok", "1", "确认")


class AskRunController:
    """Context manager coordinating Live UI, Esc monitor, tool progress, and file logging."""

    def __init__(
        self,
        *,
        console: Console,
        workspace_path: Path,
        question: str,
        executor_label: str,
        reviewer_label: str,
        lang: str = "zh",
        cancel_event: threading.Event | None = None,
        cancel_callbacks: list[Callable[[], Any]] | None = None,
        input_byte_buffer: bytearray | None = None,
    ) -> None:
        self.console = console
        self.workspace_path = workspace_path
        self.lang = "en" if str(lang).lower().startswith("en") else "zh"
        self.cancel_event = cancel_event or threading.Event()
        self.cancel_callbacks: list[Callable[[], Any]] = (
            cancel_callbacks if cancel_callbacks is not None else []
        )
        self._input_byte_buffer = input_byte_buffer

        self.log_path: Path | None = None
        log_fh: TextIO | None = None
        try:
            logs_dir = workspace_path / "logs"
            logs_dir.mkdir(parents=True, exist_ok=True)
            utc_ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
            short_hex = secrets.token_hex(3)
            candidate = logs_dir / f"ask_{utc_ts}_{short_hex}.log"
            log_fh = candidate.open("w", encoding="utf-8", buffering=1)
            log_fh.write(
                f"[{_utc_iso_now()}] [START] executor={executor_label} "
                f"reviewer={reviewer_label} question={' '.join(question.split())}\n"
            )
            log_fh.flush()
            self.log_path = candidate
        except OSError:
            if log_fh is not None:
                try:
                    log_fh.close()
                except Exception:
                    pass
            log_fh = None
            self.log_path = None

        self.state = AskProgressState(
            question=question,
            executor_label=executor_label,
            reviewer_label=reviewer_label,
            lang=self.lang,
            log_file=log_fh,
        )
        self._view = AskProgressView(self.state)
        self._live_lock = threading.Lock()
        self._live: Live | None = None
        self._stop_esc_monitor: threading.Event | None = None
        self._esc_thread: threading.Thread | None = None
        self._entered = False

    def __enter__(self) -> AskRunController:
        from irh.infrastructure.executors.subscribed import set_live_progress_callback

        self._entered = True
        set_live_progress_callback(self.on_progress)
        self._start_live()
        self._start_esc_monitor()
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        from irh.infrastructure.executors.subscribed import set_live_progress_callback

        set_live_progress_callback(None)
        self._stop_esc_monitor_thread()
        self._stop_live()
        ok = exc_type is None and not self.cancel_event.is_set()
        summary = f"exc={exc_type.__name__}" if exc_type is not None else ""
        self.state.finish(ok=ok, summary=summary)

    def _start_live(self) -> None:
        if not self.console.is_terminal:
            return
        with self._live_lock:
            if self._live is not None:
                return
            live = Live(
                self._view,
                console=self.console,
                refresh_per_second=8,
                transient=True,
            )
            live.start()
            self._live = live

    def _stop_live(self) -> None:
        with self._live_lock:
            live = self._live
            self._live = None
        if live is not None:
            try:
                live.stop()
            except Exception:
                pass

    def _refresh_live(self) -> None:
        with self._live_lock:
            live = self._live
        if live is not None:
            try:
                live.refresh()
            except Exception:
                pass

    def _start_esc_monitor(self) -> None:
        if not sys.stdin.isatty() or self.cancel_event.is_set():
            return
        if self._esc_thread is not None and self._esc_thread.is_alive():
            return
        stop_ev = threading.Event()
        self._stop_esc_monitor = stop_ev
        thread = threading.Thread(
            target=_esc_interrupt_monitor_loop,
            args=(
                self.cancel_event,
                stop_ev,
                self.cancel_callbacks,
                self._input_byte_buffer,
            ),
            kwargs={"on_cancel": self.on_cancel},
            daemon=True,
        )
        self._esc_thread = thread
        thread.start()

    def _stop_esc_monitor_thread(self) -> None:
        stop_ev = self._stop_esc_monitor
        thread = self._esc_thread
        if stop_ev is not None:
            stop_ev.set()
        if thread is not None:
            thread.join(timeout=1.0)
        self._stop_esc_monitor = None
        self._esc_thread = None

    def on_stage(self, stage_key: str, detail: str) -> None:
        """Handle workflow stage transitions."""
        self.state.enter_stage(stage_key, detail)
        self._refresh_live()

    def on_progress(self, line: str) -> None:
        """Handle real-time subprocess tool activity lines."""
        self.state.record_activity(line)
        self._refresh_live()

    def on_cancel(self) -> None:
        """Handle Esc monitor cancellation notification without touching stdout directly."""
        self.state.mark_cancelling()
        self._refresh_live()

    def trigger_cancel(self) -> None:
        """Set cancel_event, update progress state, and invoke all cancel callbacks."""
        self.cancel_event.set()
        self.state.mark_cancelling()
        for cb in list(self.cancel_callbacks):
            try:
                cb()
            except Exception:
                pass
        self._refresh_live()

    def pause_for_confirm(self) -> None:
        """Release cbreak mode and clear Live before rendering interactive commit confirm."""
        self._stop_esc_monitor_thread()
        self._stop_live()
        if self._input_byte_buffer is not None:
            self._input_byte_buffer.clear()

    def resume_after_confirm(self) -> None:
        """Re-engage Live progress view and Esc listener after commit confirmation."""
        if not self.cancel_event.is_set():
            self._start_live()
            self._start_esc_monitor()

    def finish(self, *, ok: bool, summary: str = "") -> None:
        """Finalize state and close the log file explicitly."""
        self.state.finish(ok=ok, summary=summary)
