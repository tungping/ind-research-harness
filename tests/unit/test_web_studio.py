"""Offline socket-free tests for IRH Local Studio WebUI (WP-UI-1..4)."""

from __future__ import annotations

import io
import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from irh.application.scope_guard import ScopeCheckResult, ScopeVerdict, ScopeViolationError
from irh.application.shell.constants import COMMAND_LOOKUP
from irh.application.shell.session import InteractiveShellSession
from irh.application.web_dashboard import DashboardApplication, create_dashboard_http_server
from irh.application.web_studio import (
    MAX_UPLOAD_BYTES,
    STUDIO_CSP_HEADER,
    StudioApplication,
    create_studio_http_server,
)
from irh.application.workspace import init_workspace
from irh.cli.main import app
from irh.contracts.canonical import ConfidenceLevel
from irh.contracts.result import (
    Citation,
    Completeness,
    ExecutionUsage,
    ProposedClaim,
    ProposedThesis,
    ResultPackage,
)
from irh.domain.common import ExitCode, WorkspaceMode
from irh.infrastructure.executors.capabilities import LiveModelEntry, ProviderCatalogStatus


def _make_workspace(tmp_path: Path, *, mode: WorkspaceMode = WorkspaceMode.OFFLINE) -> Path:
    ws = tmp_path / "studio_ws"
    init_workspace(ws, mode=mode, topic_id="semiconductors-hbm", domain="semiconductor")
    return ws


def _write_fixture_pair(
    ws: Path,
    tmp_path: Path,
    studio_app: StudioApplication,
    token: str,
) -> tuple[Path, Path]:
    quote = "HBM3E 12-high yield reached 72% in Q4 2026 according to supplier briefing."
    up_resp = studio_app.dispatch_request(
        "POST",
        "/api/materials/upload",
        headers={"X-IRH-Token": token, "X-IRH-Filename": "briefing.txt"},
        body=quote.encode("utf-8"),
    )
    assert up_resp.status_code == 200
    up_data = json.loads(up_resp.body.decode("utf-8"))
    snap_id = up_data["snapshot_id"]

    mat_resp = studio_app.dispatch_request("GET", f"/api/materials/show?snapshot_id={snap_id}")
    mat_data = json.loads(mat_resp.body.decode("utf-8"))
    source_id = mat_data["items"][0]["source_id"]

    cit = Citation(
        source_id=source_id,
        snapshot_id=snap_id,
        locator="line.1",
        text_hash="dummy",
        quote=quote,
    )
    pkg = ResultPackage(
        contract_id="placeholder",
        contract_hash="placeholder",
        run_id="placeholder",
        executor_id="fixture-exec",
        completeness=Completeness.COMPLETE,
        requirement_manifest={"REQ-FACTUAL-01": "MET", "REQ-FACTUAL-02": "MET"},
        proposed_claims=[
            ProposedClaim(
                claim_id="clm-hbm3e-yield",
                title="HBM3E 12-high yield",
                statement="HBM3E 12-high yield reached 72% in Q4 2026.",
                confidence=ConfidenceLevel.MEDIUM,
                citations=[cit],
            )
        ],
        proposed_theses=[
            ProposedThesis(
                thesis_id="ths-hbm3e",
                title="HBM3E Supply Ramp",
                statement="HBM3E 12-high supply is scaling.",
                confidence=ConfidenceLevel.MEDIUM,
                falsifiers=["Yield falls below 50% in 1H27"],
            )
        ],
        usage=ExecutionUsage(),
        simulated=True,
    )
    fix_dir = ws / "fixtures"
    fix_dir.mkdir(parents=True, exist_ok=True)
    pkg_path = fix_dir / "pkg.json"
    pkg_path.write_text(pkg.model_dump_json(indent=2), encoding="utf-8")

    rev_path = fix_dir / "rev.json"
    rev_path.write_text(
        json.dumps(
            {
                "verdict": "APPROVE",
                "items": [
                    {
                        "target_id": "clm-hbm3e-yield",
                        "verdict": "APPROVE",
                        "rule_id": "QA-REV-03",
                        "reason": "Verified against briefing.txt.",
                        "citations": [quote],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    return pkg_path, rev_path


def _collect_sse(studio_app: StudioApplication, job_id: str, *, last_event_id: int = 0) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    for raw_chunk in studio_app.jobs.iter_events(
        job_id, last_event_id=last_event_id, heartbeat_seconds=0.05
    ):
        text = raw_chunk.decode("utf-8")
        if text.startswith(":"):
            continue
        ev_id = 0
        ev_name = ""
        ev_data: dict[str, Any] = {}
        for line in text.strip().splitlines():
            if line.startswith("id: "):
                ev_id = int(line[4:])
            elif line.startswith("event: "):
                ev_name = line[7:]
            elif line.startswith("data: "):
                ev_data = json.loads(line[6:])
        frames.append({"id": ev_id, "event": ev_name, "data": ev_data})
    return frames


def test_studio_security_csp_and_light_paper_theme(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)

    with pytest.raises(ValueError, match="NON_LOOPBACK_HOST_FORBIDDEN"):
        create_studio_http_server(ws, host="0.0.0.0", port=8765)

    studio = StudioApplication(ws, bound_host="127.0.0.1", bound_port=8765)
    token = studio.session_token

    # CSP & token rendering checks
    assert "script-src 'self'" in STUDIO_CSP_HEADER
    assert "style-src 'self'" in STUDIO_CSP_HEADER
    assert "unsafe-inline" not in STUDIO_CSP_HEADER

    root_resp = studio.dispatch_request("GET", "/", headers={"Host": "127.0.0.1:8765"})
    assert root_resp.status_code == 200
    html_text = root_resp.body.decode("utf-8")
    assert f'<meta name="irh-token" content="{token}">' in html_text
    assert "/static/styles.css" in html_text
    assert "/static/app.js" in html_text

    css_resp = studio.dispatch_request("GET", "/static/styles.css", headers={"Host": "127.0.0.1:8765"})
    assert css_resp.status_code == 200
    css_text = css_resp.body.decode("utf-8")
    assert "#F7F7F5" in css_text
    assert "#0b1120" not in css_text
    assert "#162032" not in css_text

    # CSRF, Host DNS Rebinding, Origin, and Sec-Fetch-Site rejections
    bad_post_cases = [
        {"Host": "127.0.0.1:8765"},  # missing token
        {"Host": "127.0.0.1:8765", "X-IRH-Token": "wrong-token"},
        {"Host": "evil.com:8765", "X-IRH-Token": token},
        {"Host": "127.0.0.1:9999", "X-IRH-Token": token},
        {"Host": "127.0.0.1:8765", "X-IRH-Token": token, "Origin": "https://evil.com"},
        {"Host": "127.0.0.1:8765", "X-IRH-Token": token, "Sec-Fetch-Site": "cross-site"},
    ]
    for hdrs in bad_post_cases:
        resp = studio.dispatch_request("POST", "/api/domain/switch", headers=hdrs, body=b'{"domain_id":"semiconductor"}')
        assert resp.status_code == 403, hdrs

    # Default allow_fixture_overrides=False rejects fixture_path
    fix_resp = studio.dispatch_request(
        "POST",
        "/api/ask/start",
        headers={"Host": "127.0.0.1:8765", "X-IRH-Token": token},
        body=json.dumps({"question": "Test", "fixture_path": str(ws / "x.json")}).encode("utf-8"),
    )
    assert fix_resp.status_code == 403

    # Enabled fixture overrides still rejects path outside workspace root
    studio_fix = StudioApplication(
        ws, allow_fixture_overrides=True, allowed_fixture_roots=[ws]
    )
    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    out_resp = studio_fix.dispatch_request(
        "POST",
        "/api/ask/start",
        headers={"X-IRH-Token": studio_fix.session_token},
        body=json.dumps({"question": "Test", "fixture_path": str(outside)}).encode("utf-8"),
    )
    assert out_resp.status_code == 403

    # Offline add-url stays gated (403)
    url_resp = studio.dispatch_request(
        "POST",
        "/api/materials/add-url",
        headers={"Host": "127.0.0.1:8765", "X-IRH-Token": token},
        body=b'{"url":"https://example.com/report.html"}',
    )
    assert url_resp.status_code == 403
    assert "OFFLINE_WEB_FETCH_DISABLED" in url_resp.body.decode("utf-8")

    # Upload path traversal and size caps
    trav_resp = studio.dispatch_request(
        "POST",
        "/api/materials/upload",
        headers={"Host": "127.0.0.1:8765", "X-IRH-Token": token, "X-IRH-Filename": "../escape.txt"},
        body=b"hello",
    )
    assert trav_resp.status_code == 400

    big_resp = studio.dispatch_request(
        "POST",
        "/api/materials/upload",
        headers={
            "Host": "127.0.0.1:8765",
            "X-IRH-Token": token,
            "X-IRH-Filename": "big.txt",
            "Content-Length": str(MAX_UPLOAD_BYTES + 1),
        },
        body=b"x",
    )
    assert big_resp.status_code == 413


def test_legacy_dashboard_remains_readonly_405(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = _make_workspace(tmp_path)
    captured_handler: list[type[Any]] = []

    def _fake_init(self: Any, server_address: tuple[str, int], handler_cls: type[Any]) -> None:
        del self, server_address
        captured_handler.append(handler_cls)

    monkeypatch.setattr("irh.application.web_dashboard.ThreadingHTTPServer.__init__", _fake_init)
    create_dashboard_http_server(ws, host="127.0.0.1", port=0)
    assert len(captured_handler) == 1
    handler_cls = captured_handler[0]

    class _FakeSock:
        def __init__(self, raw_req: bytes) -> None:
            self._rfile = io.BytesIO(raw_req)
            self.wbuf = io.BytesIO()

        def makefile(self, mode: str, *args: Any, **kwargs: Any) -> io.BytesIO:
            del args, kwargs
            return self._rfile if "r" in mode else self.wbuf

        def sendall(self, data: bytes) -> None:
            self.wbuf.write(data)

    sock = _FakeSock(b"POST /api/overview HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 0\r\n\r\n")
    handler_cls(sock, ("127.0.0.1", 12345), object())  # type: ignore[arg-type]
    raw_out = sock.wbuf.getvalue().decode("utf-8", errors="replace")
    assert "405" in raw_out
    assert "READ_ONLY_DASHBOARD_METHOD_NOT_ALLOWED" in raw_out
    # DashboardApplication also remains unaffected
    dash = DashboardApplication(ws)
    code, _, _ = dash.dispatch_get("/api/overview")
    assert code == 200


def test_studio_sse_workflow_replay_concurrency_and_scope_block(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path, mode=WorkspaceMode.FIXTURE)
    studio = StudioApplication(ws, allow_fixture_overrides=True, allowed_fixture_roots=[ws])
    token = studio.session_token
    pkg_path, rev_path = _write_fixture_pair(ws, tmp_path, studio, token)

    start_resp = studio.dispatch_request(
        "POST",
        "/api/ask/start",
        headers={"X-IRH-Token": token},
        body=json.dumps(
            {
                "question": "What is the HBM3E 12-high yield in Q4 2026?",
                "depth": "STANDARD",
                "auto_search": False,
                "fixture_path": str(pkg_path),
                "review_fixture_path": str(rev_path),
            }
        ).encode("utf-8"),
    )
    assert start_resp.status_code == 202
    job_id = json.loads(start_resp.body.decode("utf-8"))["job_id"]

    # Wait for completion BEFORE subscribing to test complete-first replay
    job = studio.jobs.get_job(job_id)
    assert job is not None and job.thread is not None
    job.thread.join(timeout=15.0)
    assert job.done is True

    events = _collect_sse(studio, job_id, last_event_id=0)
    ev_names = [e["event"] for e in events]
    assert "stage" in ev_names
    assert ev_names[-1] == "result"
    result_payload = events[-1]["data"]
    assert result_payload["resulting_state_version"] >= 1
    assert result_payload["proposed_claims_count"] == 1

    # Last-Event-ID replay skips already-delivered events
    tail = _collect_sse(studio, job_id, last_event_id=events[-2]["id"])
    assert len(tail) == 1
    assert tail[0]["event"] == "result"

    # Concurrent second job returns 409 Conflict
    gate = threading.Event()

    def _blocking_runner(*args: Any, **kwargs: Any) -> dict[str, Any]:
        del args, kwargs
        gate.wait(timeout=5.0)
        return {"resulting_state_version": 1, "steps_completed": []}

    studio_busy = StudioApplication(ws, ask_runner=_blocking_runner)
    r1 = studio_busy.dispatch_request(
        "POST",
        "/api/ask/start",
        headers={"X-IRH-Token": studio_busy.session_token},
        body=b'{"question":"q1"}',
    )
    assert r1.status_code == 202
    r2 = studio_busy.dispatch_request(
        "POST",
        "/api/ask/start",
        headers={"X-IRH-Token": studio_busy.session_token},
        body=b'{"question":"q2"}',
    )
    assert r2.status_code == 409
    gate.set()
    b_job_id = json.loads(r1.body.decode("utf-8"))["job_id"]
    b_job = studio_busy.jobs.get_job(b_job_id)
    assert b_job is not None and b_job.thread is not None
    b_job.thread.join(timeout=5.0)

    # ScopeViolationError emits scope_blocked
    def _scope_runner(*args: Any, **kwargs: Any) -> Any:
        del args, kwargs
        raise ScopeViolationError(
            ScopeCheckResult(
                verdict=ScopeVerdict.BLOCKED_OUT_OF_SCOPE,
                intent_category="general_chat",
                reason="Off-topic request",
                matched_rules=["TOPIC_DRIFT"],
            )
        )

    studio_scope = StudioApplication(ws, ask_runner=_scope_runner)
    s_resp = studio_scope.dispatch_request(
        "POST",
        "/api/ask/start",
        headers={"X-IRH-Token": studio_scope.session_token},
        body=b'{"question":"unrelated recipe"}',
    )
    assert s_resp.status_code == 202
    s_jid = json.loads(s_resp.body.decode("utf-8"))["job_id"]
    s_events = _collect_sse(studio_scope, s_jid)
    assert [e["event"] for e in s_events] == ["scope_blocked"]
    assert s_events[0]["data"]["verdict"] == "BLOCKED_OUT_OF_SCOPE"


def test_studio_ask_cancellation(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)
    started_flag = threading.Event()

    def _slow_runner(*args: Any, **kwargs: Any) -> dict[str, Any]:
        del args
        cancel_ev: threading.Event = kwargs["cancel_event"]
        on_stage = kwargs["on_stage"]
        on_stage("2_EXECUTOR", "Running slow step...")
        started_flag.set()
        while not cancel_ev.is_set():
            time.sleep(0.02)
        raise RuntimeError("INTERRUPTED_BY_ESC")

    studio = StudioApplication(ws, ask_runner=_slow_runner)
    resp = studio.dispatch_request(
        "POST",
        "/api/ask/start",
        headers={"X-IRH-Token": studio.session_token},
        body=b'{"question":"slow question"}',
    )
    assert resp.status_code == 202
    job_id = json.loads(resp.body.decode("utf-8"))["job_id"]
    assert started_flag.wait(timeout=5.0)

    cancel_resp = studio.dispatch_request(
        "POST",
        "/api/ask/cancel",
        headers={"X-IRH-Token": studio.session_token},
        body=json.dumps({"job_id": job_id}).encode("utf-8"),
    )
    assert cancel_resp.status_code == 200
    events = _collect_sse(studio, job_id)
    assert any(e["event"] == "cancelled" for e in events)
    job = studio.jobs.get_job(job_id)
    assert job is not None and job.thread is not None
    job.thread.join(timeout=5.0)
    assert not job.thread.is_alive()


def test_studio_upload_domain_settings_catalog_and_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _make_workspace(tmp_path)
    user_cfg_path = tmp_path / "isolated_user_config.json"
    monkeypatch.setenv("IRH_CLI_CONFIG_PATH", str(user_cfg_path))

    studio = StudioApplication(ws)
    token = studio.session_token

    # Upload txt & csv
    for fname, body in (
        ("notes.txt", b"SK Hynix HBM3E mass production update."),
        ("metrics.csv", b"period,wafer_kwspm\nCY2026Q1,45\nCY2026Q2,52\n"),
    ):
        up = studio.dispatch_request(
            "POST",
            "/api/materials/upload",
            headers={"X-IRH-Token": token, "X-IRH-Filename": fname},
            body=body,
        )
        assert up.status_code == 200, up.body.decode("utf-8")

    mats = json.loads(studio.dispatch_request("GET", "/api/materials").body.decode("utf-8"))
    assert mats["total"] == 2

    # Switch domain
    sw = studio.dispatch_request(
        "POST",
        "/api/domain/switch",
        headers={"X-IRH-Token": token},
        body=b'{"domain_id":"patent-tech-dd"}',
    )
    assert sw.status_code == 200
    boot = json.loads(studio.dispatch_request("GET", "/api/studio/bootstrap").body.decode("utf-8"))
    assert boot["active_domain"]["domain_id"] == "patent-tech-dd"
    assert set(boot["call_ledger"].keys()) == {"calls_count", "remaining_calls", "max_calls"}

    # Settings catalog (offline fallback when live=0, socket-free)
    cat = json.loads(
        studio.dispatch_request("GET", "/api/settings/catalog?live=0").body.decode("utf-8")
    )
    assert "codex" in cat["providers"]
    assert len(cat["providers"]["codex"]["models"]) >= 1
    assert cat["providers"]["codex"]["is_live"] is False
    assert cat["summary"]["live_total"] == 0

    # Settings update writes workspace override ONLY
    upd = studio.dispatch_request(
        "POST",
        "/api/settings/update",
        headers={"X-IRH-Token": token},
        body=json.dumps(
            {
                "executor_provider": "ollama",
                "executor_model": "qwen2.5:14b",
                "default_max_calls": 9,
            }
        ).encode("utf-8"),
    )
    assert upd.status_code == 200
    assert (ws / "irh_cli_config.json").is_file()
    assert not user_cfg_path.exists()
    upd_data = json.loads(upd.body.decode("utf-8"))
    assert upd_data["config"]["executor"]["provider"] == "ollama"
    assert upd_data["config"]["tui"]["default_max_calls"] == 9

    # Export current workspace HTML (written to ws.parent)
    exp = studio.dispatch_request(
        "POST",
        "/api/export/html",
        headers={"X-IRH-Token": token},
        body=b"{}",
    )
    assert exp.status_code == 200
    exp_data = json.loads(exp.body.decode("utf-8"))
    out_file = Path(exp_data["output_path"])
    assert out_file.is_file()
    assert out_file.parent == ws.parent

    dl = studio.dispatch_request("GET", "/api/export/html/download")
    assert dl.status_code == 200
    assert "text/html" in dl.content_type

    # Scenarios & failures read endpoints
    assert studio.dispatch_request("GET", "/api/scenarios-matrix").status_code == 200
    assert studio.dispatch_request("GET", "/api/failures").status_code == 200


def test_studio_settings_catalog_live_discovery_and_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _make_workspace(tmp_path)
    calls: list[dict[str, Any]] = []

    fake_entries = [
        LiveModelEntry(
            provider="opencode",
            model="opencode/live-free-1",
            tier="free",
            source="live-sync",
            efforts=("low", "high"),
        ),
        LiveModelEntry(
            provider="openrouter",
            model="openai/gpt-live-pro",
            tier="paid",
            source="live-sync",
            efforts=("medium",),
        ),
    ]
    fake_statuses = {
        "opencode": ProviderCatalogStatus(provider="opencode", source="remote-api", model_count=1),
        "openrouter": ProviderCatalogStatus(
            provider="openrouter", source="remote-api", model_count=1
        ),
        "api": ProviderCatalogStatus(
            provider="api", source="error", model_count=0, error="offline"
        ),
    }

    def _fake_discover(**kwargs: Any) -> list[LiveModelEntry]:
        calls.append(kwargs)
        return list(fake_entries)

    monkeypatch.setattr("irh.application.web_studio.discover_live_model_catalog", _fake_discover)
    monkeypatch.setattr(
        "irh.application.web_studio.get_last_catalog_statuses",
        lambda: dict(fake_statuses),
    )

    studio = StudioApplication(ws)
    resp = studio.dispatch_request("GET", "/api/settings/catalog?refresh=1")
    assert resp.status_code == 200
    assert len(calls) == 1
    assert calls[0]["include_cli_probe"] is True
    assert calls[0]["force_refresh"] is True

    data = json.loads(resp.body.decode("utf-8"))
    assert data["summary"]["live_total"] == 2
    assert data["summary"]["free_count"] == 1
    assert data["summary"]["paid_count"] == 1
    assert data["summary"]["refreshed"] is True
    assert data["summary"]["failed_providers"] == ["api"]

    oc = data["providers"]["opencode"]
    assert oc["is_live"] is True
    assert oc["models"] == ["opencode/live-free-1"]
    assert oc["efforts_by_model"]["opencode/live-free-1"] == ["low", "high"]
    assert oc["entries"][0]["tier"] == "free"

    # Provider with no live entries falls back to builtin list
    api_info = data["providers"]["api"]
    assert api_info["is_live"] is False
    assert api_info["entries"][0]["source"] == "builtin"
    assert api_info["catalog_status"]["source"] == "error"


def test_cli_and_tui_studio_wiring(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = _make_workspace(tmp_path)
    runner = CliRunner()

    # Mutually exclusive flags
    res_conflict = runner.invoke(app, ["--workspace", str(ws), "ui", "--serve", "--studio"])
    assert res_conflict.exit_code == ExitCode.USAGE_ERROR

    # Missing workspace rejected
    res_no_ws = runner.invoke(app, ["ui", "--studio"])
    assert res_no_ws.exit_code == ExitCode.USAGE_ERROR

    # Registry includes studio option
    ui_spec = COMMAND_LOOKUP["/ui"]
    assert any(opt.value == "studio" for opt in ui_spec.arg_options)

    # TUI /ui studio startup, reuse, and clean shutdown without opening real sockets
    closed_calls: list[bool] = []
    created_ports: list[int] = []

    class _FakeStudioServer:
        server_address = ("127.0.0.1", 49152)

        def serve_forever(self) -> None:
            return

        def close_studio(self) -> None:
            closed_calls.append(True)

    def _fake_create(workspace: Path, *, host: str = "127.0.0.1", port: int = 8765) -> Any:
        del workspace, host
        created_ports.append(port)
        return _FakeStudioServer()

    opened_urls: list[str] = []
    monkeypatch.setattr("irh.application.shell.slash_commands.create_studio_http_server", _fake_create)
    monkeypatch.setattr("irh.application.shell.slash_commands.webbrowser.open", opened_urls.append)

    session = InteractiveShellSession(workspace_path=ws)
    session.handle_line("/ui studio")
    session.handle_line("/ui studio")
    assert len(created_ports) == 1  # reused on repeat call
    assert len(opened_urls) == 2
    assert opened_urls[0] == "http://127.0.0.1:49152/"

    session._stop_studio_server()
    assert closed_calls == [True]
