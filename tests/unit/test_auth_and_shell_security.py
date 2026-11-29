"""Unit tests for relay symlink security, shell history redaction/permissions, CLI auth input, and API URL validation."""

from __future__ import annotations

import fcntl
import getpass
import hashlib
import io
import json
import os
import pty
import re
import select
import stat
import subprocess
import sys
import termios
import time
from pathlib import Path

import pytest
from rich.console import Console
from typer.testing import CliRunner

from irh.application.auth_manager import (
    configure_api_endpoint,
    resolve_http_endpoint_config,
)
from irh.application.planner import ContractPlanner
from irh.application.relay import RelayError, export_research_relay, import_research_relay
from irh.application.shell.session import InteractiveShellSession
from irh.application.workspace import init_workspace
from irh.cli.main import app
from irh.contracts.research import QuestionType
from irh.domain.common import WorkspaceMode


def test_relay_import_rejects_symlink_escape(tmp_path: Path) -> None:
    ws_path = tmp_path / "relay_ws"
    init_workspace(ws_path, mode=WorkspaceMode.OFFLINE)

    planner = ContractPlanner(ws_path)
    contract = planner.plan_contract(question="Q?", question_type=QuestionType.FACTUAL)

    export_dir = tmp_path / "export_pkg"
    export_research_relay(ws_path, contract.contract_id, export_dir)

    outside_file = tmp_path / "secret.txt"
    outside_file.write_text("SECRET", encoding="utf-8")
    outside_hash = hashlib.sha256(b"SECRET").hexdigest()

    # Replace instructions.md with a symlink pointing outside export_dir and update manifest hash
    inst_path = export_dir / "instructions.md"
    inst_path.unlink()
    inst_path.symlink_to(outside_file)

    manifest_path = export_dir / "exchange-manifest.json"
    manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
    for ef in manifest_data["files"]:
        if ef["path"] == "instructions.md":
            ef["sha256"] = outside_hash
            ef["byte_size"] = 6
    manifest_path.write_text(json.dumps(manifest_data), encoding="utf-8")

    (export_dir / "result.json").write_text(json.dumps({"dummy": 1}), encoding="utf-8")

    with pytest.raises(RelayError, match="Symlink"):
        import_research_relay(ws_path, export_dir)


def test_relay_import_rejects_symlink_result_json(tmp_path: Path) -> None:
    ws_path = tmp_path / "relay_ws_res"
    init_workspace(ws_path, mode=WorkspaceMode.OFFLINE)

    planner = ContractPlanner(ws_path)
    contract = planner.plan_contract(question="Q?", question_type=QuestionType.FACTUAL)

    export_dir = tmp_path / "export_pkg_res"
    export_research_relay(ws_path, contract.contract_id, export_dir)

    outside_result = tmp_path / "outside_result.json"
    outside_result.write_text("{}", encoding="utf-8")
    (export_dir / "result.json").symlink_to(outside_result)

    with pytest.raises(RelayError, match="Symlink"):
        import_research_relay(ws_path, export_dir)


def test_shell_history_redacts_secrets_respects_xdg_and_0600_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    xdg_dir = tmp_path / "xdg_cfg"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_dir))
    monkeypatch.delenv("IRH_HISTORY_PATH", raising=False)

    session = InteractiveShellSession()
    expected_path = xdg_dir / "irh" / "history.txt"
    assert session.history_path == expected_path

    session.record_history("/auth key sk-proj-secret1234567890 https://api.openai.com/v1")
    session.record_history("/auth key openrouter sk-or-v1-secret9876543210")
    session.record_history('/auth key openrouter "sk-or-v1-unclosed1234')
    session.record_history("/auth key opencode oc_sk_zenlive1234567890")
    session.record_history("/auth set-key my-raw-api-token")
    session.record_history("/auth set-key cline cl_pass_token_xyz999")
    session.record_history(
        "/cli --workspace /tmp/ws auth set-key --model gpt-4o sk-ant-abcdef123456"
    )
    session.record_history("/cli auth set-key --provider opencode oc_sk_cliarg12345678")
    session.record_history('/auth key "sk-proj-unclosed123456')
    session.record_history('/auth key opencode "oc_sk_unclosed999999')
    session.record_history("What is the HBM4 supply outlook?")

    mode = stat.S_IMODE(expected_path.stat().st_mode)
    assert mode == 0o600

    saved = expected_path.read_text(encoding="utf-8")
    assert "sk-proj-secret1234567890" not in saved
    assert "sk-or-v1-secret9876543210" not in saved
    assert "sk-or-v1-unclosed1234" not in saved
    assert "oc_sk_zenlive1234567890" not in saved
    assert "my-raw-api-token" not in saved
    assert "cl_pass_token_xyz999" not in saved
    assert "sk-ant-abcdef123456" not in saved
    assert "oc_sk_cliarg12345678" not in saved
    assert "sk-proj-unclosed123456" not in saved
    assert "oc_sk_unclosed999999" not in saved
    assert "/auth key openrouter '***REDACTED***'" in saved
    assert "/auth key opencode '***REDACTED***'" in saved
    assert "***REDACTED***" in saved
    assert "https://api.openai.com/v1" in saved
    assert "What is the HBM4 supply outlook?" in saved


def test_cli_auth_multi_provider_set_key_and_logout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cred_file = tmp_path / "multi_creds.json"
    monkeypatch.setenv("IRH_CREDENTIALS_PATH", str(cred_file))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))

    runner = CliRunner()
    for prov, key, expected_url in (
        ("opencode", "oc_sk_secret_zen_1234", "https://opencode.ai/zen/v1"),
        ("cline", "cl_secret_pass_5678", "https://api.cline.bot/api/v1"),
        ("codex", "sk-codex-secret-9012", "https://api.openai.com/v1"),
        ("openrouter", "sk-or-v1-secret-or-4321", "https://openrouter.ai/api/v1"),
    ):
        res = runner.invoke(
            app,
            ["auth", "set-key", "--provider", prov, "--stdin", "--json"],
            input=f"{key}\n",
        )
        assert res.exit_code == 0, res.output
        payload = json.loads(res.stdout)
        assert payload["status"] == "configured"
        assert payload["provider"] == prov
        assert payload["base_url"] == expected_url
        assert key not in res.stdout
        ep = resolve_http_endpoint_config(prov)
        assert ep.api_key == key
        assert ep.base_url == expected_url

    res_logout = runner.invoke(app, ["auth", "logout", "opencode", "--json"])
    assert res_logout.exit_code == 0
    assert json.loads(res_logout.stdout) == {"status": "removed", "provider": "opencode"}
    assert resolve_http_endpoint_config("opencode").api_key is None
    assert resolve_http_endpoint_config("cline").api_key == "cl_secret_pass_5678"


def test_auth_set_key_stdin_in_tty_uses_hidden_prompt_and_shell_provider_only_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cred_file = tmp_path / "tty_creds.json"
    monkeypatch.setenv("IRH_CREDENTIALS_PATH", str(cred_file))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))

    # 1. Real PTY + '--stdin': prompts immediately, accepts Enter without needing Ctrl+D EOF, and exits 0.
    master, slave = pty.openpty()

    def _attach_ctty() -> None:
        os.setsid()
        fcntl.ioctl(slave, termios.TIOCSCTTY, 0)

    env = os.environ.copy()
    env["IRH_CREDENTIALS_PATH"] = str(cred_file)
    env["XDG_CONFIG_HOME"] = str(tmp_path / "xdg")
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "irh.cli.main",
            "auth",
            "set-key",
            "--provider",
            "opencode",
            "--stdin",
        ],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        env=env,
        preexec_fn=_attach_ctty,
        close_fds=True,
    )
    os.close(slave)

    buf = bytearray()
    sent = False
    deadline = time.monotonic() + 8.0
    try:
        while time.monotonic() < deadline:
            r, _, _ = select.select([master], [], [], 0.2)
            if master in r:
                try:
                    chunk = os.read(master, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                buf.extend(chunk)
                if not sent and b"API key for" in buf:
                    os.write(master, b"oc_sk_tty_prompt_9876\n")
                    sent = True
            if proc.poll() is not None and not r:
                break
        rc = proc.wait(timeout=3.0)
    finally:
        os.close(master)

    out = buf.decode("utf-8", errors="replace")
    plain_out = " ".join(re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", out).split())
    assert rc == 0, out
    assert sent is True, out
    assert "Configured 'opencode' endpoint" in plain_out
    assert resolve_http_endpoint_config("opencode").api_key == "oc_sk_tty_prompt_9876"

    # 2. Interactive /auth key cline (without inline key): prompts in TTY, prints usage in non-TTY
    class _FakeTtyStdin:
        def isatty(self) -> bool:
            return True

    prompts: list[str] = []

    def _fake_getpass(prompt_text: str = "") -> str:
        prompts.append(prompt_text)
        return "cl_sk_tty_prompt_5555"

    monkeypatch.setattr(sys, "stdin", _FakeTtyStdin())
    monkeypatch.setattr(getpass, "getpass", _fake_getpass)
    out_buf = io.StringIO()
    sess = InteractiveShellSession(console=Console(file=out_buf, force_terminal=False, width=120))
    sess.handle_line("/auth key cline")
    assert prompts == ["API key for 'cline': "]
    assert "Configured 'cline' endpoint" in out_buf.getvalue()
    assert resolve_http_endpoint_config("cline").api_key == "cl_sk_tty_prompt_5555"

    class _FakePipeStdin:
        def isatty(self) -> bool:
            return False

    monkeypatch.setattr(sys, "stdin", _FakePipeStdin())
    out_buf.truncate(0)
    out_buf.seek(0)
    sess.handle_line("/auth key codex")
    assert "Usage: /auth key" in out_buf.getvalue()
    assert resolve_http_endpoint_config("api").api_key is None
    assert resolve_http_endpoint_config("codex").api_key is None


def test_cli_auth_set_key_stdin_and_positional_warning_with_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cred_file = tmp_path / "creds.json"
    monkeypatch.setenv("IRH_CREDENTIALS_PATH", str(cred_file))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))

    runner = CliRunner()

    # 1. --stdin --json works cleanly without exposing key in args
    res_stdin = runner.invoke(
        app,
        [
            "auth",
            "set-key",
            "--stdin",
            "--base-url",
            "https://api.deepseek.com/v1",
            "--model",
            "deepseek-chat",
            "--json",
        ],
        input="sk-stdin-secret-9999\n",
    )
    assert res_stdin.exit_code == 0, res_stdin.output
    payload_stdin = json.loads(res_stdin.stdout)
    assert payload_stdin["status"] == "configured"
    assert payload_stdin["base_url"] == "https://api.deepseek.com/v1"
    assert payload_stdin["masked_key"] == "sk-s****9999"

    # 2. Positional api_key emits warning to stderr without polluting stdout JSON
    res_pos = runner.invoke(
        app,
        [
            "auth",
            "set-key",
            "sk-positional-1234",
            "--base-url",
            "https://api.openai.com/v1",
            "--json",
        ],
    )
    assert res_pos.exit_code == 0, res_pos.output
    payload_pos = json.loads(res_pos.stdout)
    assert payload_pos["status"] == "configured"
    assert payload_pos["masked_key"] == "sk-p****1234"
    assert "Warning:" in res_pos.stderr

    # 3. Empty --stdin fails cleanly
    res_empty = runner.invoke(app, ["auth", "set-key", "--stdin", "--json"], input="   \n")
    assert res_empty.exit_code != 0


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://api.example.com/v1",
        "http://169.254.169.254/latest",
        "https://10.0.0.1/v1",
        "https://172.16.0.5/v1",
        "https://192.168.1.10/v1",
        "https://100.64.0.1/v1",
        "http://[::ffff:127.0.0.1]/v1",
        "https://user:pass@api.deepseek.com/v1",
        "ftp://api.deepseek.com/v1",
        "",
    ],
)
def test_api_base_url_validation_rejects_unsafe_urls(
    bad_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cred_file = tmp_path / "creds.json"
    monkeypatch.setenv("IRH_CREDENTIALS_PATH", str(cred_file))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))

    with pytest.raises(ValueError):
        configure_api_endpoint("sk-test-12345678", base_url=bad_url)

    # Also enforce on resolve_http_endpoint_config("api") via env var
    if bad_url:
        monkeypatch.setenv("IRH_API_BASE_URL", bad_url)
        with pytest.raises(ValueError):
            resolve_http_endpoint_config("api")


@pytest.mark.parametrize(
    "good_url",
    [
        "https://api.deepseek.com/v1",
        "http://127.0.0.1:8080/v1",
        "http://localhost:8080/v1",
        "http://[::1]:8080/v1",
    ],
)
def test_api_base_url_validation_allows_https_and_loopback(
    good_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cred_file = tmp_path / "creds.json"
    monkeypatch.setenv("IRH_CREDENTIALS_PATH", str(cred_file))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))

    cred = configure_api_endpoint("sk-test-12345678", base_url=good_url)
    assert cred.base_url == good_url.rstrip("/")

    resolved = resolve_http_endpoint_config("api")
    assert resolved.base_url == good_url.rstrip("/")
