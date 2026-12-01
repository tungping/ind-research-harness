"""Integration tests for IRH v0.5 Interactive Agent REPL TUI (Style A: 'irh shell' / 'irh chat')."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from rich.console import Console
from typer.testing import CliRunner

from irh import __version__
from irh.application.demo import run_multi_day_demo
from irh.application.interactive_shell import run_interactive_shell
from irh.cli.main import app
from irh.contracts.canonical import ClaimType, ConfidenceLevel, LinkRelation
from irh.contracts.result import (
    Citation,
    Completeness,
    ProposedClaim,
    ProposedEvidence,
    ProposedLink,
    ResultPackage,
)

runner = CliRunner()


def _setup_live_models_home(home: Path) -> None:
    """Create local CLI config/cache files under temp HOME for deterministic live model discovery."""
    codex_dir = home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    (codex_dir / "models_cache.json").write_text(
        json.dumps(
            {
                "models": [
                    {
                        "slug": "gpt-5.6-sol",
                        "visibility": "list",
                        "supported_reasoning_levels": [
                            {"effort": "low"},
                            {"effort": "medium"},
                            {"effort": "high"},
                            {"effort": "xhigh"},
                        ],
                    },
                    {
                        "slug": "gpt-5.6-luna",
                        "visibility": "list",
                        "supported_reasoning_levels": [
                            {"effort": "low"},
                            {"effort": "high"},
                        ],
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    op_cfg = home / ".config" / "opencode" / "opencode.jsonc"
    op_cfg.parent.mkdir(parents=True, exist_ok=True)
    op_cfg.write_text(
        json.dumps(
            {
                "provider": {
                    "opencode": {
                        "models": {
                            "deepseek-v4.1-flash-free": {},
                            "glm-5.3-flash-free": {},
                            "claude-sonnet-4": {},
                        }
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    cline_models = home / ".cline" / "data" / "settings" / "models.json"
    cline_models.parent.mkdir(parents=True, exist_ok=True)
    cline_models.write_text(
        json.dumps(
            {
                "providers": {
                    "cline": {
                        "models": {
                            "cline-free/deepseek-v4.1-flash": {
                                "capabilities": ["reasoning"],
                                "cost": {"input": 0, "output": 0},
                            },
                            "z-ai/glm-5.3-flash": {
                                "capabilities": [],
                                "cost": {"input": 0.1, "output": 0.2},
                            },
                        }
                    }
                }
            }
        ),
        encoding="utf-8",
    )


def _mock_live_remote_catalogs(monkeypatch: pytest.MonkeyPatch) -> None:
    import irh.infrastructure.executors.capabilities as capabilities_mod

    capabilities_mod.reset_live_catalog_caches()

    def _fake_get(url: str, **_kwargs: object) -> object:
        if "opencode.ai" in url:
            return {
                "object": "list",
                "data": [
                    {
                        "id": "big-pickle",
                        "recommended_api": "chat-completions",
                        "cost": {"text": {"input": {"price": 0}, "output": {"price": 0}}},
                        "capabilities": {"reasoning": {"supported": False}},
                    },
                    {
                        "id": "deepseek-v4.1-flash-free",
                        "recommended_api": "chat-completions",
                        "cost": {"text": {"input": {"price": 0}, "output": {"price": 0}}},
                        "capabilities": {"reasoning": {"supported": False}},
                    },
                    {
                        "id": "glm-5.3-flash-free",
                        "recommended_api": "chat-completions",
                        "cost": {"text": {"input": {"price": 0}, "output": {"price": 0}}},
                        "capabilities": {"reasoning": {"supported": False}},
                    },
                    {
                        "id": "deepseek-v4-pro",
                        "recommended_api": "chat-completions",
                        "cost": {"text": {"input": {"price": 1.25}, "output": {"price": 5.0}}},
                        "capabilities": {
                            "reasoning": {"supported": True, "effort": ["low", "high"]}
                        },
                    },
                ],
            }
        if "recommended-models" in url:
            return {
                "free": [{"id": "cline-free/deepseek-v4.1-flash"}],
                "clinePass": [{"id": "cline-pass/glm-5.3"}],
                "recommended": [],
                "clineCloud": [],
            }
        raise RuntimeError(f"Unexpected remote URL in test: {url}")

    monkeypatch.setattr(capabilities_mod, "_http_get_json", _fake_get)


def test_interactive_shell_slash_commands_on_demo_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "fake_home"
    _setup_live_models_home(fake_home)
    monkeypatch.setenv("HOME", str(fake_home))
    _mock_live_remote_catalogs(monkeypatch)

    user_cfg_file = tmp_path / "user_config" / "config.json"
    cred_file = tmp_path / "user_config" / "credentials.json"
    monkeypatch.setenv("IRH_CLI_CONFIG_PATH", str(user_cfg_file))
    monkeypatch.setenv("IRH_CREDENTIALS_PATH", str(cred_file))
    demo_ws = tmp_path / "demo_ws"
    run_multi_day_demo(out_dir=demo_ws)

    # Sorted free models under _mock_live_remote_catalogs:
    # 1: cline:cline-free/deepseek-v4.1-flash
    # 2: opencode:big-pickle
    # 3: opencode:deepseek-v4.1-flash-free
    # 4: opencode:glm-5.3-flash-free
    commands = [
        "/help",
        "/status",
        "/state",
        "/explain ths-hbm-lead",
        "/diff 3 4",
        "/materials",
        "/materials HBM3e",
        "/graph",
        "/history ths-hbm-lead",
        "/runs",
        "/forecast list",
        "/forecast resolved",
        "/failure list",
        "/calibration",
        "/source list",
        "/model",
        "/model executor 3",
        "/model reviewer opencode:glm-5.3-flash-free",
        "/auth status",
        "/auth key sk-secret9876543210 https://api.deepseek.com/v1 deepseek-chat executor",
        "/auth key opencode oc_sk_zenshell12345678",
        "/auth ollama qwen2.5:14b http://127.0.0.1:11434/v1 reviewer",
        "/auth status",
        "/auth logout opencode",
        "/live on 10",
        "/budget",
        "/live off",
        "/live on 8",
        "/export",
        "/ui html",
        "/quit",
    ]
    script_input = "\n".join(commands) + "\n"
    out_buf = io.StringIO()
    test_console = Console(file=out_buf, force_terminal=False, width=120)

    exit_code = run_interactive_shell(
        workspace_path=demo_ws,
        stdin_stream=io.StringIO(script_input),
        console=test_console,
    )
    assert exit_code == 0
    rendered = out_buf.getvalue()

    assert f"IRH v{__version__} · 交互式行业研究终端" in rendered
    banner_part = rendered.split("IRH Interactive TUI Slash Commands", 1)[0]
    assert "Executor:" not in banner_part
    assert "IRH Interactive TUI Slash Commands" in rendered
    assert "Workspace Status: demo_ws (State v4)" in rendered
    assert "Canonical State v4" in rendered
    assert "Epistemic Provenance: ths-hbm-lead" in rendered
    assert "State Diff v3 -> v4:" in rendered
    assert "Saved Source Snapshots" in rendered
    assert "Industry Knowledge Graph" in rendered
    assert "Revision History: ths-hbm-lead" in rendered
    assert "Workspace Research Runs" in rendered
    assert "v0.4 WP1 Forecast Ledger" in rendered
    assert "v0.4 WP3 Failure Attribution Ledger" in rendered
    assert "v0.4 WP4 Calibration & Mature-Sample Gate Overview" in rendered
    assert "Numbered Model Selector Catalog" in rendered
    assert "Updated executor -> opencode:deepseek-v4.1-flash-free" in rendered
    assert "Configured 'api' endpoint" in rendered
    assert "Configured 'opencode' endpoint" in rendered
    assert "oc_s****5678" in rendered
    assert "oc_sk_zenshell12345678" not in rendered
    assert "Removed stored credentials for 'opencode'" in rendered
    assert "sk-s****3210" in rendered
    assert "sk-secret9876543210" not in rendered
    assert "Configured local 'ollama' endpoint" in rendered
    assert cred_file.is_file()
    assert (cred_file.stat().st_mode & 0o777) == 0o600
    assert "Enabled LIVE provider execution" in rendered
    assert "RealCallLedger Quota:" in rendered
    assert "Disabled LIVE provider execution" in rendered
    assert os.environ.get("IRH_REAL_EXECUTION") is None
    assert "Exported Markdown Research Briefing" in rendered
    assert (demo_ws.parent / "demo_ws_briefing.md").is_file()
    assert (demo_ws.parent / "irh_workspace_report.html").is_file()


def test_cli_shell_init_add_and_ask_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    user_cfg_file = tmp_path / "user_config" / "config.json"
    monkeypatch.setenv("IRH_CLI_CONFIG_PATH", str(user_cfg_file))

    ws_dir = tmp_path / "interactive_ws"
    note_file = tmp_path / "cowos_note.md"
    quote = "TSMC CoWoS-L capacity reaches 75,000 wafers per month by Q4 2026."
    note_file.write_text(f"# CoWoS Capacity Note\n\n{quote}\n", encoding="utf-8")

    # Step 1: Use interactive session to /init a fixture workspace and /add the note
    step1_input = f"/init {ws_dir} fixture\n/add {note_file}\n/status\n/quit\n"
    res1 = runner.invoke(app, ["shell"], input=step1_input)
    assert res1.exit_code == 0, res1.output
    assert "Initialized and switched to workspace" in res1.output
    assert "Added 1/1 material(s)" in res1.output

    # Retrieve snapshot_id and source_id to build a matching deterministic fixture package
    res_mat = runner.invoke(app, ["--workspace", str(ws_dir), "material", "list", "--json"])
    assert res_mat.exit_code == 0
    first_snap = json.loads(res_mat.stdout)["items"][0]
    snap_id = first_snap["snapshot_id"]
    source_id = first_snap["source_id"]

    ev_id = "ev-cowos-cap-01"
    clm_id = "clm-cowos-cap-01"
    q_hash = hashlib.sha256(quote.encode("utf-8")).hexdigest()
    pkg = ResultPackage(
        run_id="run-template",
        contract_id="contract-template",
        contract_hash="0" * 64,
        executor_id="fixture-executor-shell",
        completeness=Completeness.COMPLETE,
        simulated=True,
        requirement_manifest={"REQ-FACTUAL-01": "MET", "REQ-FACTUAL-02": "MET"},
        proposed_evidence=[
            ProposedEvidence(
                evidence_id=ev_id,
                claim_id=clm_id,
                snapshot_id=snap_id,
                locator="sec:cowos",
                quote=quote,
                quote_hash=q_hash,
            )
        ],
        proposed_claims=[
            ProposedClaim(
                claim_id=clm_id,
                title="CoWoS-L Monthly Capacity",
                statement="TSMC CoWoS-L capacity reaches 75,000 wafers per month by Q4 2026.",
                claim_type=ClaimType.FACT,
                confidence=ConfidenceLevel.MEDIUM,
                citations=[
                    Citation(
                        source_id=source_id,
                        snapshot_id=snap_id,
                        locator="sec:cowos",
                        text_hash=q_hash,
                        quote=quote,
                    )
                ],
            )
        ],
        proposed_theses=[],
        proposed_links=[
            ProposedLink(
                source_id=clm_id,
                target_id=ev_id,
                relation=LinkRelation.SUPPORTS,
            )
        ],
    )
    fixture_pkg_path = tmp_path / "shell_pkg.json"
    fixture_pkg_path.write_text(pkg.canonical_json(), encoding="utf-8")

    review_fixture_path = tmp_path / "shell_rev.json"
    review_fixture_path.write_text(
        json.dumps(
            {
                "verdict": "APPROVE",
                "items": [
                    {
                        "target_id": clm_id,
                        "verdict": "APPROVE",
                        "rule_id": "QA-REV-03",
                        "reason": "Verbatim quote verified.",
                        "citations": [quote],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    # Step 2: Run /ask inside 'irh chat' and verify State advances from v0 -> v1
    step2_input = (
        f'/ask "What is TSMC CoWoS-L capacity in Q4 2026?" '
        f"--fixture {fixture_pkg_path} --review-fixture {review_fixture_path}\n"
        f"/explain {clm_id}\n"
        f"/retract {clm_id} Superseded by Q1 2027 guidance\n"
        f"/quit\n"
    )
    res2 = runner.invoke(app, ["--workspace", str(ws_dir), "chat"], input=step2_input)
    assert res2.exit_code == 0, res2.output
    assert "State v0 -> v1" in res2.output
    assert f"Epistemic Provenance: {clm_id}" in res2.output
    assert f"Retracted '{clm_id}'" in res2.output
    # Step 3: Test 'irh add https://...' URL ingestion and 'irh export' CLI command

    import httpx

    from irh.infrastructure.retrieval.http import FixtureDnsResolver

    def _fake_stream(
        self: object, method: str, url: str, **kwargs: object
    ) -> contextlib.AbstractContextManager[httpx.Response]:
        @contextlib.contextmanager
        def _response():
            yield httpx.Response(
                200,
                headers={"content-type": "text/html; charset=utf-8"},
                content=b"<html><body><h1>HBM4E Update</h1><p>HBM4E base die tape-out scheduled for 2027 H1.</p></body></html>",
                request=httpx.Request(method, url),
            )

        return _response()

    monkeypatch.setattr(httpx.Client, "stream", _fake_stream)
    monkeypatch.setattr(
        "irh.application.quick_add.SystemDnsResolver",
        lambda: FixtureDnsResolver(
            {
                "example.com": ("93.184.216.34",),
                "news.google.com": ("142.250.80.14",),
                "www.bing.com": ("204.79.197.200",),
            }
        ),
    )

    # FIXTURE mode must block external web fetch even when HTTP stream is mocked
    res_fixture_url = runner.invoke(
        app,
        [
            "--workspace",
            str(ws_dir),
            "add",
            "https://example.com/research/hbm4e-update.html",
            "--date",
            "2026-10-18",
            "--json",
        ],
    )
    assert res_fixture_url.exit_code != 0
    assert "FIXTURE" in res_fixture_url.output

    # Switch to an OFFLINE workspace with explicit IRH_ALLOW_WEB_FETCH opt-in for mocked URL/RSS checks
    offline_ws = tmp_path / "offline_web_ws"
    res_init_offline = runner.invoke(app, ["init", str(offline_ws), "--mode", "offline"])
    assert res_init_offline.exit_code == 0, res_init_offline.output
    monkeypatch.setenv("IRH_ALLOW_WEB_FETCH", "1")

    res_url = runner.invoke(
        app,
        [
            "--workspace",
            str(offline_ws),
            "add",
            "https://example.com/research/hbm4e-update.html",
            "--date",
            "2026-10-18",
            "--json",
        ],
    )
    assert res_url.exit_code == 0, res_url.output
    url_data = json.loads(res_url.stdout)
    assert url_data["successful_sources"] == 1

    # Verify SSRF guard blocks loopback and cloud-metadata URLs
    res_ssrf = runner.invoke(
        app,
        [
            "--workspace",
            str(offline_ws),
            "add",
            "http://169.254.169.254/latest/meta-data/",
            "--json",
        ],
    )
    assert res_ssrf.exit_code != 0

    from irh.application.auth_manager import configure_ollama_endpoint
    from irh.application.markdown_exporter import export_workspace_markdown_briefing
    from irh.infrastructure.artifacts.store import ArtifactStore

    with pytest.raises(ValueError, match="loopback"):
        configure_ollama_endpoint("qwen2.5:14b", base_url="http://evil.example.com:11434/v1")

    with pytest.raises(ValueError, match="Invalid SHA-256"):
        ArtifactStore(ws_dir, readonly=True).retrieve("../state.sqlite3")

    with pytest.raises(ValueError, match="OUTPUT_INSIDE_WORKSPACE_FORBIDDEN"):
        export_workspace_markdown_briefing(ws_dir, out_path=ws_dir / "inside.md")

    # Test quick_search_and_ingest via mocked RSS XML response
    def _fake_rss_stream(
        self: object, method: str, url: str, **kwargs: object
    ) -> contextlib.AbstractContextManager[httpx.Response]:
        rss_xml = (
            b'<?xml version="1.0" encoding="UTF-8"?>'
            b"<rss><channel><item>"
            b"<title>ASML Q3 Bookings Miss Triggers Semiconductor Pullback</title>"
            b"<link>https://example.com/news/asml-q3</link>"
            b"<pubDate>Thu, 15 Oct 2026 10:00:00 GMT</pubDate>"
            b"<source>Semiconductor Wire</source>"
            b"<description>ASML reported lower-than-expected net bookings in Q3 2026.</description>"
            b"</item></channel></rss>"
        )

        host = urlsplit(url).hostname or ""
        is_feed = host in {"news.google.com", "www.bing.com"}

        @contextlib.contextmanager
        def _response():
            yield httpx.Response(
                200,
                headers={
                    "content-type": (
                        "application/rss+xml; charset=utf-8"
                        if is_feed
                        else "text/html; charset=utf-8"
                    )
                },
                content=(
                    rss_xml
                    if is_feed
                    else b"<html><body><p>ASML bookings fell in Q3 2026.</p></body></html>"
                ),
                request=httpx.Request(method, url),
            )

        return _response()

    monkeypatch.setattr(httpx.Client, "stream", _fake_rss_stream)
    res_search = runner.invoke(
        app,
        ["--workspace", str(offline_ws), "chat"],
        input="/search 研究10月前半美股半导体普遍大跌的原因\n/quit\n",
    )
    assert res_search.exit_code == 0, res_search.output
    assert "Retrieved 1 news item(s) and ingested into workspace" in res_search.output

    md_out = tmp_path / "exported_briefing.md"
    res_exp = runner.invoke(
        app, ["--workspace", str(ws_dir), "export", "--out", str(md_out), "--json"]
    )
    assert res_exp.exit_code == 0, res_exp.output
    assert md_out.is_file()
    assert "CoWoS-L" in md_out.read_text(encoding="utf-8")


def test_tui_enhancements_bilingual_slash_filter_confirm_and_esc_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify the 6 TUI upgrades: bilingual zh/en, status bar, slash/object-ID filter, result card, confirm & Esc cancel."""
    import threading

    from irh.application.ask_workflow import run_ask_workflow
    from irh.application.interactive_shell import InteractiveShellSession

    user_cfg_file = tmp_path / "user_config" / "config.json"
    monkeypatch.setenv("IRH_CLI_CONFIG_PATH", str(user_cfg_file))
    demo_ws = tmp_path / "demo_ws_tui"
    run_multi_day_demo(out_dir=demo_ws)

    out_buf = io.StringIO()
    test_console = Console(file=out_buf, force_terminal=False, width=120)
    session = InteractiveShellSession(workspace_path=demo_ws, console=test_console, lang="zh")
    session.history_path = tmp_path / "history.txt"

    from irh.application.shell.terminal_io import _display_width, format_compact_status

    def _strip_ansi(s: str) -> str:
        import re

        return re.sub(r"\x1b\[[0-9;]*m", "", s)

    # 1. Verify compact status line formatting and persistent language across sessions
    metrics_zh = session._collect_status_metrics()
    rows_zh_wide = format_compact_status(metrics_zh, 120, "zh")
    assert len(rows_zh_wide) == 1
    plain_zh_wide = _strip_ansi(rows_zh_wide[0])
    assert "○ OFFLINE" in plain_zh_wide
    assert "demo_ws_tui v4" in plain_zh_wide
    assert "资料 " in plain_zh_wide
    assert "结论 " in plain_zh_wide
    assert "预算" not in plain_zh_wide
    assert "语言" not in plain_zh_wide
    assert "确认入库" not in plain_zh_wide
    assert _display_width(plain_zh_wide) <= 120

    rows_zh_narrow = format_compact_status(metrics_zh, 48, "zh")
    assert len(rows_zh_narrow) == 2
    assert all(_display_width(_strip_ansi(r)) <= 48 for r in rows_zh_narrow)

    monkeypatch.delenv("IRH_TUI_LANG", raising=False)
    session.handle_line("/lang en")
    assert session.lang == "en"
    rows_en_wide = format_compact_status(session._collect_status_metrics(), 120, "en")
    assert len(rows_en_wide) == 1
    plain_en_wide = _strip_ansi(rows_en_wide[0])
    assert "demo_ws_tui v4" in plain_en_wide
    assert "Lang" not in plain_en_wide

    # Verify a brand-new session without explicit lang argument remembers 'en' from saved config!
    session2 = InteractiveShellSession(workspace_path=demo_ws, console=test_console)
    assert session2.lang == "en"
    # Verify /settings persistent updates
    session.handle_line("/settings live on")
    session.handle_line("/settings budget 20")
    session.handle_line("/settings confirm on")
    session.handle_line("/settings executor-provider opencode")
    session.handle_line("/settings show")
    assert "IRH Persistent Settings (/settings)" in out_buf.getvalue()

    session.handle_line("/settings live off")
    session.handle_line("/lang zh")
    assert session.lang == "zh"
    # 2. Verify live /slash command filtering and Canonical Object ID argument filtering
    root_cands = session.filter_slash_candidates("/")
    assert len(root_cands) == 8
    assert root_cands[0][0] == "/ask"
    assert "[研究]" in root_cands[0][2]

    exp_cands = session.filter_slash_candidates("/exp")
    cmd_tokens = [c[0] for c in exp_cands]
    assert "/explain" in cmd_tokens
    assert "/export" in cmd_tokens

    obj_cands = session.filter_slash_candidates("/explain ths-")
    assert any("ths-hbm-lead" in c[1] for c in obj_cands)

    lang_cands = session.filter_slash_candidates("/lang ")
    assert len(lang_cands) == 2

    # 3. Verify persistent command history
    assert "/lang en" in session.history
    assert session.history_path.is_file()

    # 4. Verify /confirm toggle
    session.handle_line("/confirm on")
    assert session.confirm_commit_enabled is True
    session.handle_line("/confirm off")
    assert session.confirm_commit_enabled is False

    # 5. Verify Esc cancellation via cancel_event in run_ask_workflow
    cancel_ev = threading.Event()
    cancel_ev.set()
    with pytest.raises(RuntimeError, match="INTERRUPTED_BY_ESC"):
        run_ask_workflow(
            workspace_path=demo_ws,
            question="Should abort immediately when Esc is pressed",
            cancel_event=cancel_ev,
        )


def test_real_pty_tui_line_editor_no_staircase_and_slash_menu(tmp_path: Path) -> None:
    """Drive the real TUI input box in a POSIX PTY: placeholder, multi-line paste, submit."""
    import fcntl
    import pty
    import select
    import struct
    import subprocess
    import sys
    import termios
    import time

    master, slave = pty.openpty()
    winsize = struct.pack("HHHH", 24, 92, 0, 0)
    fcntl.ioctl(slave, termios.TIOCSWINSZ, winsize)
    env = os.environ.copy()
    env.pop("IRH_TUI_LANG", None)
    env["IRH_CLI_CONFIG_PATH"] = str(tmp_path / "cfg.json")
    env["IRH_HISTORY_PATH"] = str(tmp_path / "history.txt")
    env["PROMPT_TOOLKIT_NO_CPR"] = "1"
    env["TERM"] = "xterm-256color"
    proc = subprocess.Popen(
        [sys.executable, "-m", "irh.cli.main"],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        close_fds=True,
        env=env,
    )
    os.close(slave)

    def read_until(marker: str, timeout: float) -> str:
        out = b""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            r, _, _ = select.select([master], [], [], 0.1)
            if r:
                try:
                    chunk = os.read(master, 8192)
                except OSError:
                    break
                if not chunk:
                    break
                out += chunk
                if marker.encode("utf-8") in out:
                    break
        return out.decode("utf-8", errors="ignore")

    try:
        decoded_init = read_until("输入研究问题，/ 打开命令，? 查看快捷键", 8.0)
        assert "using dumb terminal settings" not in decoded_init
        # Full-screen Alternate Screen Buffer (\x1b[?1049h) + mouse tracking (\x1b[?1000h)
        assert "\x1b[?1049h" in decoded_init
        assert f"IRH v{__version__}" in decoded_init
        assert "输入研究问题，/ 打开命令，? 查看快捷键" in decoded_init

        decoded_frame = decoded_init + read_until("未挂载", 2.0)
        assert "\x1b[?1000h" in decoded_frame
        ph_idx = decoded_frame.find("输入研究问题，/ 打开命令，? 查看快捷键")
        st_idx = decoded_frame.find("OFFLINE", ph_idx)
        assert ph_idx != -1 and st_idx != -1
        between = decoded_frame[ph_idx:st_idx]
        assert "────" in between
        assert "\r\n\r\n" not in between

        # Pressing '?' when empty toggles the shortcut panel (including PgUp/PgDn scroll hint); pressing '?' again hides it.
        os.write(master, b"?")
        decoded_help = read_until("隐藏快捷键", 3.0)
        assert "隐藏快捷键" in decoded_help
        assert "PgUp/PgDn" in decoded_help
        os.write(master, b"?")
        time.sleep(0.15)

        # Typing '/' renders >= 5 primary command rows inline below bottom separator; Esc closes menu.
        os.write(master, b"/")
        decoded_menu = read_until("/runs", 4.0)
        for cmd_name in ("/ask", "/add", "/search", "/materials", "/runs"):
            assert cmd_name in decoded_menu
        os.write(master, b"\x1b")
        time.sleep(0.15)
        os.write(master, b"\x1b")
        time.sleep(0.15)

        # Bracketed paste containing a newline stays in box without premature submit.
        os.write(master, b"\x1b[200~/lang\nzh\x1b[201~")
        time.sleep(0.3)
        os.write(master, b"\r")
        decoded_paste = read_until("已切换并保存为中文界面", 5.0)
        assert "已切换并保存为中文界面" in decoded_paste
        assert "Switched and saved TUI language to English" not in decoded_paste

        read_until("输入研究问题，/ 打开命令，? 查看快捷键", 3.0)
        os.write(master, b"/lang en\r")
        decoded_en_full = read_until(
            "Ask a research question, / for commands, ? for shortcuts", 5.0
        )
        assert "Switched and saved TUI language to English" in decoded_en_full
        assert "Ask a research question, / for commands, ? for shortcuts" in decoded_en_full
        assert "\x1b[?1049l" not in decoded_en_full

        # Nested /settings stays inside altscreen cleanly and restores transcript on Esc
        os.write(master, b"/settings\r")
        decoded_settings = read_until("IRH Persistent Settings", 5.0)
        assert "IRH Persistent Settings" in decoded_settings
        assert "\x1b[?1049l" not in decoded_settings
        os.write(master, b"\x1b")
        decoded_back = read_until("Ask a research question, / for commands, ? for shortcuts", 5.0)
        assert "\x1b[?1049l" not in decoded_back
        assert "Switched and saved TUI language to English" in decoded_back

        # /quit leaves alternate screen buffer cleanly and returns exit code 0
        os.write(master, b"/quit\r")
        exit_tail = read_until("\x1b[?1049l", 5.0)
        assert "\x1b[?1049l" in exit_tail
        assert proc.wait(timeout=5) == 0
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=3)
        os.close(master)


def test_live_model_sync_and_provider_grouped_display(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify live CLI model discovery and Free/Paid split /model display."""
    from irh.application.interactive_shell import InteractiveShellSession
    from irh.infrastructure.executors.capabilities import (
        discover_live_model_catalog,
        discover_model_reasoning_efforts,
    )

    fake_home = tmp_path / "fake_home"
    _setup_live_models_home(fake_home)
    monkeypatch.setenv("HOME", str(fake_home))
    _mock_live_remote_catalogs(monkeypatch)

    user_cfg_file = tmp_path / "user_config" / "config.json"
    monkeypatch.setenv("IRH_CLI_CONFIG_PATH", str(user_cfg_file))

    entries = discover_live_model_catalog(include_cli_probe=True, force_refresh=True)
    assert len(entries) >= 5

    out_buf = io.StringIO()
    test_console = Console(file=out_buf, force_terminal=False, width=120)
    session = InteractiveShellSession(workspace_path=None, console=test_console, lang="zh")
    session.handle_line("/model")
    rendered = out_buf.getvalue()
    assert "免费模型 (Free)" in rendered
    assert "付费模型 (Paid)" in rendered
    assert "cline" in rendered
    assert "opencode" in rendered
    assert "codex" in rendered
    assert "Reasoning Efforts" in rendered

    # Verify dynamic per-model reasoning effort discovery and validation
    codex_efforts = discover_model_reasoning_efforts("codex", "gpt-5.6-sol")
    assert "high" in codex_efforts
    assert "xhigh" in codex_efforts
    assert discover_model_reasoning_efforts("ollama", "qwen2.5:14b") == []

    from irh.application.shell.terminal_io import format_compact_status

    session.handle_line("/settings executor-provider codex")
    session.handle_line("/settings executor-model gpt-5.6-sol")
    session.handle_line("/settings executor-effort xhigh")
    row_effort = format_compact_status(session._collect_status_metrics(), 120, "zh")[0]
    assert "[xhigh]" in row_effort

    # Switching to a provider/model with no reasoning efforts automatically clears reasoning_effort
    session.handle_line("/settings executor-provider ollama")
    row_after = format_compact_status(session._collect_status_metrics(), 120, "zh")[0]
    assert "[xhigh]" not in row_after


def test_format_compact_status_layout_and_width_adaptation() -> None:
    """Verify compact status line field visibility, model deduplication, and width adaptation."""
    import re

    from irh.application.shell.terminal_io import _display_width, format_compact_status

    ansi_re = re.compile(r"\x1b\[[0-9;]*m")

    def strip(s: str) -> str:
        return ansi_re.sub("", s)

    # 1. Mounted workspace + LIVE + confirm ON + distinct models with effort on wide terminal -> 1 line
    m_live_ws = {
        "live_on": True,
        "budget_str": "3/30",
        "has_ws": True,
        "ws_name": "demo_ws",
        "state_version": 4,
        "mat_cnt": 34,
        "obj_cnt": 120,
        "confirm_on": True,
        "exec_model": "opencode:opencode/nemotron-3.5-super-vl-free",
        "exec_effort": "",
        "rev_model": "opencode:opencode/deepseek-v4.1-flash-free",
        "rev_effort": "high",
    }
    rows_wide = format_compact_status(m_live_ws, 130, "zh")
    assert len(rows_wide) == 1
    p_wide = strip(rows_wide[0])
    assert "● LIVE" in p_wide
    assert "demo_ws v4" in p_wide
    assert "资料 34 · 结论 120" in p_wide
    assert "预算 3/30" in p_wide
    assert "确认入库" in p_wide
    assert "nemotron-3.5-super-vl-free · deepseek-v4.1-flash-free [high]" in p_wide
    assert _display_width(p_wide) == 130

    # 2. Unmounted workspace + OFFLINE + confirm OFF -> hides counts, budget, confirm
    m_no_ws_offline = {
        "live_on": False,
        "budget_str": "0/30",
        "has_ws": False,
        "ws_name": "",
        "state_version": None,
        "mat_cnt": 0,
        "obj_cnt": 0,
        "confirm_on": False,
        "exec_model": "opencode:opencode/deepseek-v4.1-flash-free",
        "exec_effort": "",
        "rev_model": "opencode:opencode/deepseek-v4.1-flash-free",
        "rev_effort": "",
    }
    rows_no_ws_zh = format_compact_status(m_no_ws_offline, 92, "zh")
    assert len(rows_no_ws_zh) == 1
    p_no_ws_zh = strip(rows_no_ws_zh[0])
    assert "○ OFFLINE" in p_no_ws_zh
    assert "未挂载" in p_no_ws_zh
    assert "资料" not in p_no_ws_zh
    assert "预算" not in p_no_ws_zh
    assert "确认入库" not in p_no_ws_zh
    # Same executor & reviewer model -> displayed only once
    assert p_no_ws_zh.count("deepseek-v4.1-flash-free") == 1
    assert " · deepseek" not in p_no_ws_zh

    rows_no_ws_en = format_compact_status({**m_no_ws_offline, "confirm_on": True}, 92, "en")
    p_no_ws_en = strip(rows_no_ws_en[0])
    assert "no workspace" in p_no_ws_en
    assert "confirm" in p_no_ws_en
    assert "Budget" not in p_no_ws_en

    # 3. Medium width drops effort tag before wrapping onto 2 lines
    m_eff_drop = {
        "live_on": False,
        "budget_str": "0/30",
        "has_ws": True,
        "ws_name": "demo_ws",
        "state_version": 4,
        "mat_cnt": 10,
        "obj_cnt": 20,
        "confirm_on": False,
        "exec_model": "codex:gpt-5.6-sol",
        "exec_effort": "xhigh",
        "rev_model": "codex:gpt-5.6-sol",
        "rev_effort": "xhigh",
    }
    # Left plain width is 39; without effort "gpt-5.6-sol" is 11 (total with gap=2 is 52);
    # with effort "gpt-5.6-sol [xhigh]" is 19 (total with gap=2 is 60).
    rows_drop = format_compact_status(m_eff_drop, 55, "zh")
    assert len(rows_drop) == 1
    assert "[xhigh]" not in strip(rows_drop[0])
    assert "gpt-5.6-sol" in strip(rows_drop[0])
    assert _display_width(strip(rows_drop[0])) <= 55

    # 4. Narrow width splits into 2 lines and never exceeds width (even when line 2 truncates)
    rows_narrow = format_compact_status(m_live_ws, 70, "zh")
    assert len(rows_narrow) == 2
    assert _display_width(strip(rows_narrow[0])) <= 70
    assert _display_width(strip(rows_narrow[1])) <= 70
    assert "nemotron-3.5-super-vl-free" in strip(rows_narrow[1])

    rows_ultra_narrow = format_compact_status(m_live_ws, 28, "zh")
    assert len(rows_ultra_narrow) == 2
    assert _display_width(strip(rows_ultra_narrow[0])) <= 28
    assert _display_width(strip(rows_ultra_narrow[1])) <= 28
    assert strip(rows_ultra_narrow[1]).endswith("…")


def test_command_registry_completeness_and_signatures() -> None:
    """Verify COMMAND_REGISTRY is the single source of truth with matching handler signatures."""
    import inspect

    from irh.application.interactive_shell import (
        COMMAND_GROUP_BY_ID,
        COMMAND_GROUPS,
        COMMAND_LOOKUP,
        COMMAND_REGISTRY,
        PASSTHROUGH_CLI_GROUPS,
        SLASH_COMMANDS,
        SLASH_COMMANDS_EN,
        SLASH_COMMANDS_ZH,
        InteractiveShellSession,
    )

    assert len(COMMAND_GROUPS) == 6
    assert len(COMMAND_REGISTRY) == 37
    assert len(SLASH_COMMANDS) == len(COMMAND_REGISTRY)
    assert len(SLASH_COMMANDS_EN) == len(COMMAND_REGISTRY)
    assert len(SLASH_COMMANDS_ZH) == len(COMMAND_REGISTRY)

    assert "/review" in COMMAND_LOOKUP
    assert "/effort" in COMMAND_LOOKUP
    assert "/reasoning" in COMMAND_LOOKUP
    assert "/thinking" in COMMAND_LOOKUP
    assert any(syntax.startswith("/review ") for syntax, _ in SLASH_COMMANDS)
    assert any(syntax.startswith("/review ") for syntax, _ in SLASH_COMMANDS_EN)
    assert any(syntax.startswith("/review ") for syntax, _ in SLASH_COMMANDS_ZH)

    expected_key_count = 0
    for spec in COMMAND_REGISTRY:
        assert spec.group in COMMAND_GROUP_BY_ID
        expected_key_count += 1 + len(spec.aliases)
        assert hasattr(InteractiveShellSession, spec.handler), f"Missing {spec.handler}"
        method = getattr(InteractiveShellSession, spec.handler)
        sig = inspect.signature(method)
        params = [p for p in sig.parameters.values() if p.name != "self"]
        if spec.takes_args:
            assert len(params) == 1, f"{spec.name} handler {spec.handler} should accept args"
        else:
            required = [p for p in params if p.default is inspect.Parameter.empty]
            assert len(required) == 0, (
                f"{spec.name} handler {spec.handler} should take no required args"
            )

    assert len(COMMAND_LOOKUP) == expected_key_count
    assert "source" in PASSTHROUGH_CLI_GROUPS


def test_grouped_help_unified_completion_and_alias_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify grouped /help modes, unified completion (primary vs secondary, 2-stage /model), and aliases."""
    from irh.application.interactive_shell import InteractiveShellSession

    fake_home = tmp_path / "fake_home"
    _setup_live_models_home(fake_home)
    monkeypatch.setenv("HOME", str(fake_home))
    _mock_live_remote_catalogs(monkeypatch)
    monkeypatch.setenv("IRH_CLI_CONFIG_PATH", str(tmp_path / "user_config" / "config.json"))
    demo_ws = tmp_path / "demo_ws_step3"
    run_multi_day_demo(out_dir=demo_ws)

    def _run_help(lang: str, line: str) -> str:
        buf = io.StringIO()
        con = Console(file=buf, force_terminal=False, width=120)
        sess = InteractiveShellSession(workspace_path=demo_ws, console=con, lang=lang)
        sess.history_path = tmp_path / f"hist_{lang}.txt"
        assert sess.handle_line(line) is True
        return buf.getvalue()

    # 1. Default /help shows primary groups and summarizes secondary groups without expanding descriptions
    help_default_zh = _run_help("zh", "/help")
    for title in ("研究", "状态与知识库", "模型与执行", "工作区与终端"):
        assert title in help_default_zh
    assert "账本与校准 (ledger): /forecast, /failure, /calibration" in help_default_zh
    assert "演示与高级 (demo): /showcase, /cli" in help_default_zh
    assert "管理预登记预测账本与结果裁决" not in help_default_zh
    assert "运行 3 日旗舰演练与跨行业沙盘演示" not in help_default_zh

    # 2. /help all expands all 6 groups and mentions CLI passthrough
    help_all_en = _run_help("en", "/help all")
    for title in (
        "Research",
        "State & Knowledge",
        "Models & Execution",
        "Workspace & Shell",
        "Ledgers & Eval",
        "Showcase & Advanced",
    ):
        assert title in help_all_en
    assert "/source" in help_all_en
    assert "/cli" in help_all_en

    # 3. /help <group> renders secondary groups with full descriptions
    help_ledger = _run_help("zh", "/help ledger")
    assert "/forecast" in help_ledger
    assert "管理预登记预测账本与结果裁决" in help_ledger

    help_demo = _run_help("zh", "/help DEMO")
    assert "/showcase" in help_demo
    assert "运行 3 日旗舰演练与跨行业沙盘演示" in help_demo

    # 4. /help <cmd> (with or without '/', including aliases) renders details and arg_options
    help_domain = _run_help("zh", "/help domain")
    assert "switch semiconductor" in help_domain
    assert "工作区与终端 (system)" in help_domain

    help_mat = _run_help("zh", "/help /mat")
    assert "/materials [q]" in help_mat
    assert "/mat" in help_mat

    # 5. /help <unknown> renders friendly warning listing available groups (escaping brackets)
    help_unknown = _run_help("en", "/help nope")
    assert "Unknown help topic 'nope'" in help_unknown
    assert "research" in help_unknown and "demo" in help_unknown
    help_bracket = _run_help("en", "/help [foo]")
    assert "[foo]" in help_bracket

    # 6. Unified completion: bare '/' excludes secondary groups and includes group badge
    out_buf = io.StringIO()
    con = Console(file=out_buf, force_terminal=False, width=120)
    session = InteractiveShellSession(workspace_path=demo_ws, console=con, lang="zh")
    session.history_path = tmp_path / "hist_comp.txt"

    bare_cands = session.filter_slash_candidates("/", limit=None)
    bare_names = {c[0] for c in bare_cands}
    for secondary_cmd in ("/showcase", "/forecast", "/failure", "/calibration", "/cli"):
        assert secondary_cmd not in bare_names
    assert all(c[2].startswith("[") and "]" in c[2] for c in bare_cands)

    # Search queries find secondary commands and alias matches
    assert session.filter_slash_candidates("/sho")[0][0] == "/showcase"
    assert session.filter_slash_candidates("/for")[0][0] == "/forecast"
    ledger_hits = [c[0] for c in session.filter_slash_candidates("/ledger")]
    assert "/budget" in ledger_hits
    assert any(c in ledger_hits for c in ("/forecast", "/failure", "/calibration"))
    assert session.filter_slash_candidates("/mat")[0][0] == "/materials"

    # 2-stage /model completion (preserving trailing space awareness)
    m_stage1 = [c[1] for c in session.filter_slash_candidates("/model ", limit=None)]
    for item in ("executor", "reviewer", "both", "free", "paid", "all", "codex", "opencode"):
        assert item in m_stage1

    m_stage1_partial = [c[1] for c in session.filter_slash_candidates("/model executor")]
    assert m_stage1_partial == ["executor"]

    m_stage2 = session.filter_slash_candidates("/model executor ", limit=None)
    m_stage2_tokens = [c[0] for c in m_stage2]
    assert any(c.startswith("/model executor codex:") for c in m_stage2_tokens)
    assert any("[免费]" in c[2] for c in m_stage2)
    assert any("[付费]" in c[2] for c in m_stage2)
    m_stage2_filtered = [c[1] for c in session.filter_slash_candidates("/model executor codex:")]
    assert m_stage2_filtered and all(c.startswith("codex:") for c in m_stage2_filtered)
    # Alias /models also uses canonical /model in insert_token
    m_alias_stage2 = session.filter_slash_candidates("/models reviewer codex:")
    assert m_alias_stage2 and m_alias_stage2[0][0].startswith("/model reviewer codex:")
    # Multi-token /model completion & stage-1 direct model search fallback
    m_stage2_multi = [
        c[1] for c in session.filter_slash_candidates("/model executor opencode pro")
    ]
    assert "opencode:deepseek-v4-pro" in m_stage2_multi
    m_search_stage2 = session.filter_slash_candidates("/model search codex sol")
    assert m_search_stage2 and m_search_stage2[0][0].startswith("/model executor codex:gpt-5.6-sol")
    m_stage1_model_fallback = session.filter_slash_candidates("/model sol")
    assert m_stage1_model_fallback and m_stage1_model_fallback[0][0] == "/model executor codex:gpt-5.6-sol"

    # Argument completion for /auth, /forecast, /help, multi-word /domain & /settings, and aliases
    assert [c[1] for c in session.filter_slash_candidates("/auth ")] == [
        "status",
        "key",
        "ollama",
        "login",
        "logout",
    ]
    assert "adjudicate" in [c[1] for c in session.filter_slash_candidates("/forecast ")]
    help_cands = [c[1] for c in session.filter_slash_candidates("/help ", limit=None)]
    assert "all" in help_cands and "ledger" in help_cands and "explain" in help_cands
    assert (
        session.filter_slash_candidates("/domain switch semi")[0][0]
        == "/domain switch semiconductor"
    )
    assert [c[0] for c in session.filter_slash_candidates("/setting lang ")] == [
        "/settings lang zh",
        "/settings lang en",
    ]
    assert session.filter_slash_candidates("/mat ") == []

    # 7. Readline completion helper preserves prefix invariance and deduplicates
    from irh.application.shell.terminal_io import _readline_completion_options

    assert _readline_completion_options(session, "/q", "/q") == ["/quit "]
    rl_domain_opts = _readline_completion_options(session, "/domain sw", "sw")
    assert rl_domain_opts and all(opt.startswith("switch") for opt in rl_domain_opts)
    assert len(rl_domain_opts) == len(set(rl_domain_opts))
    rl_obj_opts = _readline_completion_options(session, "/explain ths-", "ths-")
    assert rl_obj_opts and all(opt.lower().startswith("ths-") for opt in rl_obj_opts)

    # 8. Alias dispatch & passthrough precedence
    assert session.handle_line("/mat HBM3e") is True
    assert "Material Search 'HBM3e'" in out_buf.getvalue()
    assert session.handle_line("/ledger") is True
    assert "RealCallLedger Quota:" in out_buf.getvalue()
    assert session.handle_line("/source list") is True

    # 9. /effort lists both roles' available efforts, completes 2-stage args, and updates independently
    assert session.handle_line("/model reviewer opencode:deepseek-v4-pro") is True
    eff_stage1 = [c[1] for c in session.filter_slash_candidates("/effort ")]
    assert eff_stage1 == ["executor", "reviewer", "both", "show"]
    eff_exec_cands = [c[1] for c in session.filter_slash_candidates("/effort executor ")]
    assert eff_exec_cands == ["default", "low", "medium", "high", "xhigh"]
    eff_alias_cands = session.filter_slash_candidates("/reasoning reviewer ")
    assert [c[1] for c in eff_alias_cands] == ["default", "low", "high"]
    assert eff_alias_cands[0][0].startswith("/effort reviewer ")

    assert session.handle_line("/effort") is True
    assert "gpt-5.6-sol" in out_buf.getvalue()
    assert "deepseek-v4-pro" in out_buf.getvalue()
    assert session.handle_line("/effort executor high") is True
    assert "Updated executor reasoning effort" in out_buf.getvalue()
    assert session.handle_line("/thinking reviewer low") is True
    assert "Updated reviewer reasoning effort" in out_buf.getvalue()
    assert session.handle_line("/effort executor nope") is True
    assert "Failed to set executor reasoning effort" in out_buf.getvalue()
    assert session.handle_line("/effort both default") is True

    assert session.handle_line("/q") is False
    assert "Exiting IRH Interactive Session" in out_buf.getvalue()
