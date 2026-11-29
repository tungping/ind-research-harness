"""Regression tests for executor runtime hardening (M-2)."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import irh.infrastructure.executors.call_ledger as call_ledger
from irh.infrastructure.executors.call_ledger import RealCallLedger
from irh.infrastructure.executors.capabilities import (
    CLINE_TEXT_ONLY_TOOL_NAMES,
    create_cline_text_only_runtime,
)
from irh.infrastructure.executors.subscribed import (
    SubscribedAgentExecutor,
    SubscribedExecutorError,
    _communicate_with_live_progress,
    _safe_cli_prompt_arg,
    get_live_progress_callback,
    set_live_progress_callback,
)
from irh.infrastructure.executors.subscribed_reviewer import SubscribedReviewer


def test_cline_runtime_with_web_search_keeps_tool_auto_approve_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLINE_DIR", str(tmp_path / "cline-config"))
    monkeypatch.setenv("CLINE_DATA_DIR", str(tmp_path / "cline-data"))
    monkeypatch.setenv("CLINE_PROVIDER_SETTINGS_PATH", str(tmp_path / "providers.json"))

    runtime_dir, env = create_cline_text_only_runtime(allow_web_search=True)
    try:
        settings = json.loads(Path(env["CLINE_GLOBAL_SETTINGS_PATH"]).read_text(encoding="utf-8"))
        assert settings["toolAutoApprove"] is False
        assert settings["tools"] == {"web_search": {"enabled": True}}
        expected_disabled = [
            tool
            for tool in CLINE_TEXT_ONLY_TOOL_NAMES
            if tool not in ("fetch_web_content", "web_search")
        ]
        assert settings["disabledTools"] == expected_disabled
        assert "read_files" in settings["disabledTools"]
        assert "run_commands" in settings["disabledTools"]
        assert "use_mcp_server" in settings["disabledTools"]
        assert "access_mcp_resource" in settings["disabledTools"]
        assert "fetch_web_content" not in settings["disabledTools"]
    finally:
        shutil.rmtree(runtime_dir, ignore_errors=True)


def test_communicate_with_live_progress_drains_multibyte_utf8_without_trailing_newline() -> None:
    script = (
        "import sys, time\n"
        "payload = 'progress: 中文🚀'.encode('utf-8')\n"
        "sys.stdout.buffer.write(payload[:-2])\n"
        "sys.stdout.buffer.flush()\n"
        "time.sleep(0.05)\n"
        "sys.stdout.buffer.write(payload[-2:])\n"
        "sys.stdout.buffer.flush()\n"
        "sys.stderr.buffer.write('% WebFetch https://example.com'.encode('utf-8'))\n"
        "sys.stderr.buffer.flush()\n"
    )
    cmd = [sys.executable, "-c", script]
    lines: list[str] = []
    with open("/dev/null", "rb") as devnull:
        process = subprocess.Popen(
            cmd,
            stdin=devnull,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        stdout, stderr = _communicate_with_live_progress(
            process,
            cmd=cmd,
            timeout_seconds=10,
            on_line=lines.append,
        )

    assert process.returncode == 0
    assert stdout == "progress: 中文🚀"
    assert stderr == "% WebFetch https://example.com"
    assert "progress: 中文🚀" in lines
    assert "% WebFetch https://example.com" in lines


def test_live_progress_callback_isolated_across_concurrent_threads() -> None:
    assert get_live_progress_callback() is None
    barrier = threading.Barrier(2)
    observed: dict[int, tuple[object, object]] = {}

    def worker(worker_id: int) -> None:
        cb = lambda line, wid=worker_id: None  # noqa: E731
        set_live_progress_callback(cb)
        barrier.wait(timeout=5)
        active = get_live_progress_callback()
        barrier.wait(timeout=5)
        set_live_progress_callback(None)
        cleared = get_live_progress_callback()
        observed[worker_id] = (active is cb, cleared)

    threads = [threading.Thread(target=worker, args=(i,)) for i in (1, 2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)

    assert observed == {1: (True, None), 2: (True, None)}
    assert get_live_progress_callback() is None


@pytest.mark.parametrize(
    ("provider", "model"),
    [
        ("codex", "gpt-5.6-sol"),
        ("opencode", "opencode/deepseek-v4.1-flash-free"),
        ("cline", "z-ai/glm-5.3-flash"),
    ],
)
def test_leading_dash_prompts_are_prefixed_for_cli_providers(
    provider: str,
    model: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert _safe_cli_prompt_arg("--evil-flag") == "\n--evil-flag"
    assert _safe_cli_prompt_arg("-x") == "\n-x"
    assert _safe_cli_prompt_arg("normal prompt") == "normal prompt"

    monkeypatch.setenv("IRH_REAL_EXECUTION", "1")
    monkeypatch.setenv("CLINE_DIR", str(tmp_path / "cline-config"))
    monkeypatch.setenv("CLINE_DATA_DIR", str(tmp_path / "cline-data"))
    monkeypatch.setenv("CLINE_PROVIDER_SETTINGS_PATH", str(tmp_path / "providers.json"))

    ledger = RealCallLedger(max_calls=4, storage_path=tmp_path / "dash-ledger.json")
    monkeypatch.setattr(call_ledger, "_GLOBAL_CALL_LEDGER", ledger)

    executor = SubscribedAgentExecutor(
        provider=provider,
        model=model,
        isolated_dir=tmp_path / f"exec-{provider}",
    )
    exec_proc = MagicMock()
    exec_proc.returncode = 0
    exec_proc.communicate.return_value = ('{"ok":true}', "")
    with patch("subprocess.Popen", return_value=exec_proc) as popen:
        executor._invoke_cli("--help", max_attempts=1)

    exec_cmd = popen.call_args.args[0]
    assert exec_cmd[-1] == "\n--help"
    assert executor.last_invocation is not None
    sanitized_argv = executor.last_invocation["execution_trace"]["sanitized_argv"]
    assert sanitized_argv[-1].startswith("<prompt sha256=")
    assert "--help" not in sanitized_argv

    reviewer = SubscribedReviewer(
        provider=provider,
        model=model,
        isolated_dir=tmp_path / f"rev-{provider}",
    )
    rev_proc = MagicMock()
    rev_proc.returncode = 0
    rev_proc.communicate.return_value = ('{"verdict":"APPROVE"}', "")
    with patch("subprocess.Popen", return_value=rev_proc) as rev_popen:
        reviewer._invoke_cli("--dangerous-flag")

    rev_cmd = rev_popen.call_args.args[0]
    if provider == "opencode":
        assert not rev_cmd[-1].startswith("-")
        assert "--dangerous-flag" in rev_cmd[-1]
    else:
        assert rev_cmd[-1] == "\n--dangerous-flag"


def test_opencode_nonzero_exit_non_json_fails_closed_even_with_allow_web_search(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("IRH_REAL_EXECUTION", "1")
    ledger = RealCallLedger(max_calls=3, storage_path=tmp_path / "opencode-nonzero-ledger.json")
    monkeypatch.setattr(call_ledger, "_GLOBAL_CALL_LEDGER", ledger)

    executor = SubscribedAgentExecutor(
        provider="opencode",
        model="opencode/deepseek-v4.1-flash-free",
        isolated_dir=tmp_path / "scratch",
    )

    non_json_proc = MagicMock()
    non_json_proc.returncode = 1
    non_json_proc.communicate.return_value = ("E" * 100, "provider failed")

    with patch("subprocess.Popen", return_value=non_json_proc):
        with pytest.raises(SubscribedExecutorError, match="exited with code 1"):
            executor._invoke_cli("search prompt", max_attempts=1, allow_web_search=True)

    assert len(ledger.entries) == 1
    assert ledger.entries[0].status == "FAILED"
    assert ledger.entries[0].parse_status == "NONZERO_EXIT"

    json_proc = MagicMock()
    json_proc.returncode = 1
    json_proc.communicate.return_value = ('{"ok":true}', "trailing diagnostic")

    with patch("subprocess.Popen", return_value=json_proc):
        output, _ = executor._invoke_cli("search prompt", max_attempts=1, allow_web_search=True)

    assert output == '{"ok":true}'
    assert len(ledger.entries) == 2
    assert ledger.entries[1].status == "COMPLETED"
    assert ledger.entries[1].parse_status == "RECOVERED_NONZERO_EXIT"
