"""Unit tests for multi-provider HTTP API bridges and transport routing (Options 1A + 2A)."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

import irh.infrastructure.executors.call_ledger as call_ledger
import irh.infrastructure.executors.capabilities as capabilities_mod
from irh.application.auth_manager import configure_api_endpoint, remove_endpoint_credentials
from irh.application.baseline_summarizer import VanillaSummarizerBaseline
from irh.infrastructure.executors.call_ledger import RealCallLedger
from irh.infrastructure.executors.capabilities import probe_provider_capability
from irh.infrastructure.executors.http_provider_cli import invoke_openai_compatible_completion
from irh.infrastructure.executors.subscribed import SubscribedAgentExecutor, SubscribedExecutorError
from irh.infrastructure.executors.subscribed_reviewer import (
    SubscribedReviewer,
    SubscribedReviewerError,
)


class _FakeHttpResponse:
    def __init__(
        self,
        payload: dict[str, Any] | None = None,
        *,
        sse_lines: list[str] | None = None,
        content_type: str = "text/event-stream; charset=utf-8",
        status_code: int = 200,
    ) -> None:
        self._payload = payload or {}
        self._sse_lines = sse_lines
        self.status_code = status_code
        self.headers = {"content-type": content_type}

    def raise_for_status(self) -> None:
        return None

    def read(self) -> bytes:
        return json.dumps(self._payload).encode("utf-8")

    def json(self) -> dict[str, Any]:
        return self._payload

    def iter_lines(self) -> Any:
        if self._sse_lines is not None:
            yield from self._sse_lines
            return
        text = self._payload["choices"][0]["message"]["content"]
        yield ": keepalive"
        yield "data: " + json.dumps(
            {
                "choices": [
                    {
                        "delta": {
                            "reasoning": "internal chain of thought that must not leak",
                            "content": text,
                        }
                    }
                ],
                "usage": {"total_tokens": 123},
            }
        )
        yield "data: [DONE]"


def test_http_bridge_opencode_cline_codex_and_public_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cred_file = tmp_path / "creds.json"
    monkeypatch.setenv("IRH_CREDENTIALS_PATH", str(cred_file))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    capabilities_mod.reset_live_catalog_caches()

    captured_calls: list[dict[str, Any]] = []
    progress_lines: list[str] = []
    response_mode = {"content_type": "text/event-stream; charset=utf-8"}

    @contextmanager
    def _fake_stream(_self: Any, method: str, url: str, **kwargs: Any) -> Any:
        captured_calls.append({"method": method, "url": url, **kwargs})
        yield _FakeHttpResponse(
            {"choices": [{"message": {"content": '{"verdict":"APPROVE"}'}}]},
            content_type=response_mode["content_type"],
        )

    monkeypatch.setattr("httpx.Client.stream", _fake_stream)

    # 1. OpenCode Zen strips 'opencode/' prefix, passes Bearer oc_sk_... & reasoning_effort & stream=True
    configure_api_endpoint("oc_sk_zen_test_9999", provider="opencode")
    out_oc = invoke_openai_compatible_completion(
        "opencode",
        "opencode/deepseek-v4.1-flash-free",
        "Check memory.",
        reasoning_effort="high",
        on_progress=progress_lines.append,
    )
    assert out_oc == '{"verdict":"APPROVE"}'
    assert "internal chain of thought" not in out_oc
    assert any("tokens used 123" in line for line in progress_lines)
    assert captured_calls[-1]["url"] == "https://opencode.ai/zen/v1/chat/completions"
    assert captured_calls[-1]["headers"]["Authorization"] == "Bearer oc_sk_zen_test_9999"
    assert captured_calls[-1]["json"]["model"] == "deepseek-v4.1-flash-free"
    assert captured_calls[-1]["json"]["reasoning_effort"] == "high"
    assert captured_calls[-1]["json"]["stream"] is True

    # 2. OpenCode 'public' key permits free models and fails closed for paid models
    configure_api_endpoint("public", provider="opencode")
    out_pub = invoke_openai_compatible_completion("opencode", "big-pickle", "Free ping")
    assert out_pub == '{"verdict":"APPROVE"}'
    assert captured_calls[-1]["headers"]["Authorization"] == "Bearer public"
    assert captured_calls[-1]["json"]["model"] == "big-pickle"

    calls_before_blocked = len(captured_calls)
    with pytest.raises(RuntimeError, match="only permits free models"):
        invoke_openai_compatible_completion("opencode", "deepseek-v4-pro", "Paid ping")
    assert len(captured_calls) == calls_before_blocked

    # 3. Cline Pass sends X-Response-Format: openai and handles non-SSE JSON fallback cleanly
    response_mode["content_type"] = "application/json"
    configure_api_endpoint("cl_pass_secret_1234", provider="cline")
    out_cline = invoke_openai_compatible_completion("cline", "cline-pass/glm-5.3", "Cline ping")
    assert out_cline == '{"verdict":"APPROVE"}'
    assert captured_calls[-1]["url"] == "https://api.cline.bot/api/v1/chat/completions"
    assert captured_calls[-1]["headers"]["Authorization"] == "Bearer cl_pass_secret_1234"
    assert captured_calls[-1]["headers"]["X-Response-Format"] == "openai"
    response_mode["content_type"] = "text/event-stream; charset=utf-8"

    # 4. Codex / OpenAI API omits temperature on reasoning models and preserves reasoning_effort
    configure_api_endpoint("sk-codex-direct-5678", provider="codex")
    invoke_openai_compatible_completion("codex", "o3", "Reason", reasoning_effort="high")
    assert captured_calls[-1]["url"] == "https://api.openai.com/v1/chat/completions"
    assert captured_calls[-1]["headers"]["Authorization"] == "Bearer sk-codex-direct-5678"
    assert "temperature" not in captured_calls[-1]["json"]
    assert captured_calls[-1]["json"]["reasoning_effort"] == "high"

    # 5. OpenRouter sets X-Title and sends unified reasoning={'effort': ...}
    configure_api_endpoint("sk-or-v1-test-4321", provider="openrouter")
    invoke_openai_compatible_completion(
        "openrouter", "deepseek/deepseek-r1:free", "Verify thesis", reasoning_effort="high"
    )
    assert captured_calls[-1]["url"] == "https://openrouter.ai/api/v1/chat/completions"
    assert captured_calls[-1]["headers"]["Authorization"] == "Bearer sk-or-v1-test-4321"
    assert captured_calls[-1]["headers"]["X-Title"] == "Industry Research Harness (IRH)"
    assert captured_calls[-1]["json"]["model"] == "deepseek/deepseek-r1:free"
    assert captured_calls[-1]["json"]["reasoning"] == {"effort": "high"}
    assert "reasoning_effort" not in captured_calls[-1]["json"]


def test_transport_routing_api_key_vs_cli_fallback_and_text_only_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cred_file = tmp_path / "creds.json"
    monkeypatch.setenv("IRH_CREDENTIALS_PATH", str(cred_file))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("IRH_REAL_EXECUTION", "1")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7890")
    capabilities_mod.reset_live_catalog_caches()

    # Clear provider env keys
    for k in (
        "IRH_OPENCODE_API_KEY",
        "OPENCODE_API_KEY",
        "IRH_CLINE_API_KEY",
        "CLINE_API_KEY",
        "IRH_CODEX_API_KEY",
        "CODEX_API_KEY",
        "IRH_OPENROUTER_API_KEY",
        "OPENROUTER_API_KEY",
    ):
        monkeypatch.delenv(k, raising=False)

    ledger = RealCallLedger(max_calls=10, storage_path=tmp_path / "ledger.json")
    monkeypatch.setattr(call_ledger, "_GLOBAL_CALL_LEDGER", ledger)

    # Mock remote Zen catalog with a model supporting reasoning_effort + custom allowlist fallback
    monkeypatch.setattr(
        capabilities_mod,
        "_http_get_json",
        lambda url, **_kw: (
            {
                "object": "list",
                "data": [
                    {
                        "id": "deepseek-v4.1-flash-free",
                        "recommended_api": "chat-completions",
                        "cost": {"text": {"input": {"price": 0}, "output": {"price": 0}}},
                        "capabilities": {
                            "reasoning": {"supported": True, "effort": ["low", "high"]}
                        },
                    }
                ],
            }
            if "opencode.ai" in url
            else {"free": [{"id": "cline-free/deepseek-v4.1-flash"}]}
        ),
    )

    # 1. With OpenCode Zen API key configured and NO 'opencode' CLI binary installed:
    #    probe reports CONFIGURED + transport='http', and executor/reviewer/baseline route via HTTP subprocess.
    configure_api_endpoint("oc_sk_transport_1111", provider="opencode")
    orig_which = shutil.which
    monkeypatch.setattr(
        shutil, "which", lambda name: None if name == "opencode" else orig_which(name)
    )
    probe = probe_provider_capability("opencode", check_auth=True)
    assert probe.auth_status == "CONFIGURED"
    assert probe.diagnostics.get("transport") == "http"

    child_process = MagicMock()
    child_process.returncode = 0
    child_process.communicate.return_value = ("OK", "")

    executor = SubscribedAgentExecutor(
        provider="opencode",
        model="deepseek-v4.1-flash-free",
        reasoning_effort="high",
        isolated_dir=tmp_path / "exec_dir",
    )
    reviewer = SubscribedReviewer(
        provider="opencode",
        model="deepseek-v4.1-flash-free",
        reasoning_effort="low",
        isolated_dir=tmp_path / "rev_dir",
    )
    baseline = VanillaSummarizerBaseline(
        provider="opencode",
        model="deepseek-v4.1-flash-free",
        reasoning_effort="low",
    )

    with patch("subprocess.Popen", return_value=child_process) as mock_popen:
        executor._invoke_cli("exec prompt", max_attempts=1)
        exec_cmd = mock_popen.call_args.args[0]
        exec_env = mock_popen.call_args.kwargs["env"]
        assert exec_cmd[0] == sys.executable
        assert "irh.infrastructure.executors.http_provider_cli" in exec_cmd
        assert exec_cmd[exec_cmd.index("--provider") + 1] == "opencode"
        assert exec_cmd[exec_cmd.index("--reasoning-effort") + 1] == "high"
        assert exec_env.get("HTTPS_PROXY") == "http://127.0.0.1:7890"
        assert executor.last_invocation["execution_trace"]["transport"] == "http"

        reviewer._invoke_cli("rev prompt")
        rev_cmd = mock_popen.call_args.args[0]
        assert "irh.infrastructure.executors.http_provider_cli" in rev_cmd
        assert rev_cmd[rev_cmd.index("--provider") + 1] == "opencode"

        baseline._invoke_cli("base prompt", isolated_dir=tmp_path / "base_dir")
        base_cmd = mock_popen.call_args.args[0]
        assert "irh.infrastructure.executors.http_provider_cli" in base_cmd
        assert base_cmd[base_cmd.index("--provider") + 1] == "opencode"

    # 2. Removing OpenCode API key falls back to local CLI binary and adds 'opencode/' prefix for bare IDs
    remove_endpoint_credentials("opencode")
    fake_oc_bin = tmp_path / "bin" / "opencode"
    fake_oc_bin.parent.mkdir(parents=True)
    fake_oc_bin.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    fake_oc_bin.chmod(0o755)
    monkeypatch.setattr(
        shutil, "which", lambda name: str(fake_oc_bin) if name == "opencode" else orig_which(name)
    )
    cli_executor = SubscribedAgentExecutor(
        provider="opencode",
        model="deepseek-v4.1-flash-free",
        reasoning_effort="high",
        isolated_dir=tmp_path / "exec_cli_dir",
    )
    with patch("subprocess.Popen", return_value=child_process) as mock_popen:
        cli_executor._invoke_cli("cli prompt", max_attempts=1)
        cli_cmd = mock_popen.call_args.args[0]
        cli_env = mock_popen.call_args.kwargs["env"]
        assert cli_cmd[0] == str(fake_oc_bin)
        assert cli_cmd[cli_cmd.index("--model") + 1] == "opencode/deepseek-v4.1-flash-free#high"
        assert "HTTPS_PROXY" not in cli_env
        assert cli_executor.last_invocation["execution_trace"]["transport"] == "cli"

    # 3. WP0 / W8 invariant: require_text_only=True forces Cline isolated CLI runtime even when Cline API key is set!
    configure_api_endpoint("cl_key_should_not_override_text_only", provider="cline")
    fake_cline_bin = tmp_path / "bin" / "cline"
    fake_cline_bin.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    fake_cline_bin.chmod(0o755)
    monkeypatch.setattr(
        shutil, "which", lambda name: str(fake_cline_bin) if name == "cline" else orig_which(name)
    )
    source_cline_dir = tmp_path / "cline-auth-source"
    (source_cline_dir / "settings").mkdir(parents=True)
    (source_cline_dir / "globalState.json").write_text('{"auth":"state"}', encoding="utf-8")
    (source_cline_dir / "secrets.json").write_text('{"auth":"secret"}', encoding="utf-8")
    (source_cline_dir / "settings" / "providers.json").write_text(
        '{"providers":{"cline":{"settings":{"auth":{}}}}}', encoding="utf-8"
    )
    monkeypatch.setenv("CLINE_DATA_DIR", str(source_cline_dir))

    cline_exec = SubscribedAgentExecutor(
        provider="cline",
        model="cline-free/deepseek-v4.1-flash",
        reasoning_effort="none",
        isolated_dir=tmp_path / "cline_text_only_dir",
    )
    with patch("subprocess.Popen", return_value=child_process) as mock_popen:
        cline_exec._invoke_cli(
            "text-only prompt", max_attempts=1, require_empty_cwd=True, require_text_only=True
        )
        t_cmd = mock_popen.call_args.args[0]
        assert t_cmd[0] == str(fake_cline_bin)
        assert "--json" in t_cmd
        assert cline_exec.last_invocation["execution_trace"]["transport"] == "cli"

    # 4. OpenRouter probe transitions MISSING -> CONFIGURED and routes via http_provider_cli with proxy
    probe_or_missing = probe_provider_capability("openrouter", check_auth=True)
    assert probe_or_missing.auth_status == "MISSING"
    configure_api_endpoint("sk-or-v1-transport-7777", provider="openrouter")
    probe_or_ready = probe_provider_capability("openrouter", check_auth=True)
    assert probe_or_ready.auth_status == "CONFIGURED"
    assert probe_or_ready.diagnostics.get("transport") == "http"

    or_exec = SubscribedAgentExecutor(
        provider="openrouter",
        model="openai/gpt-4o-mini",
        isolated_dir=tmp_path / "openrouter_dir",
    )
    with patch("subprocess.Popen", return_value=child_process) as mock_popen:
        or_exec._invoke_cli("openrouter prompt", max_attempts=1)
        or_cmd = mock_popen.call_args.args[0]
        or_env = mock_popen.call_args.kwargs["env"]
        assert or_cmd[0] == sys.executable
        assert "irh.infrastructure.executors.http_provider_cli" in or_cmd
        assert or_cmd[or_cmd.index("--provider") + 1] == "openrouter"
        assert or_env.get("HTTPS_PROXY") == "http://127.0.0.1:7890"
        assert or_exec.last_invocation["execution_trace"]["transport"] == "http"

    # 5. Non-zero exit on HTTP subprocess labels transport as 'HTTP API' rather than 'CLI'
    fail_proc = MagicMock()
    fail_proc.returncode = 1
    fail_proc.communicate.return_value = ("", "HTTP provider error: 429 Too Many Requests")
    with patch("subprocess.Popen", return_value=fail_proc):
        with pytest.raises(Exception, match="Openrouter HTTP API exited with code 1"):
            or_exec._invoke_cli("http fail prompt", max_attempts=1)


def test_http_transport_does_not_retry_on_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cred_file = tmp_path / "creds.json"
    monkeypatch.setenv("IRH_CREDENTIALS_PATH", str(cred_file))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("IRH_REAL_EXECUTION", "1")
    capabilities_mod.reset_live_catalog_caches()

    ledger = RealCallLedger(max_calls=10, storage_path=tmp_path / "timeout-ledger.json")
    monkeypatch.setattr(call_ledger, "_GLOBAL_CALL_LEDGER", ledger)
    configure_api_endpoint("cl_timeout_key_1234", provider="cline")

    executor = SubscribedAgentExecutor(
        provider="cline",
        model="z-ai/glm-5.3-flash",
        isolated_dir=tmp_path / "exec_timeout_dir",
    )
    timeout_proc = MagicMock()
    timeout_proc.returncode = 1
    timeout_proc.communicate.return_value = ("", "The read operation timed out")

    with patch("subprocess.Popen", return_value=timeout_proc) as mock_popen:
        with pytest.raises(SubscribedExecutorError, match="timed out"):
            executor._invoke_cli("slow prompt", max_attempts=3)
    assert mock_popen.call_count == 1
    assert ledger.entries[-1].parse_status == "TIMEOUT"

    reviewer = SubscribedReviewer(
        provider="cline",
        model="z-ai/glm-5.3-flash",
        isolated_dir=tmp_path / "rev_timeout_dir",
    )
    rev_timeout_proc = MagicMock()
    rev_timeout_proc.pid = 4321
    rev_timeout_proc.returncode = -15
    rev_timeout_proc.communicate.side_effect = [
        subprocess.TimeoutExpired(cmd="http", timeout=1, output="", stderr=""),
        ("", "timed out"),
    ]
    with (
        patch("subprocess.Popen", return_value=rev_timeout_proc) as rev_popen,
        patch("os.getpgid", return_value=4321),
        patch("os.killpg"),
    ):
        with pytest.raises(SubscribedReviewerError, match="timed out"):
            reviewer._invoke_cli("Phase: BLIND\nslow review prompt")
    assert rev_popen.call_count == 1
    assert ledger.entries[-1].parse_status == "TIMEOUT"
