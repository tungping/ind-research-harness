"""Unit tests for real execution opt-in guards, capabilities validation, and call ledger (R0 / I01)."""

from __future__ import annotations

import json
import subprocess
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import irh.infrastructure.executors.call_ledger as call_ledger
from irh.application.baseline_summarizer import VanillaSummarizerBaseline
from irh.infrastructure.executors.call_ledger import (
    CallBudgetExceededError,
    RealCallLedger,
    RealExecutionDisabledError,
    is_real_execution_opted_in,
)
from irh.infrastructure.executors.capabilities import (
    get_provider_capability,
    is_provider_unavailable_failure,
    validate_provider_and_model,
)
from irh.infrastructure.executors.subscribed import (
    SubscribedAgentExecutor,
    SubscribedExecutorError,
)
from irh.infrastructure.executors.subscribed_reviewer import (
    SubscribedReviewer,
    SubscribedReviewerError,
)


def test_real_execution_disabled_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("IRH_REAL_EXECUTION", raising=False)
    assert is_real_execution_opted_in() is False


def test_real_execution_opt_in_variants(monkeypatch: pytest.MonkeyPatch) -> None:
    for val in ("1", "true", "yes", "TRUE", "Yes"):
        monkeypatch.setenv("IRH_REAL_EXECUTION", val)
        assert is_real_execution_opted_in() is True

    for val in ("0", "false", "no", "", "random"):
        monkeypatch.setenv("IRH_REAL_EXECUTION", val)
        assert is_real_execution_opted_in() is False


def test_executor_invoke_cli_blocked_when_opt_in_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("IRH_REAL_EXECUTION", raising=False)
    executor = SubscribedAgentExecutor(provider="codex", model="gpt-5.6-sol")

    with patch("subprocess.run") as mock_subprocess:
        with pytest.raises(RealExecutionDisabledError, match="Explicit opt-in required"):
            executor._invoke_cli("Hello")
        mock_subprocess.assert_not_called()


def test_reviewer_invoke_cli_blocked_when_opt_in_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("IRH_REAL_EXECUTION", raising=False)
    reviewer = SubscribedReviewer(provider="opencode", model="opencode/deepseek-v4.1-flash-free")

    with patch("subprocess.run") as mock_subprocess:
        with pytest.raises(RealExecutionDisabledError, match="Explicit opt-in required"):
            reviewer._invoke_cli("Review prompt")
        mock_subprocess.assert_not_called()


def test_unknown_provider_rejected_at_init() -> None:
    with pytest.raises(SubscribedExecutorError, match="Unsupported provider 'invalid_llm'"):
        SubscribedAgentExecutor(provider="invalid_llm")

    with pytest.raises(SubscribedReviewerError, match="Unsupported provider 'invalid_llm'"):
        SubscribedReviewer(provider="invalid_llm")
    with pytest.raises(SubscribedExecutorError, match="Unsupported provider 'antigravity'"):
        SubscribedAgentExecutor(provider="antigravity")


def test_unknown_model_rejected_at_init() -> None:
    with pytest.raises(SubscribedExecutorError, match="Unsupported model 'unsupported_model_123'"):
        SubscribedAgentExecutor(provider="codex", model="unsupported_model_123")

    with pytest.raises(SubscribedReviewerError, match="Unsupported model 'unsupported_model_123'"):
        SubscribedReviewer(provider="opencode", model="unsupported_model_123")


def test_provider_capabilities_registry_matches_spec() -> None:
    codex_cap = get_provider_capability("codex")
    assert codex_cap.provider == "codex"
    assert codex_cap.detected_version == "0.153.4"
    assert "gpt-5.6-sol" in codex_cap.supported_models
    assert "gpt-5.6-luna" in codex_cap.supported_models
    assert "xhigh" in codex_cap.supported_reasoning_efforts
    assert codex_cap.sandbox_mode == "read-only"
    assert codex_cap.cancellation_support == "UNVERIFIED"

    oc_cap = get_provider_capability("opencode")
    assert oc_cap.provider == "opencode"
    assert oc_cap.detected_version == "2.0.32"
    assert "opencode/deepseek-v4.1-flash-free" in oc_cap.supported_models
    assert "opencode/glm-5.3-flash-free" in oc_cap.supported_models
    assert oc_cap.sandbox_mode == "--standalone"
    assert oc_cap.cancellation_support == "UNVERIFIED"
    assert (
        VanillaSummarizerBaseline(provider="opencode").model == "opencode/deepseek-v4.1-flash-free"
    )
    cline_cap = get_provider_capability("cline")
    assert cline_cap.provider == "cline"
    assert cline_cap.detected_version == "3.0.61"
    assert "z-ai/glm-5.3-flash" in cline_cap.supported_models
    assert "cline-free/muse-spark-1.3-contributor" in cline_cap.supported_models
    assert "deepseek/deepseek-v4-flash" in cline_cap.supported_models
    assert validate_provider_and_model("cline", "cline-free/deepseek-v4.1-flash") is cline_cap
    assert cline_cap.default_model == "z-ai/glm-5.3-flash"
    assert "all known tools disabled" in cline_cap.sandbox_mode
    assert cline_cap.supported_reasoning_efforts == ["none", "low"]
    assert "--config" in cline_cap.supported_flags
    assert "--data-dir" in cline_cap.supported_flags
    assert "--system" in cline_cap.supported_flags
    assert "--compaction" in cline_cap.supported_flags
    assert "--hooks-dir" in cline_cap.supported_flags


def test_codex_reasoning_effort_is_passed_to_cli_and_proxy_isolated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Configured Codex model/effort must reach the child process without shell proxies."""
    import irh.infrastructure.executors.call_ledger as call_ledger

    monkeypatch.setenv("IRH_REAL_EXECUTION", "1")
    monkeypatch.setenv("HTTPS_PROXY", "http://unsupported-proxy.invalid")
    ledger = RealCallLedger(max_calls=1, storage_path=tmp_path / "ledger.json")
    monkeypatch.setattr(call_ledger, "_GLOBAL_CALL_LEDGER", ledger)
    executor = SubscribedAgentExecutor(
        provider="codex",
        model="gpt-5.6-luna",
        reasoning_effort="xhigh",
        isolated_dir=tmp_path / "scratch",
    )

    child_process = MagicMock()
    child_process.returncode = 0
    child_process.communicate.return_value = ("OK", "")
    with patch("subprocess.Popen", return_value=child_process) as child:
        output, tokens = executor._invoke_cli("prompt", max_attempts=1)

    command = child.call_args.args[0]
    assert command[command.index("-m") + 1] == "gpt-5.6-luna"
    assert command[command.index("-c") + 1] == "model_reasoning_effort=xhigh"
    assert command[-1] == "prompt"
    child_env = child.call_args.kwargs["env"]
    assert "HTTPS_PROXY" not in child_env
    assert output == "OK"
    assert tokens is None


def test_cline_model_and_isolated_cwd_are_passed_to_cli_and_proxies_are_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import irh.infrastructure.executors.call_ledger as call_ledger

    monkeypatch.setenv("IRH_REAL_EXECUTION", "1")
    monkeypatch.setenv("http_proxy", "http://unsupported-proxy.invalid")
    monkeypatch.setenv("HTTPS_PROXY", "http://unsupported-proxy.invalid")
    monkeypatch.setenv("socks5_proxy", "socks5://unsupported-proxy.invalid")
    source_data_dir = tmp_path / "cline-auth-source"
    (source_data_dir / "settings").mkdir(parents=True)
    (source_data_dir / "globalState.json").write_text('{"auth":"state"}', encoding="utf-8")
    (source_data_dir / "secrets.json").write_text('{"auth":"secret"}', encoding="utf-8")
    (source_data_dir / "settings" / "providers.json").write_text(
        '{"providers":{"cline":{"settings":{"auth":{}}}}}', encoding="utf-8"
    )
    monkeypatch.setenv("CLINE_DATA_DIR", str(source_data_dir))
    ledger = RealCallLedger(max_calls=1, storage_path=tmp_path / "cline-ledger.json")
    monkeypatch.setattr(call_ledger, "_GLOBAL_CALL_LEDGER", ledger)
    executor = SubscribedAgentExecutor(
        provider="cline",
        model="cline-free/deepseek-v4.1-flash",
        reasoning_effort="none",
        timeout_seconds=300,
        isolated_dir=tmp_path / "cline-scratch",
    )

    child_process = MagicMock()
    child_process.returncode = 0
    child_process.communicate.return_value = ('{"ok":true}', "")
    runtime_paths_seen = False
    child_settings: dict[str, object] = {}

    def _fake_popen(command: list[str], **kwargs: object) -> MagicMock:
        nonlocal runtime_paths_seen, child_settings
        runtime_dir = Path(command[command.index("--config") + 1]).parent
        hook_dir = Path(command[command.index("--hooks-dir") + 1])
        child_env = kwargs["env"]
        assert isinstance(child_env, dict)
        settings_path = Path(str(child_env["CLINE_GLOBAL_SETTINGS_PATH"]))
        child_settings = json.loads(settings_path.read_text(encoding="utf-8"))
        runtime_data_dir = Path(str(child_env["CLINE_DATA_DIR"]))
        assert (runtime_data_dir / "globalState.json").read_text(
            encoding="utf-8"
        ) == '{"auth":"state"}'
        assert (runtime_data_dir / "secrets.json").read_text(
            encoding="utf-8"
        ) == '{"auth":"secret"}'
        assert (runtime_data_dir / "settings" / "providers.json").read_text(
            encoding="utf-8"
        ) == '{"providers":{"cline":{"settings":{"auth":{}}}}}'
        runtime_paths_seen = (
            runtime_dir.is_dir()
            and Path(command[command.index("--data-dir") + 1]).is_dir()
            and hook_dir.is_dir()
        )
        return child_process

    with patch("subprocess.Popen", side_effect=_fake_popen) as child:
        output, tokens = executor._invoke_cli("prompt", max_attempts=1)

    command = child.call_args.args[0]
    assert command[command.index("--provider") + 1] == "cline"
    assert command[command.index("--model") + 1] == "cline-free/deepseek-v4.1-flash"
    assert command[command.index("--thinking") + 1] == "none"
    assert command[command.index("--timeout") + 1] == "295"
    assert command[command.index("--system") + 1]
    assert command[command.index("--compaction") + 1] == "off"
    assert command[command.index("--retries") + 1] == "0"
    assert runtime_paths_seen is True
    disabled_tools = child_settings["disabledTools"]
    assert isinstance(disabled_tools, list)
    assert "read_files" in disabled_tools
    assert "fetch_web_content" in disabled_tools
    assert child_settings["toolAutoApprove"] is False
    assert not Path(command[command.index("--hooks-dir") + 1]).exists()
    assert not Path(command[command.index("--config") + 1]).parent.exists()
    assert command[-1] == "prompt"
    assert command[command.index("--cwd") + 1] == str(tmp_path / "cline-scratch")
    child_env = child.call_args.kwargs["env"]
    assert "http_proxy" not in child_env
    assert "HTTPS_PROXY" not in child_env
    assert "socks5_proxy" not in child_env
    assert output == '{"ok":true}'
    assert tokens is None


def test_research_empty_response_retries_once_and_persists_both_attempts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty response is technical: retry once, with one ledger entry per process."""
    import irh.infrastructure.executors.call_ledger as call_ledger

    monkeypatch.setenv("IRH_REAL_EXECUTION", "1")
    ledger = RealCallLedger(max_calls=2, storage_path=tmp_path / "retry-ledger.json")
    monkeypatch.setattr(call_ledger, "_GLOBAL_CALL_LEDGER", ledger)
    executor = SubscribedAgentExecutor(
        provider="codex", model="gpt-5.6-sol", isolated_dir=tmp_path / "scratch"
    )

    first = MagicMock()
    first.returncode = 0
    first.communicate.return_value = ("", "first stderr")
    second = MagicMock()
    second.returncode = 0
    second.communicate.return_value = ("usable output", "")

    with patch("subprocess.Popen", side_effect=[first, second]) as child:
        output, tokens = executor._invoke_cli("prompt with no secrets")

    assert child.call_count == 2
    assert output == "usable output"
    assert tokens is None
    assert [entry.status for entry in ledger.entries] == ["FAILED", "COMPLETED"]
    assert ledger.entries[0].parse_status == "EMPTY_RESPONSE"
    assert ledger.entries[0].stderr == "first stderr"
    assert ledger.entries[1].parse_status == "CAPTURED"
    assert ledger.entries[1].prompt_hash is not None
    assert ledger.entries[1].prompt_summary == "prompt with no secrets"


def test_single_attempt_budget_does_not_retry_empty_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import irh.infrastructure.executors.call_ledger as call_ledger

    monkeypatch.setenv("IRH_REAL_EXECUTION", "1")
    ledger = RealCallLedger(max_calls=2, storage_path=tmp_path / "single-attempt-ledger.json")
    monkeypatch.setattr(call_ledger, "_GLOBAL_CALL_LEDGER", ledger)
    executor = SubscribedAgentExecutor(
        provider="codex", model="gpt-5.6-sol", isolated_dir=tmp_path / "scratch"
    )
    child_process = MagicMock()
    child_process.returncode = 0
    child_process.communicate.return_value = ("", "empty response")

    with patch("subprocess.Popen", return_value=child_process) as child:
        with pytest.raises(SubscribedExecutorError, match="empty stdout"):
            executor._invoke_cli("single-attempt prompt", max_attempts=1)

    child.assert_called_once()
    assert ledger.calls_count == 1
    assert [entry.status for entry in ledger.entries] == ["FAILED"]
    assert ledger.entries[0].parse_status == "EMPTY_RESPONSE"


def test_nonzero_exit_is_not_retried_and_keeps_output_in_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import irh.infrastructure.executors.call_ledger as call_ledger

    monkeypatch.setenv("IRH_REAL_EXECUTION", "1")
    ledger = RealCallLedger(max_calls=2, storage_path=tmp_path / "nonzero-ledger.json")
    monkeypatch.setattr(call_ledger, "_GLOBAL_CALL_LEDGER", ledger)
    executor = SubscribedAgentExecutor(provider="codex", isolated_dir=tmp_path / "scratch")
    child_process = MagicMock()
    child_process.returncode = 17
    child_process.communicate.return_value = ("partial stdout", "fatal stderr")

    with patch("subprocess.Popen", return_value=child_process) as child:
        with pytest.raises(SubscribedExecutorError, match="exited with code 17"):
            executor._invoke_cli("nonzero prompt")

    child.assert_called_once()
    assert ledger.calls_count == 1
    entry = ledger.entries[0]
    assert entry.status == "FAILED"
    assert entry.parse_status == "NONZERO_EXIT"
    assert entry.stdout == "partial stdout"
    assert entry.stderr == "fatal stderr"


def test_provider_usage_limit_is_unavailable_and_not_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A provider quota error is unavailable, not malformed JSON or a retryable timeout."""
    import irh.infrastructure.executors.call_ledger as call_ledger

    monkeypatch.setenv("IRH_REAL_EXECUTION", "1")
    ledger = RealCallLedger(max_calls=2, storage_path=tmp_path / "usage-limit-ledger.json")
    monkeypatch.setattr(call_ledger, "_GLOBAL_CALL_LEDGER", ledger)
    reviewer = SubscribedReviewer(
        provider="codex", model="gpt-5.6-sol", isolated_dir=tmp_path / "review-scratch"
    )
    child_process = MagicMock()
    child_process.returncode = 1
    child_process.communicate.return_value = (
        "",
        "ERROR: You've hit your usage limit. Try again later.",
    )

    with patch("subprocess.Popen", return_value=child_process) as child:
        with pytest.raises(SubscribedReviewerError, match="usage limit"):
            reviewer._invoke_cli("Phase: BLIND\nquota prompt")

    child.assert_called_once()
    assert is_provider_unavailable_failure(
        "codex", "Codex CLI exited with code 1", child_process.communicate.return_value[1]
    )
    assert ledger.entries[0].parse_status == "PROVIDER_UNAVAILABLE"
    assert ledger.entries[0].status == "FAILED"


def test_provider_reported_timeout_exit_retries_once_and_is_ledgered_as_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A CLI-owned timeout returned as exit 1 is technical and retryable once."""
    import irh.infrastructure.executors.call_ledger as call_ledger

    monkeypatch.setenv("IRH_REAL_EXECUTION", "1")
    ledger = RealCallLedger(max_calls=2, storage_path=tmp_path / "provider-timeout-ledger.json")
    monkeypatch.setattr(call_ledger, "_GLOBAL_CALL_LEDGER", ledger)
    executor = SubscribedAgentExecutor(
        provider="cline",
        model="z-ai/glm-5.3-flash",
        isolated_dir=tmp_path / "scratch",
    )
    first = MagicMock()
    first.returncode = 1
    first.communicate.return_value = ("partial stdout", "run timed out after 115s")
    second = MagicMock()
    second.returncode = 0
    second.communicate.return_value = ("usable output", "")

    with patch("subprocess.Popen", side_effect=[first, second]) as child:
        output, tokens = executor._invoke_cli("provider timeout prompt")

    assert child.call_count == 2
    assert output == "usable output"
    assert tokens is None
    assert [entry.status for entry in ledger.entries] == ["FAILED", "COMPLETED"]
    assert ledger.entries[0].parse_status == "TIMEOUT"
    assert ledger.entries[0].stderr == "run timed out after 115s"


def test_timeout_prefers_complete_drained_output_over_partial_exception_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import irh.infrastructure.executors.subscribed as subscribed

    monkeypatch.setenv("IRH_REAL_EXECUTION", "1")
    ledger_path = tmp_path / "timeout-ledger.json"
    ledger = RealCallLedger(max_calls=1, storage_path=ledger_path)
    monkeypatch.setattr(call_ledger, "_GLOBAL_CALL_LEDGER", ledger)
    executor = SubscribedAgentExecutor(provider="codex", isolated_dir=tmp_path / "scratch")
    child_process = MagicMock()
    child_process.pid = 1234
    child_process.returncode = -15
    partial_stdout = "before timeout\n"
    partial_stderr = "stderr before timeout\n"
    complete_stdout = partial_stdout + "during SIGTERM\n"
    complete_stderr = partial_stderr + "stderr during SIGTERM\n"
    child_process.communicate.side_effect = [
        subprocess.TimeoutExpired(
            cmd="codex", timeout=1, output=partial_stdout, stderr=partial_stderr
        ),
        (complete_stdout, complete_stderr),
    ]

    with (
        patch("subprocess.Popen", return_value=child_process) as child,
        patch.object(subscribed.os, "getpgid", return_value=1234),
        patch.object(subscribed.os, "killpg") as killpg,
    ):
        with pytest.raises(SubscribedExecutorError, match="timed out"):
            executor._invoke_cli("timeout prompt", max_attempts=1)

    assert child.call_count == 1
    killpg.assert_called_once()
    assert len(ledger.entries) == 1
    assert ledger.entries[0].status == "FAILED"
    assert ledger.entries[0].parse_status == "TIMEOUT"
    assert ledger.entries[0].stdout == complete_stdout
    assert ledger.entries[0].stderr == complete_stderr
    assert executor.last_invocation is not None
    assert executor.last_invocation["stdout"] == complete_stdout
    assert executor.last_invocation["stderr"] == complete_stderr
    persisted_entry = json.loads(ledger_path.read_text(encoding="utf-8"))["entries"][0]
    assert persisted_entry["stdout"] == complete_stdout
    assert persisted_entry["stderr"] == complete_stderr


def test_reviewer_empty_response_retries_once_with_phase_and_unknown_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import irh.infrastructure.executors.call_ledger as call_ledger

    monkeypatch.setenv("IRH_REAL_EXECUTION", "1")
    ledger = RealCallLedger(max_calls=2, storage_path=tmp_path / "review-retry-ledger.json")
    monkeypatch.setattr(call_ledger, "_GLOBAL_CALL_LEDGER", ledger)
    reviewer = SubscribedReviewer(
        provider="opencode",
        model="opencode/deepseek-v4.1-flash-free",
        isolated_dir=tmp_path / "review-scratch",
    )
    first = MagicMock()
    first.returncode = 0
    first.communicate.return_value = ("", "empty")
    second = MagicMock()
    second.returncode = 0
    second.communicate.return_value = ("review output", "")

    with patch("subprocess.Popen", side_effect=[first, second]):
        assert reviewer._invoke_cli("Phase: BLIND\nreview prompt") == "review output"

    assert [entry.phase for entry in ledger.entries] == ["BLIND_REVIEW", "BLIND_REVIEW"]
    assert ledger.entries[0].status == "FAILED"
    assert ledger.entries[0].parse_status == "EMPTY_RESPONSE"
    assert ledger.entries[1].status == "COMPLETED"
    assert ledger.entries[1].tokens_used is None


def test_reviewer_provider_reported_timeout_retries_once_and_is_ledgered_as_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import irh.infrastructure.executors.call_ledger as call_ledger

    monkeypatch.setenv("IRH_REAL_EXECUTION", "1")
    ledger = RealCallLedger(max_calls=2, storage_path=tmp_path / "review-timeout-ledger.json")
    monkeypatch.setattr(call_ledger, "_GLOBAL_CALL_LEDGER", ledger)
    reviewer = SubscribedReviewer(
        provider="cline",
        model="z-ai/glm-5.3-flash",
        isolated_dir=tmp_path / "review-scratch",
    )
    first = MagicMock()
    first.returncode = 1
    first.communicate.return_value = ("partial review", "operation timed out")
    second = MagicMock()
    second.returncode = 0
    second.communicate.return_value = ("usable review", "")

    with patch("subprocess.Popen", side_effect=[first, second]) as child:
        assert reviewer._invoke_cli("Phase: BLIND\nreview prompt") == "usable review"

    assert child.call_count == 2
    assert [entry.status for entry in ledger.entries] == ["FAILED", "COMPLETED"]
    assert ledger.entries[0].parse_status == "TIMEOUT"
    assert ledger.entries[0].stderr == "operation timed out"


def test_reviewer_host_probe_uses_distinct_ledger_phase(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import irh.infrastructure.executors.call_ledger as call_ledger

    monkeypatch.setenv("IRH_REAL_EXECUTION", "1")
    ledger = RealCallLedger(max_calls=1, storage_path=tmp_path / "probe-ledger.json")
    monkeypatch.setattr(call_ledger, "_GLOBAL_CALL_LEDGER", ledger)
    reviewer = SubscribedReviewer(
        provider="codex",
        model="gpt-5.6-sol",
        reasoning_effort="medium",
        isolated_dir=tmp_path / "probe-scratch",
    )
    process = MagicMock()
    process.returncode = 0
    process.communicate.return_value = ('{"probe":"ok"}', "")

    with patch("subprocess.Popen", return_value=process) as popen:
        assert reviewer._invoke_cli('Phase: HOST_PROBE\nReturn {"probe":"ok"}.') == (
            '{"probe":"ok"}'
        )

    assert [entry.phase for entry in ledger.entries] == ["HOST_PROBE"]
    command = popen.call_args.args[0]
    assert "--sandbox" in command
    assert "read-only" in command


def test_baseline_empty_response_retries_once_and_records_unknown_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import irh.infrastructure.executors.call_ledger as call_ledger
    from irh.application.baseline_summarizer import VanillaSummarizerBaseline

    monkeypatch.setenv("IRH_REAL_EXECUTION", "1")
    ledger = RealCallLedger(max_calls=2, storage_path=tmp_path / "baseline-retry-ledger.json")
    monkeypatch.setattr(call_ledger, "_GLOBAL_CALL_LEDGER", ledger)
    baseline = VanillaSummarizerBaseline(provider="codex", model="gpt-5.6-sol", mode="subscribed")
    first = MagicMock()
    first.returncode = 0
    first.communicate.return_value = ("", "empty")
    second = MagicMock()
    second.returncode = 0
    second.communicate.return_value = ("usable baseline output", "")

    with patch("subprocess.Popen", side_effect=[first, second]) as child:
        output = baseline._invoke_cli("baseline prompt", case_id="CASE-BASELINE")

    assert child.call_count == 2
    assert output == "usable baseline output"
    assert [entry.phase for entry in ledger.entries] == ["BASELINE", "BASELINE"]
    assert ledger.entries[0].status == "FAILED"
    assert ledger.entries[0].parse_status == "EMPTY_RESPONSE"
    assert ledger.entries[1].status == "COMPLETED"
    assert ledger.entries[1].tokens_used is None


def test_baseline_provider_reported_timeout_retries_once_and_is_ledgered_as_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import irh.infrastructure.executors.call_ledger as call_ledger
    from irh.application.baseline_summarizer import VanillaSummarizerBaseline

    monkeypatch.setenv("IRH_REAL_EXECUTION", "1")
    ledger = RealCallLedger(max_calls=2, storage_path=tmp_path / "baseline-timeout-ledger.json")
    monkeypatch.setattr(call_ledger, "_GLOBAL_CALL_LEDGER", ledger)
    baseline = VanillaSummarizerBaseline(
        provider="cline",
        model="z-ai/glm-5.3-flash",
        mode="subscribed",
    )
    first = MagicMock()
    first.returncode = 1
    first.communicate.return_value = ("partial baseline", "run timed out")
    second = MagicMock()
    second.returncode = 0
    second.communicate.return_value = ("usable baseline", "")

    with patch("subprocess.Popen", side_effect=[first, second]) as child:
        assert baseline._invoke_cli("baseline prompt", case_id="CASE-BASELINE") == (
            "usable baseline"
        )

    assert child.call_count == 2
    assert [entry.status for entry in ledger.entries] == ["FAILED", "COMPLETED"]
    assert ledger.entries[0].parse_status == "TIMEOUT"
    assert ledger.entries[0].stderr == "run timed out"


def test_invalid_json_parse_status_is_attached_to_completed_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import irh.infrastructure.executors.call_ledger as call_ledger

    monkeypatch.setenv("IRH_REAL_EXECUTION", "1")
    ledger = RealCallLedger(max_calls=1, storage_path=tmp_path / "invalid-json-ledger.json")
    monkeypatch.setattr(call_ledger, "_GLOBAL_CALL_LEDGER", ledger)
    executor = SubscribedAgentExecutor(provider="codex", isolated_dir=tmp_path / "scratch")
    child_process = MagicMock()
    child_process.returncode = 0
    child_process.communicate.return_value = ("not-json", "diagnostic stderr")

    with patch("subprocess.Popen", return_value=child_process):
        output, _ = executor._invoke_cli("invalid json prompt")
    with pytest.raises(SubscribedExecutorError, match="valid JSON") as exc_info:
        executor._extract_json_payload(output)
    executor._record_parse_status("INVALID_JSON", str(exc_info.value))

    entry = ledger.entries[0]
    assert entry.status == "COMPLETED"
    assert entry.parse_status == "INVALID_JSON"
    assert entry.error_message is not None
    assert entry.stdout == "not-json"
    assert entry.stderr == "diagnostic stderr"


def test_reviewer_json_extractor_chooses_complete_envelope_after_noise() -> None:
    reviewer = SubscribedReviewer(provider="codex", model="gpt-5.6-sol")
    envelope = {"verdict": "APPROVE", "items": [], "identified_gaps": []}
    output = '{"target_id":"nested"}\nreview commentary\n' + json.dumps(envelope)

    assert reviewer._extract_json_payload(output, required_keys={"verdict", "items"}) == envelope


def test_budget_exhaustion_after_first_failed_attempt_spawns_no_retry_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import irh.infrastructure.executors.call_ledger as call_ledger

    monkeypatch.setenv("IRH_REAL_EXECUTION", "1")
    ledger = RealCallLedger(max_calls=1, storage_path=tmp_path / "retry-budget-ledger.json")
    monkeypatch.setattr(call_ledger, "_GLOBAL_CALL_LEDGER", ledger)
    executor = SubscribedAgentExecutor(provider="codex", isolated_dir=tmp_path / "scratch")
    child_process = MagicMock()
    child_process.returncode = 0
    child_process.communicate.return_value = ("", "empty")

    with patch("subprocess.Popen", return_value=child_process) as child:
        with pytest.raises(CallBudgetExceededError, match="limit is 1"):
            executor._invoke_cli("budget prompt")

    child.assert_called_once()
    assert ledger.calls_count == 1
    assert ledger.entries[0].status == "FAILED"
    assert ledger.entries[0].parse_status == "EMPTY_RESPONSE"


def test_cancelled_research_process_is_recorded_without_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import irh.infrastructure.executors.call_ledger as call_ledger

    monkeypatch.setenv("IRH_REAL_EXECUTION", "1")
    ledger = RealCallLedger(max_calls=2, storage_path=tmp_path / "cancel-ledger.json")
    monkeypatch.setattr(call_ledger, "_GLOBAL_CALL_LEDGER", ledger)
    executor = SubscribedAgentExecutor(provider="codex", isolated_dir=tmp_path / "scratch")
    started = threading.Event()
    release = threading.Event()
    child_process = MagicMock()
    child_process.returncode = -15

    def communicate(*_args: object, **_kwargs: object) -> tuple[str, str]:
        started.set()
        release.wait(timeout=2)
        return "partial before cancel", "cancel stderr"

    child_process.communicate.side_effect = communicate
    errors: list[BaseException] = []

    def invoke() -> None:
        try:
            executor._invoke_cli("cancel prompt")
        except BaseException as exc:  # pragma: no cover - assertion below reports the error
            errors.append(exc)

    import irh.infrastructure.executors.subscribed as subscribed

    with (
        patch(
            "irh.infrastructure.executors.subscribed._terminate_process_group",
            return_value=("drained", "drained stderr"),
        ),
        patch.object(subscribed.os, "killpg") as killpg,
    ):
        worker = threading.Thread(target=invoke)
        with patch("subprocess.Popen", return_value=child_process):
            worker.start()
            assert started.wait(timeout=2)
            assert executor.cancel_active("test cancellation") is True
            release.set()
            worker.join(timeout=2)

    killpg.assert_not_called()
    child_process.terminate.assert_called_once()
    assert not worker.is_alive()
    assert len(errors) == 1
    assert isinstance(errors[0], SubscribedExecutorError)
    assert len(ledger.entries) == 1
    entry = ledger.entries[0]
    assert entry.status == "CANCELLED"
    assert entry.parse_status == "CANCELLED"
    assert entry.stdout == "partial before cancel"
    assert entry.stderr == "cancel stderr"


def test_opencode_run_standalone_invocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import irh.infrastructure.executors.call_ledger as call_ledger

    monkeypatch.setenv("IRH_REAL_EXECUTION", "1")
    ledger = RealCallLedger(max_calls=1, storage_path=tmp_path / "opencode-ledger.json")
    monkeypatch.setattr(call_ledger, "_GLOBAL_CALL_LEDGER", ledger)
    executor = SubscribedAgentExecutor(
        provider="opencode",
        model="opencode/deepseek-v4.1-flash-free",
        timeout_seconds=300,
        isolated_dir=tmp_path / "scratch",
    )
    child_process = MagicMock()
    child_process.returncode = 0
    child_process.communicate.return_value = ("output", "")

    with patch("subprocess.Popen", return_value=child_process) as child:
        executor._invoke_cli("prompt")

    command = child.call_args.args[0]
    assert "run" in command
    assert "--standalone" in command
    assert "--model" in command
    assert "opencode/deepseek-v4.1-flash-free" in command


def test_codex_unknown_reasoning_effort_rejected() -> None:
    with pytest.raises(SubscribedExecutorError, match="Unsupported reasoning effort"):
        SubscribedAgentExecutor(provider="codex", model="gpt-5.6-luna", reasoning_effort="turbo")

    with pytest.raises(SubscribedReviewerError, match="Unsupported reasoning effort"):
        SubscribedReviewer(provider="codex", model="gpt-5.6-sol", reasoning_effort="turbo")


def test_unified_call_ledger_budget_enforcement(tmp_path: Path) -> None:
    ledger = RealCallLedger(max_calls=4, storage_path=tmp_path / "test_ledger.json")
    assert ledger.calls_count == 0
    assert ledger.remaining_calls == 4

    # Acquire 4 allowed calls
    slot1 = ledger.acquire_call_slot("RESEARCH", "codex", "gpt-5.6-sol", bypass_opt_in_check=True)
    slot2 = ledger.acquire_call_slot(
        "BLIND_REVIEW", "opencode", "opencode/deepseek-v4.1-flash-free", bypass_opt_in_check=True
    )
    slot3 = ledger.acquire_call_slot(
        "COMPARE_REVIEW", "opencode", "opencode/deepseek-v4.1-flash-free", bypass_opt_in_check=True
    )
    slot4 = ledger.acquire_call_slot("BASELINE", "codex", "gpt-5.6-sol", bypass_opt_in_check=True)

    assert slot3.phase == "COMPARE_REVIEW"
    assert slot4.phase == "BASELINE"
    assert ledger.calls_count == 4
    assert ledger.remaining_calls == 0

    # 5th call exceeds budget
    with pytest.raises(CallBudgetExceededError, match="External call budget exceeded: limit is 4"):
        ledger.acquire_call_slot("GRADER", "codex", "gpt-5.6-sol", bypass_opt_in_check=True)

    # Complete slots and verify metrics
    ledger.record_completion(slot1.call_id, duration_seconds=1.5, tokens_used=500)
    ledger.record_failure(slot2.call_id, error_message="Simulated timeout", duration_seconds=2.0)

    data = ledger.to_dict()
    assert data["max_calls"] == 4
    assert data["total_calls_made"] == 4
    assert data["entries"][0]["status"] == "COMPLETED"
    assert data["entries"][0]["tokens_used"] == 500
    assert data["entries"][1]["status"] == "FAILED"
    assert data["entries"][1]["error_message"] == "Simulated timeout"
    assert data["entries"][2]["status"] == "RESERVED"


def test_budget_zero_blocks_baseline_without_spawning_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression test (A2): When budget is set to 0, baseline must fail closed with 0 processes launched."""
    from irh.application.baseline_summarizer import VanillaSummarizerBaseline
    from irh.infrastructure.executors.call_ledger import set_real_call_ledger

    monkeypatch.setenv("IRH_REAL_EXECUTION", "1")
    ledger_path = tmp_path / "zero_budget_ledger.json"
    ledger = RealCallLedger(max_calls=0, storage_path=ledger_path)
    set_real_call_ledger(ledger)

    baseline = VanillaSummarizerBaseline(provider="codex", model="gpt-5.6-sol")

    with patch("subprocess.run") as mock_subproc:
        with pytest.raises(
            CallBudgetExceededError, match="External call budget exceeded: limit is 0"
        ):
            baseline._invoke_cli("Summarize this text", case_id="test-case-zero")

        # Must NOT spawn any subprocess!
        mock_subproc.assert_not_called()

    assert ledger.calls_count == 0


def test_ledger_persists_across_restarts_and_processes(tmp_path: Path) -> None:
    """Regression test (A2): Ledger state persists on disk across simulated process restarts."""
    ledger_path = tmp_path / "persistent_ledger.json"

    # Process 1: Acquire 2 calls
    proc1_ledger = RealCallLedger(max_calls=4, storage_path=ledger_path)
    s1 = proc1_ledger.acquire_call_slot(
        "RESEARCH", "codex", "gpt-5.6-sol", bypass_opt_in_check=True
    )
    s2 = proc1_ledger.acquire_call_slot(
        "BLIND_REVIEW", "opencode", "opencode/deepseek-v4.1-flash-free", bypass_opt_in_check=True
    )
    proc1_ledger.record_completion(s1.call_id, duration_seconds=1.2, tokens_used=300)
    proc1_ledger.record_failure(s2.call_id, error_message="Network glitch", duration_seconds=0.5)

    assert proc1_ledger.calls_count == 2
    assert proc1_ledger.remaining_calls == 2

    # Process 2 (simulating restart / new CLI process loading from same storage):
    proc2_ledger = RealCallLedger(max_calls=4, storage_path=ledger_path)
    assert proc2_ledger.calls_count == 2
    assert proc2_ledger.remaining_calls == 2
    assert proc2_ledger.entries[0].call_id == s1.call_id
    assert proc2_ledger.entries[0].status == "COMPLETED"
    assert proc2_ledger.entries[1].status == "FAILED"

    # Process 2 consumes remaining 2 calls
    proc2_ledger.acquire_call_slot("BASELINE", "codex", "gpt-5.6-sol", bypass_opt_in_check=True)
    proc2_ledger.acquire_call_slot(
        "COMPARE_REVIEW", "opencode", "opencode/deepseek-v4.1-flash-free", bypass_opt_in_check=True
    )
    assert proc2_ledger.calls_count == 4
    assert proc2_ledger.remaining_calls == 0

    # 5th call fails even from a newly spawned Process 3
    proc3_ledger = RealCallLedger(max_calls=4, storage_path=ledger_path)
    with pytest.raises(CallBudgetExceededError, match="External call budget exceeded: limit is 4"):
        proc3_ledger.acquire_call_slot("SCORING", "codex", "gpt-5.6-sol", bypass_opt_in_check=True)


def test_call_ledger_can_atomically_require_empty_before_lowering_budget(
    tmp_path: Path,
) -> None:
    ledger_path = tmp_path / "activation-ledger.json"
    ledger = RealCallLedger(max_calls=4, storage_path=ledger_path)

    assert ledger.constrain_max_calls(1, require_empty=True) == 1
    restarted = RealCallLedger(max_calls=4, storage_path=ledger_path)
    assert restarted.max_calls == 1
    assert restarted.remaining_calls == 1
    restarted.acquire_call_slot(
        "RESEARCH", "cline", "cline-free/deepseek-v4.1-flash", bypass_opt_in_check=True
    )

    with pytest.raises(CallBudgetExceededError, match="attempts already exist"):
        restarted.constrain_max_calls(1, require_empty=True)

    persisted = RealCallLedger(max_calls=4, storage_path=ledger_path)
    assert persisted.max_calls == 1
    assert persisted.calls_count == 1


def test_budget_exhaustion_by_research_review_blocks_baseline_and_scoring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression test (A2): Research and review calls exhaust budget, blocking baseline and scoring."""
    from irh.application.baseline_summarizer import VanillaSummarizerBaseline
    from irh.infrastructure.executors.call_ledger import set_real_call_ledger

    monkeypatch.setenv("IRH_REAL_EXECUTION", "1")
    ledger_path = tmp_path / "exhaustion_ledger.json"
    ledger = RealCallLedger(max_calls=2, storage_path=ledger_path)
    set_real_call_ledger(ledger)

    # Call 1: Research
    ledger.acquire_call_slot("RESEARCH", "codex", "gpt-5.6-sol")
    # Call 2: Review
    ledger.acquire_call_slot("BLIND_REVIEW", "opencode", "opencode/deepseek-v4.1-flash-free")

    # Baseline attempt must be blocked before subprocess
    baseline = VanillaSummarizerBaseline(provider="codex", model="gpt-5.6-sol")
    with patch("subprocess.run") as mock_subproc:
        with pytest.raises(
            CallBudgetExceededError, match="External call budget exceeded: limit is 2"
        ):
            baseline._invoke_cli("Attempt baseline after budget exhausted")
        mock_subproc.assert_not_called()


def test_failed_calls_count_towards_budget(tmp_path: Path) -> None:
    """Regression test (A2): Failed or timed-out calls still consume call quota (no reset/refund)."""
    ledger_path = tmp_path / "failure_count_ledger.json"
    ledger = RealCallLedger(max_calls=2, storage_path=ledger_path)

    slot = ledger.acquire_call_slot("RESEARCH", "codex", "gpt-5.6-sol", bypass_opt_in_check=True)
    ledger.record_failure(slot.call_id, error_message="Execution timeout", duration_seconds=120.0)

    assert ledger.calls_count == 1
    assert ledger.remaining_calls == 1

    slot2 = ledger.acquire_call_slot("BASELINE", "codex", "gpt-5.6-sol", bypass_opt_in_check=True)
    ledger.record_completion(slot2.call_id, duration_seconds=2.0)

    assert ledger.calls_count == 2
    assert ledger.remaining_calls == 0

    with pytest.raises(CallBudgetExceededError):
        ledger.acquire_call_slot("REVIEW", "codex", "gpt-5.6-sol", bypass_opt_in_check=True)


# ---------------------------------------------------------------------------
# B2 — Cross-process concurrent budget enforcement (Section 30)
# ---------------------------------------------------------------------------


def test_multiprocess_concurrent_budget_enforcement_atomic(tmp_path: Path) -> None:
    """Regression test (B2): With budget=1, exactly one of two concurrent processes succeeds."""
    import multiprocessing as mp
    from typing import Any

    ledger_path = tmp_path / "concurrent_ledger.json"

    def worker(
        path: Path,
        barrier: Any,
        queue: Any,
    ) -> None:
        ledger = RealCallLedger(max_calls=1, storage_path=path)
        # sync, then wait for both workers before trying to acquire
        barrier.wait(timeout=10)
        try:
            slot = ledger.acquire_call_slot("RESEARCH", "codex", "test", bypass_opt_in_check=True)
            queue.put({"reserved": True, "call_id": slot.call_id})
        except CallBudgetExceededError:
            queue.put({"reserved": False, "error": "budget_exceeded"})
        except Exception as e:
            queue.put({"reserved": False, "error": str(e)})

    ctx = mp.get_context("fork")
    barrier = ctx.Barrier(2)
    queue: Any = ctx.Queue()

    procs = [ctx.Process(target=worker, args=(ledger_path, barrier, queue)) for _ in range(2)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(timeout=15)

    results = [queue.get(timeout=5) for _ in range(2)]
    successes = [r for r in results if r.get("reserved")]
    failures = [r for r in results if not r.get("reserved")]

    # Exactly 1 succeeds, exactly 1 fails
    assert len(successes) == 1, f"Expected exactly 1 success, got {len(successes)}: {results}"
    assert len(failures) == 1, f"Expected exactly 1 failure, got {len(failures)}: {results}"

    # Persistent ledger must contain exactly 1 entry (no duplicates, no drops)
    import json

    data = json.loads(ledger_path.read_text(encoding="utf-8"))
    assert len(data["entries"]) == 1, f"Expected 1 persisted entry, got {len(data['entries'])}"


# ---------------------------------------------------------------------------
# B3 — Corrupted ledger fail-closed and workspace binding (Section 30)
# ---------------------------------------------------------------------------


def test_corrupted_ledger_fails_closed_and_preserves_file(tmp_path: Path) -> None:
    """Regression test (B3): Corrupted JSON raises CorruptedCallLedgerError and does not overwrite."""
    from irh.infrastructure.executors.call_ledger import CorruptedCallLedgerError

    corrupt_path = tmp_path / "corrupt_ledger.json"
    corrupt_content = "{broken"
    corrupt_path.write_text(corrupt_content, encoding="utf-8")

    with pytest.raises(CorruptedCallLedgerError, match="invalid JSON"):
        RealCallLedger(max_calls=1, storage_path=corrupt_path)

    # Corrupt file must NOT be overwritten
    assert corrupt_path.read_text(encoding="utf-8") == corrupt_content


def test_corrupted_ledger_blocks_slot_acquisition(tmp_path: Path) -> None:
    """Regression test (B3): Attempting acquire on a ledger with corrupted storage raises error."""
    from irh.infrastructure.executors.call_ledger import CorruptedCallLedgerError

    ledger_path = tmp_path / "slot_corrupt.json"
    # Create a valid ledger first
    ledger = RealCallLedger(max_calls=5, storage_path=ledger_path)
    ledger.acquire_call_slot("RESEARCH", "codex", "test", bypass_opt_in_check=True)
    assert ledger.calls_count == 1

    # Now corrupt the file externally
    ledger_path.write_text("{broken", encoding="utf-8")

    # New instance loading corrupt file must fail
    with pytest.raises(CorruptedCallLedgerError):
        RealCallLedger(max_calls=5, storage_path=ledger_path)

    # Original corrupt content preserved
    assert ledger_path.read_text(encoding="utf-8") == "{broken"


def test_ledger_path_binds_to_workspace(tmp_path: Path) -> None:
    """Regression test (B3): Ledger resolves to workspace/.irh_call_ledger.json when workspace given."""
    from irh.infrastructure.executors.call_ledger import resolve_ledger_storage_path

    ws = tmp_path / "my_workspace"
    ws.mkdir()
    resolved = resolve_ledger_storage_path(workspace_path=ws)
    assert resolved is not None
    assert resolved == (ws / ".irh_call_ledger.json").resolve()


def test_ledger_workspace_binding_overrides_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression test (B3): workspace_path takes precedence over cwd for ledger path."""
    from irh.infrastructure.executors.call_ledger import resolve_ledger_storage_path

    ws = tmp_path / "workspace"
    ws.mkdir()
    other_cwd = tmp_path / "other_dir"
    other_cwd.mkdir()
    monkeypatch.chdir(other_cwd)

    resolved = resolve_ledger_storage_path(workspace_path=ws)
    assert resolved is not None
    assert str(ws) in str(resolved)
    assert str(other_cwd) not in str(resolved)


def test_global_ledger_switch_to_empty_workspace_does_not_inherit_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Switching the singleton to an empty workspace starts with its own budget and entries."""
    workspace_a = tmp_path / "workspace-a"
    workspace_b = tmp_path / "workspace-b"
    ledger_a = RealCallLedger(max_calls=2, workspace_path=workspace_a)
    slot_a = ledger_a.acquire_call_slot(
        "RESEARCH", "codex", "gpt-5.6-sol", bypass_opt_in_check=True
    )
    monkeypatch.setattr(call_ledger, "_GLOBAL_CALL_LEDGER", ledger_a)

    ledger_b = call_ledger.get_real_call_ledger(workspace_path=workspace_b, max_calls=3)

    assert ledger_b is not ledger_a
    assert ledger_b.storage_path == (workspace_b / ".irh_call_ledger.json").resolve()
    assert ledger_b.calls_count == 0
    assert ledger_b.remaining_calls == 3
    assert ledger_b.storage_path is not None
    assert not ledger_b.storage_path.is_file()

    slot_b = ledger_b.acquire_call_slot("BASELINE", "cline", "test-model", bypass_opt_in_check=True)
    assert slot_b.call_id != slot_a.call_id
    assert ledger_b.calls_count == 1

    ledger_a_again = call_ledger.get_real_call_ledger(workspace_path=workspace_a)
    assert ledger_a_again.calls_count == 1
    assert ledger_a_again.remaining_calls == 1
    assert ledger_a_again.entries[0].call_id == slot_a.call_id


def test_global_ledger_switch_to_existing_workspace_preserves_only_target_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An existing target ledger is loaded independently and later writes stay isolated."""
    workspace_a = tmp_path / "workspace-a"
    workspace_b = tmp_path / "workspace-b"
    ledger_a = RealCallLedger(max_calls=2, workspace_path=workspace_a)
    slot_a = ledger_a.acquire_call_slot(
        "RESEARCH", "codex", "gpt-5.6-sol", bypass_opt_in_check=True
    )
    ledger_b_seed = RealCallLedger(max_calls=4, workspace_path=workspace_b)
    slot_b_seed = ledger_b_seed.acquire_call_slot(
        "BLIND_REVIEW", "cline", "test-model", bypass_opt_in_check=True
    )
    monkeypatch.setattr(call_ledger, "_GLOBAL_CALL_LEDGER", ledger_a)

    ledger_b = call_ledger.get_real_call_ledger(workspace_path=workspace_b)

    assert ledger_b is not ledger_a
    assert ledger_b.max_calls == 4
    assert ledger_b.calls_count == 1
    assert ledger_b.entries[0].call_id == slot_b_seed.call_id

    slot_b_new = ledger_b.acquire_call_slot(
        "COMPARE_REVIEW", "cline", "test-model", bypass_opt_in_check=True
    )
    assert slot_b_new.call_id != slot_a.call_id

    ledger_a_again = call_ledger.get_real_call_ledger(workspace_path=workspace_a)
    assert ledger_a_again.calls_count == 1
    assert ledger_a_again.max_calls == 2
    assert [entry.call_id for entry in ledger_a_again.entries] == [slot_a.call_id]

    persisted_b = RealCallLedger(workspace_path=workspace_b)
    assert [entry.call_id for entry in persisted_b.entries] == [
        slot_b_seed.call_id,
        slot_b_new.call_id,
    ]


@pytest.mark.parametrize(
    "damage",
    ["missing_entries", "missing_field", "wrong_type", "version", "count", "duplicate", "status"],
)
def test_schema_corruption_blocks_existing_and_new_ledger(
    tmp_path: Path, damage: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    from irh.infrastructure.executors.call_ledger import (
        CorruptedCallLedgerError,
        set_real_call_ledger,
    )

    path = tmp_path / "ledger.json"
    ledger = RealCallLedger(max_calls=4, storage_path=path)
    ledger.acquire_call_slot("RESEARCH", "codex", "test", bypass_opt_in_check=True)
    data = json.loads(path.read_text())
    if damage == "missing_entries":
        del data["entries"]
    elif damage == "missing_field":
        del data["entries"][0]["provider"]
    elif damage == "wrong_type":
        data["max_calls"] = True
    elif damage == "version":
        data["version"] = 99
    elif damage == "count":
        data["total_calls_made"] = 0
    elif damage == "duplicate":
        data["entries"].append(data["entries"][0].copy())
        data["total_calls_made"] = 2
    else:
        data["entries"][0]["status"] = "APPROVED"
    raw = json.dumps(data)
    path.write_text(raw)
    with pytest.raises(CorruptedCallLedgerError):
        RealCallLedger(storage_path=path)
    with pytest.raises(CorruptedCallLedgerError):
        ledger.acquire_call_slot("RESEARCH", "codex", "test", bypass_opt_in_check=True)
    assert len(ledger.entries) == 1
    set_real_call_ledger(ledger)
    monkeypatch.setenv("IRH_REAL_EXECUTION", "1")
    with patch("subprocess.run") as child:
        with pytest.raises(CorruptedCallLedgerError):
            SubscribedAgentExecutor(provider="codex")._invoke_cli("test")
        child.assert_not_called()
    assert path.read_text() == raw


# ---------------------------------------------------------------------------
# C2 — Raw-content schema corruption: files not derived from valid ledger (Section 31)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "label,content",
    [
        ("empty_object", "{}"),
        (
            "missing_entries_with_count",
            '{"version":1,"max_calls":1,"total_calls_made":1}',
        ),
        ("array_root", "[]"),
        ("null_root", "null"),
        ("negative_max", '{"version":1,"max_calls":-1,"total_calls_made":0,"entries":[]}'),
        (
            "extra_field",
            '{"version":1,"max_calls":1,"total_calls_made":0,"entries":[],"junk":true}',
        ),
    ],
)
def test_raw_schema_corruption_blocks_ledger_creation(
    tmp_path: Path, label: str, content: str
) -> None:
    """Regression test (C2): Various structurally valid JSON that is NOT a valid ledger."""
    from irh.infrastructure.executors.call_ledger import CorruptedCallLedgerError

    path = tmp_path / f"raw_{label}.json"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(CorruptedCallLedgerError):
        RealCallLedger(max_calls=1, storage_path=path)
    # Original file byte-for-byte preserved
    assert path.read_text(encoding="utf-8") == content
