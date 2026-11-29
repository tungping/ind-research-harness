"""Unit tests for full-screen alternate-screen TUI transcript, scrolling, and output ownership."""

from __future__ import annotations

import io
import sys
from pathlib import Path

import pytest
from prompt_toolkit.data_structures import Point
from prompt_toolkit.mouse_events import MouseButton, MouseEvent, MouseEventType
from rich.console import Console

import irh.infrastructure.executors.capabilities as capabilities_mod
from irh.application.shell.session import InteractiveShellSession
from irh.application.shell.terminal_io import (
    _SharedAltScreenOutput,
    _TranscriptControl,
    _TranscriptWriter,
)


def test_transcript_writer_ring_buffer_crlf_and_scroll_reset() -> None:
    lines: list[str] = []
    resets = 0

    def _on_append() -> None:
        nonlocal resets
        resets += 1

    writer = _TranscriptWriter(lines, on_append=_on_append, max_lines=5)
    writer.write("first\r\nsecond\rthird")
    assert lines == ["first", "second"]
    assert resets == 1

    writer.write("-tail\nfourth\nfifth\nsixth\n")
    assert lines == ["second", "third-tail", "fourth", "fifth", "sixth"]
    assert resets == 2
    assert writer.isatty() is False


def test_transcript_control_slicing_clamping_and_mouse_scroll(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("IRH_CLI_CONFIG_PATH", str(tmp_path / "cfg.json"))
    sess = InteractiveShellSession(console=Console(file=io.StringIO(), force_terminal=False))
    sess._transcript_lines = [f"\x1b[36mline-{i}\x1b[0m" for i in range(1, 21)]
    ctrl = _TranscriptControl(sess)

    # Bottom viewport (scroll=0) shows the latest 5 lines
    content_bottom = ctrl.create_content(80, 5)
    assert content_bottom.line_count == 5
    assert "".join(ch for _, ch in content_bottom.get_line(0)) == "line-16"
    assert "".join(ch for _, ch in content_bottom.get_line(4)) == "line-20"

    # Mouse wheel up scrolls back 3 lines; mouse wheel down moves back toward bottom
    assert (
        ctrl.mouse_handler(
            MouseEvent(Point(5, 2), MouseEventType.SCROLL_UP, MouseButton.NONE, frozenset())
        )
        is None
    )
    assert sess._transcript_scroll == 3
    content_up = ctrl.create_content(80, 5)
    assert "".join(ch for _, ch in content_up.get_line(0)) == "line-13"
    assert "".join(ch for _, ch in content_up.get_line(4)) == "line-17"

    # Excessive scroll clamps cleanly at max_scroll (20 - 5 = 15)
    sess._scroll_transcript(999)
    assert sess._transcript_scroll == 15
    content_top = ctrl.create_content(80, 5)
    assert "".join(ch for _, ch in content_top.get_line(0)) == "line-1"

    ctrl.mouse_handler(
        MouseEvent(Point(5, 2), MouseEventType.SCROLL_DOWN, MouseButton.NONE, frozenset())
    )
    assert sess._transcript_scroll == 12


def test_shared_alt_screen_output_never_emits_1049_sequences() -> None:
    from prompt_toolkit.data_structures import Size

    buf = io.StringIO()
    out = _SharedAltScreenOutput(buf, lambda: Size(rows=24, columns=80))
    out.enter_alternate_screen()
    out.flush()
    entered = buf.getvalue()
    assert "\x1b[?1049h" not in entered
    assert "\x1b[2J" in entered

    buf.truncate(0)
    buf.seek(0)
    out.quit_alternate_screen()
    out.flush()
    assert buf.getvalue() == ""


def test_run_outside_alt_screen_restores_on_exception_and_echo_redacts_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("IRH_CLI_CONFIG_PATH", str(tmp_path / "cfg.json"))
    fake_stdout = io.StringIO()
    monkeypatch.setattr(sys, "stdout", fake_stdout)

    sess = InteractiveShellSession(console=Console(file=io.StringIO(), force_terminal=False))
    sess._in_alt_screen = True
    sess._transcript_writer = _TranscriptWriter(
        sess._transcript_lines, on_append=sess._on_transcript_append
    )
    sess.console = Console(file=sess._transcript_writer, force_terminal=False, width=100)

    # echo_submitted_input must redact provider API keys before appending to transcript
    sess.echo_submitted_input("/auth key opencode oc_sk_secret1234567890")
    joined = "\n".join(sess._transcript_lines)
    assert "oc_sk_secret1234567890" not in joined
    assert "***REDACTED***" in joined
    assert "› /auth key opencode" in joined

    # run_outside_alt_screen must leave altscreen cleanly and re-enter even on exception
    with pytest.raises(RuntimeError, match="boom"):
        sess.run_outside_alt_screen(lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    raw = fake_stdout.getvalue()
    leave_idx = raw.find("\x1b[?1049l")
    reenter_idx = raw.find("\x1b[?1049h")
    assert leave_idx != -1 and reenter_idx != -1 and leave_idx < reenter_idx


@pytest.mark.enable_socket
def test_altscreen_done_state_preserves_transcript_and_shows_loading_and_en_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.data_structures import Size
    from prompt_toolkit.input import create_pipe_input

    capabilities_mod.reset_live_catalog_caches()
    monkeypatch.setattr(
        capabilities_mod,
        "_http_get_json",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("offline")),
    )
    monkeypatch.setenv("IRH_CLI_CONFIG_PATH", str(tmp_path / "cfg.json"))
    out_buf = io.StringIO()
    out = _SharedAltScreenOutput(out_buf, lambda: Size(rows=24, columns=92))
    con_buf = io.StringIO()
    sess = InteractiveShellSession(console=Console(file=con_buf, force_terminal=False), lang="en")

    # Verify _render_settings_table in English does not contain Chinese '(可选:'
    sess._render_settings_table()
    en_settings_table = con_buf.getvalue()
    assert "available:" in en_settings_table
    assert "可选:" not in en_settings_table

    # Verify altscreen is_done=True preserves transcript and prints immediate loading indicator
    sess._in_alt_screen = True
    sess._shared_alt_output = out
    sess._transcript_writer = _TranscriptWriter(
        sess._transcript_lines, on_append=sess._on_transcript_append
    )
    sess.console = Console(file=sess._transcript_writer, force_terminal=True, width=92)
    sess.render_welcome_banner()
    sess.console.print("previous output line")

    for cmd_input, expected_status in (
        ("/model\r", "Loading live model catalog..."),
        ("/effort\r", "Loading model reasoning efforts..."),
        ("/settings\r", "Opening Settings & syncing live models..."),
    ):
        with create_pipe_input() as pipe:
            with create_app_session(input=pipe, output=out):
                sess._pt_app = None
                app, _, _ = sess._get_prompt_app()
                orig_render = app.renderer.render
                done_frames: list[str] = []

                def _spy_render(
                    a: object,
                    layout: object,
                    is_done: bool = False,
                    _orig: object = orig_render,
                    _frames: list[str] = done_frames,
                ) -> None:
                    out_buf.truncate(0)
                    out_buf.seek(0)
                    _orig(a, layout, is_done=is_done)  # type: ignore[operator]
                    if is_done:
                        _frames.append(out_buf.getvalue())

                app.renderer.render = _spy_render  # type: ignore[method-assign]
                pipe.send_text(cmd_input)
                app.run()

        assert len(done_frames) == 1
        done_raw = done_frames[0]
        assert "previous output line" in done_raw
        assert "────" in done_raw
        assert expected_status in done_raw
