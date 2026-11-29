"""Unit tests for Step 4 '/ask' Rich Live progress UI, logging, confirmation, and Esc/Ctrl+C."""

from __future__ import annotations

import os
import pty
import re
import threading
import time
from io import StringIO
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console

import irh.application.shell.slash_commands as slash_mod
from irh.application.ask_workflow import AskWorkflowResult
from irh.application.shell.ask_progress import (
    AskProgressState,
    AskProgressView,
    AskRunController,
    _prompt_commit_confirmation,
)
from irh.application.shell.session import InteractiveShellSession
from irh.application.shell.terminal_io import _display_width, _esc_interrupt_monitor_loop
from irh.application.workspace import init_workspace
from irh.contracts.canonical import ConfidenceLevel
from irh.contracts.result import (
    Completeness,
    ExecutionUsage,
    ProposedClaim,
    ProposedThesis,
    ResultPackage,
)
from irh.domain.common import WorkspaceMode
from irh.infrastructure.executors.subscribed import get_live_progress_callback

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _render_to_lines(renderable: Any, width: int) -> list[str]:
    buf = StringIO()
    console = Console(file=buf, width=width, force_terminal=False)
    console.print(renderable)
    return buf.getvalue().splitlines()


def _fake_result(**overrides: Any) -> AskWorkflowResult:
    base: dict[str, Any] = {
        "run_id": "run-step4-1",
        "contract_id": "con-step4-1",
        "question": "Test CoWoS outlook",
        "question_type": "factual",
        "depth": "standard",
        "base_state_version": 0,
        "permitted_snapshots_count": 2,
        "executor_mode": "fixture",
        "executor_identity": "fixture:pkg.json",
        "reviewer_identity": "fixture-reviewer",
        "proposed_claims_count": 1,
        "proposed_theses_count": 0,
        "proposed_claims": [],
        "proposed_theses": [],
        "review_verdict": "APPROVE",
        "lifecycle": "COMPLETED",
        "stage": "DONE",
        "resolution": "COMMITTED",
        "commit_disposition": "COMMITTED",
        "resulting_state_version": 1,
        "steps_completed": [
            "1_CONTRACT_PLANNED",
            "2_EXECUTOR_COMPLETED",
            "3_INDEPENDENT_REVIEW_COMPLETED",
            "4_QA_GATE_EVALUATED",
            "5_STATE_COMMITTED",
        ],
    }
    base.update(overrides)
    return AskWorkflowResult(**base)


def test_ask_progress_state_stage_transitions_and_substage_merging() -> None:
    now = [100.0]
    state = AskProgressState(
        "What is CoWoS capacity?",
        "opencode:opencode/claude-sonnet-4",
        "codex:gpt-5",
        lang="zh",
        clock=lambda: now[0],
    )

    # Default 5 stages only (no 0_AGENT_SEARCH until triggered)
    assert [k for k, *_ in state.stage_snapshot()] == [
        "1_CONTRACT",
        "2_EXECUTOR",
        "3_REVIEWER",
        "4_QA_GATE",
        "5_COMMIT",
    ]

    # Trigger 0_AGENT_SEARCH -> inserted at front
    state.enter_stage("0_AGENT_SEARCH", "Searching web...")
    assert state.stage_snapshot()[0][0] == "0_AGENT_SEARCH"
    assert state.stage_snapshot()[0][2] == "running"

    now[0] = 102.5
    state.enter_stage("1_CONTRACT", "Locking contract")
    snap = {k: (status, el) for k, _, status, _, el in state.stage_snapshot()}
    assert snap["0_AGENT_SEARCH"] == ("done", 2.5)
    assert snap["1_CONTRACT"][0] == "running"

    # Sub-stage merging for 3_REVIEWER_BLIND -> 3_REVIEWER_COMPARE
    now[0] = 105.0
    state.enter_stage("3_REVIEWER_BLIND", "Blind phase")
    now[0] = 108.5
    state.enter_stage("3_REVIEWER_COMPARE", "Compare phase")

    snap_after_cmp = {
        k: (status, detail, el) for k, _, status, detail, el in state.stage_snapshot()
    }
    assert "3_REVIEWER_BLIND" not in snap_after_cmp
    assert "3_REVIEWER_COMPARE" not in snap_after_cmp
    assert snap_after_cmp["3_REVIEWER"] == ("running", "Compare phase", None)

    now[0] = 110.0
    state.enter_stage("4_QA_GATE", "Running QA")
    snap_after_qa = {k: (status, el) for k, _, status, _, el in state.stage_snapshot()}
    assert snap_after_qa["3_REVIEWER"] == ("done", 5.0)  # 110.0 - 105.0 continuous!

    now[0] = 111.0
    state.enter_stage("5_COMMIT", "Committing")
    now[0] = 112.0
    state.enter_stage("6_SECOND_HOP_SEARCH", "Querying ABF")
    now[0] = 113.0
    state.enter_stage("7_SECOND_HOP_SYNTHESIS", "Synthesizing hop2")
    # Nested hop-2 sub-stages keep 7_SECOND_HOP_SYNTHESIS running
    now[0] = 114.0
    state.enter_stage("2_EXECUTOR", "Hop2 exec")
    snap_hop2 = {k: (status, detail) for k, _, status, detail, _ in state.stage_snapshot()}
    assert snap_hop2["5_COMMIT"][0] == "done"
    assert snap_hop2["7_SECOND_HOP_SYNTHESIS"][0] == "running"
    assert "Hop2 exec" in snap_hop2["7_SECOND_HOP_SYNTHESIS"][1]

    # Unknown stage fallback does not crash
    state.enter_stage("8_CUSTOM_EXTRA", "Custom detail")
    assert state.stage_snapshot()[-1][0] == "8_CUSTOM_EXTRA"

    # mark_cancelling + finish
    now[0] = 115.0
    state.mark_cancelling()
    assert state.cancelling is True
    assert state.stage_snapshot()[-1][2] == "cancelled"
    state.finish(ok=False, summary="cancelled")
    assert state.stage_snapshot()[-1][2] == "cancelled"


def test_ask_progress_render_narrow_width_brackets_and_single_line_activity() -> None:
    now = [10.0]
    state = AskProgressState(
        "分析 [Table 1] 里的 CoWoS 产能与 [BULL] 预期变化趋势及供应链瓶颈",
        "opencode:opencode/claude-sonnet-4-5",
        "codex:openai/gpt-5.4",
        lang="zh",
        clock=lambda: now[0],
    )
    state.enter_stage("2_EXECUTOR", "Running [bold red]Executor[/bold red] on [Table 1]")
    state.record_activity(
        "[tool] webfetch\n  https://example.com/[Table%201]/report?a=1&b=2\t[bold]ok[/bold]"
    )

    assert state.activity_count == 1
    assert "\n" not in state.latest_activity
    assert "[tool]" in state.latest_activity
    assert "[bold]ok[/bold]" in state.latest_activity

    lines_50 = _render_to_lines(AskProgressView(state), width=50)
    assert len(lines_50) == 7  # 1 header + 5 core stages + 1 activity line
    for ln in lines_50:
        assert _display_width(ln) <= 50, f"Wrapped/exceeded width 50: {ln!r}"

    joined_50 = "\n".join(lines_50)
    assert "[tool]" in joined_50
    assert "claude-sonnet-4-5" in joined_50
    assert "1 条日志" in joined_50

    # Full width preserves bracketed text verbatim without Rich markup stripping
    lines_wide = _render_to_lines(AskProgressView(state), width=120)
    joined_wide = "\n".join(lines_wide)
    assert "[Table 1]" in joined_wide
    assert "[BULL]" in joined_wide
    assert "[bold red]Executor[/bold red]" in joined_wide
    assert "[bold]ok[/bold]" in joined_wide

    # Also test cancelling banner in narrow width and English
    state_en = AskProgressState(
        "Check [Table 1] supply",
        "exec:mod",
        "rev:mod",
        lang="en",
        clock=lambda: now[0],
    )
    state_en.enter_stage("1_CONTRACT", "Locking [C1]")
    state_en.mark_cancelling()
    lines_en = _render_to_lines(state_en.render(50), width=50)
    for ln in lines_en:
        assert _display_width(ln) <= 50
    assert "Cancelling current step" in "\n".join(lines_en)


def test_cmd_ask_writes_full_log_without_screen_spam_and_shows_log_hint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws_path = tmp_path / "ws_log_test"
    init_workspace(ws_path, mode=WorkspaceMode.FIXTURE)
    buf = StringIO()
    console = Console(file=buf, force_terminal=False, width=100)
    session = InteractiveShellSession(
        workspace_path=ws_path, console=console, lang="en", confirm_commit=False
    )

    def _fake_ask(**kwargs: Any) -> AskWorkflowResult:
        on_stage = kwargs["on_stage"]
        cb = get_live_progress_callback()
        assert cb is not None
        on_stage("1_CONTRACT", "Locking [C1]")
        cb("[tool] read\n  /tmp/source.txt")
        on_stage("2_EXECUTOR", "Running exec")
        cb("[tool] grep\n  CoWoS [75k]")
        on_stage("3_REVIEWER_BLIND", "Blind phase")
        on_stage("3_REVIEWER_COMPARE", "Compare phase")
        on_stage("4_QA_GATE", "Running QA")
        on_stage("5_COMMIT", "Committing")
        return _fake_result()

    monkeypatch.setattr(slash_mod, "run_ask_workflow", _fake_ask)
    session._cmd_ask(["What is CoWoS outlook?"])

    assert get_live_progress_callback() is None
    screen_out = buf.getvalue()
    assert "⏳" not in screen_out
    assert "↳" not in screen_out
    assert "\x1b[" not in screen_out  # non-TTY never starts animated Live
    assert "Log: logs/ask_" in screen_out
    assert "(2 progress line(s))" in screen_out
    assert "[5/5 Commit]" in screen_out

    log_files = list((ws_path / "logs").glob("ask_*.log"))
    assert len(log_files) == 1
    log_text = log_files[0].read_text(encoding="utf-8")
    assert "[START]" in log_text
    assert "[STAGE] 1_CONTRACT: Locking [C1]" in log_text
    assert "[TOOL] [tool] read /tmp/source.txt" in log_text
    assert "[STAGE] 3_REVIEWER (3_REVIEWER_BLIND): Blind phase" in log_text
    assert "[STAGE] 3_REVIEWER (3_REVIEWER_COMPARE): Compare phase" in log_text
    assert "[TOOL] [tool] grep CoWoS [75k]" in log_text
    assert "[END] status=ok" in log_text


def test_confirm_commit_pauses_esc_and_live_clears_buffer_and_resumes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws_path = tmp_path / "ws_confirm_test"
    init_workspace(ws_path, mode=WorkspaceMode.FIXTURE)
    buf = StringIO()
    # force_terminal=True exercises actual rich.Live start/pause/resume lifecycle!
    console = Console(file=buf, force_terminal=True, width=100)
    session = InteractiveShellSession(
        workspace_path=ws_path, console=console, lang="en", confirm_commit=True
    )
    session._input_byte_buffer.extend(b"stray-keys")

    events: list[str] = []

    orig_pause = AskRunController.pause_for_confirm
    orig_resume = AskRunController.resume_after_confirm

    def _spy_pause(self: AskRunController) -> None:
        assert self._live is not None
        orig_pause(self)
        assert self._live is None
        assert len(session._input_byte_buffer) == 0
        events.append("paused")

    def _spy_resume(self: AskRunController) -> None:
        orig_resume(self)
        assert self._live is not None
        events.append("resumed")

    monkeypatch.setattr(AskRunController, "pause_for_confirm", _spy_pause)
    monkeypatch.setattr(AskRunController, "resume_after_confirm", _spy_resume)
    monkeypatch.setattr(
        slash_mod, "_prompt_commit_confirmation", lambda msg: events.append("prompted") or True
    )

    contract = type("C", (), {"base_state_version": 0})()
    pkg = ResultPackage(
        contract_id="c1",
        contract_hash="h1",
        run_id="r1",
        executor_id="exec",
        completeness=Completeness.COMPLETE,
        requirement_manifest={},
        proposed_claims=[
            ProposedClaim(
                claim_id="clm-1",
                title="T1",
                statement="Claim [Table 1] statement",
                confidence=ConfidenceLevel.MEDIUM,
                citations=[],
            )
        ],
        proposed_theses=[
            ProposedThesis(
                thesis_id="ths-1",
                title="Thesis [1]",
                statement="Summary",
                confidence=ConfidenceLevel.MEDIUM,
                falsifiers=["F1"],
            )
        ],
        usage=ExecutionUsage(),
        simulated=True,
    )

    def _fake_ask(**kwargs: Any) -> AskWorkflowResult:
        on_stage = kwargs["on_stage"]
        confirm_cb = kwargs["confirm_commit"]
        on_stage("4_QA_GATE", "Checking")
        assert confirm_cb(contract, pkg, None) is True
        on_stage("5_COMMIT", "Committing")
        return _fake_result()

    monkeypatch.setattr(slash_mod, "run_ask_workflow", _fake_ask)
    session._cmd_ask(["Test confirm lifecycle"])

    assert events == ["paused", "prompted", "resumed"]
    plain = _ANSI_RE.sub("", buf.getvalue())
    assert "StateDiff Commit Preview" in plain
    assert "[5/5 Commit]" in plain


def test_keyboard_interrupt_cancels_cleanly_and_cleans_resources(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws_path = tmp_path / "ws_ctrl_c"
    init_workspace(ws_path, mode=WorkspaceMode.FIXTURE)
    buf = StringIO()
    console = Console(file=buf, force_terminal=False, width=100)
    session = InteractiveShellSession(
        workspace_path=ws_path, console=console, lang="en", confirm_commit=False
    )

    called: list[str] = []

    def _fake_ask(**kwargs: Any) -> AskWorkflowResult:
        kwargs["register_cancel"](lambda: called.append("cancelled_cb"))
        kwargs["on_stage"]("2_EXECUTOR", "Running")
        raise KeyboardInterrupt()

    monkeypatch.setattr(slash_mod, "run_ask_workflow", _fake_ask)
    session._cmd_ask(["Interrupt me"])

    assert called == ["cancelled_cb"]
    assert get_live_progress_callback() is None
    out = buf.getvalue()
    assert "interrupted by Ctrl+C" in out
    assert "Log: logs/ask_" in out

    log_files = list((ws_path / "logs").glob("ask_*.log"))
    assert len(log_files) == 1
    log_text = log_files[0].read_text(encoding="utf-8")
    assert "[CANCEL]" in log_text
    assert "[END] status=cancelled" in log_text


def test_esc_monitor_distinguishes_split_arrow_sequence_from_bare_esc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    master_fd, slave_fd = pty.openpty()
    try:

        class _PtyStdin:
            def isatty(self) -> bool:
                return True

            def fileno(self) -> int:
                return slave_fd

        class _CaptureStdout:
            def __init__(self) -> None:
                self.chunks: list[str] = []

            def write(self, s: str) -> int:
                self.chunks.append(s)
                return len(s)

            def flush(self) -> None:
                pass

        fake_stdout = _CaptureStdout()
        monkeypatch.setattr("sys.stdin", _PtyStdin())
        monkeypatch.setattr("sys.stdout", fake_stdout)

        cancel_event = threading.Event()
        stop_monitor = threading.Event()
        cancel_cbs_called: list[str] = []
        on_cancel_called = threading.Event()
        byte_buf = bytearray()

        t = threading.Thread(
            target=_esc_interrupt_monitor_loop,
            args=(
                cancel_event,
                stop_monitor,
                [lambda: cancel_cbs_called.append("cb")],
                byte_buf,
            ),
            kwargs={"on_cancel": on_cancel_called.set},
            daemon=True,
        )
        t.start()
        time.sleep(0.08)
        try:
            # 1. Split Up-Arrow escape sequence: b"\x1b" then ~10ms later b"[A"
            os.write(master_fd, b"\x1b")
            time.sleep(0.01)
            os.write(master_fd, b"[A")
            time.sleep(0.06)
            assert not cancel_event.is_set()
            assert not on_cancel_called.is_set()
            assert b"\x1b" not in byte_buf
            assert b"[A" not in byte_buf

            # 2. Printable typeahead goes to input_byte_buffer without cancelling
            os.write(master_fd, b"hi")
            time.sleep(0.06)
            assert not cancel_event.is_set()
            assert bytes(byte_buf) == b"hi"

            # 3. Bare Esc triggers cancel + on_cancel without writing ANSI directly to stdout
            os.write(master_fd, b"\x1b")
            assert on_cancel_called.wait(timeout=1.0)
            assert cancel_event.is_set()
            time.sleep(0.05)
            assert cancel_cbs_called
            assert fake_stdout.chunks == []
        finally:
            stop_monitor.set()
            t.join(timeout=1.0)
    finally:
        os.close(master_fd)
        os.close(slave_fd)


def test_prompt_commit_confirmation_non_tty_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    monkeypatch.setattr("builtins.input", lambda _prompt: "y")
    assert _prompt_commit_confirmation("Confirm? ") is True

    monkeypatch.setattr("builtins.input", lambda _prompt: "n")
    assert _prompt_commit_confirmation("Confirm? ") is False

    def _raise_eof(_prompt: str) -> str:
        raise EOFError()

    monkeypatch.setattr("builtins.input", _raise_eof)
    assert _prompt_commit_confirmation("Confirm? ") is False


@pytest.mark.enable_socket
def test_prompt_commit_confirmation_tty_prompt_toolkit_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)

    with create_pipe_input() as pipe:
        with create_app_session(input=pipe, output=DummyOutput()):
            pipe.send_text("\r")
            assert _prompt_commit_confirmation("Commit? ") is True

            pipe.send_text("n\r")
            assert _prompt_commit_confirmation("Commit? ") is False

            pipe.send_text("\x1b")
            assert _prompt_commit_confirmation("Commit? ") is False

            pipe.send_text("\x03")
            assert _prompt_commit_confirmation("Commit? ") is False


def test_esc_monitor_backward_compat_without_on_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    master_fd, slave_fd = pty.openpty()
    try:

        class _PtyStdin:
            def isatty(self) -> bool:
                return True

            def fileno(self) -> int:
                return slave_fd

        class _CaptureStdout:
            def __init__(self) -> None:
                self.chunks: list[str] = []

            def write(self, s: str) -> int:
                self.chunks.append(s)
                return len(s)

            def flush(self) -> None:
                pass

        fake_stdout = _CaptureStdout()
        monkeypatch.setattr("sys.stdin", _PtyStdin())
        monkeypatch.setattr("sys.stdout", fake_stdout)

        cancel_event = threading.Event()
        stop_monitor = threading.Event()

        t = threading.Thread(
            target=_esc_interrupt_monitor_loop,
            args=(cancel_event, stop_monitor, []),
            daemon=True,
        )
        t.start()
        time.sleep(0.08)
        try:
            os.write(master_fd, b"\x1b")
            deadline = time.monotonic() + 1.0
            while not cancel_event.is_set() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert cancel_event.is_set()
            assert any("Esc received" in c for c in fake_stdout.chunks)
        finally:
            stop_monitor.set()
            t.join(timeout=1.0)
    finally:
        os.close(master_fd)
        os.close(slave_fd)


def test_cmd_ask_degrades_gracefully_when_logs_path_unwritable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws_path = tmp_path / "ws_unwritable_logs"
    init_workspace(ws_path, mode=WorkspaceMode.FIXTURE)
    # Replace pre-created ws/logs dir with a regular file so mkdir/open fails with OSError
    (ws_path / "logs").rmdir()
    (ws_path / "logs").write_text("blocker", encoding="utf-8")

    buf = StringIO()
    console = Console(file=buf, force_terminal=False, width=100)
    session = InteractiveShellSession(
        workspace_path=ws_path, console=console, lang="en", confirm_commit=False
    )
    monkeypatch.setattr(slash_mod, "run_ask_workflow", lambda **kwargs: _fake_result())
    session._cmd_ask(["Test question"])
    out = buf.getvalue()
    assert "[5/5 Commit]" in out
    assert "Log: logs/" not in out
