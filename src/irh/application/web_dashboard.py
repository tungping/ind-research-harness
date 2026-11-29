"""Local read-only Web Dashboard server and live JSON API (Direction 2).

Serves a loopback-only (127.0.0.1 / localhost / ::1) read-only HTTP server
backed strictly by SQLite ``?mode=ro`` transactions and read-only CAS lookups:
- ``GET /``: Interactive Local Read-Only Web Dashboard UI
- ``GET /api/overview``: Full workspace visualization bundle (v0..vN snapshots & graphs)
- ``GET /api/materials``: E1 saved material list (via ``browse_material(..., "list")``)
- ``GET /api/materials/show``: E1 full un-truncated material inspection (``"show"``)
- ``GET /api/materials/search``: E1 full-text casefold search across saved materials (``"search"``)
- ``GET /api/materials/diff``: E2 same-source material revision comparison (``"diff"``)
- ``GET /api/state/diff``: E3 live Canonical State version comparison (``diff_state_versions``)
- ``GET /api/reports/view``: Full immutable Daily Pulse Markdown report + dynamic A20 retraction alerts
"""

from __future__ import annotations

import difflib
import html
import json
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from irh.application.html_visualizer import (
    _read_artifact_text_preview,
    _safe_json_for_html,
    build_workspace_visualization_bundle,
)
from irh.application.material_browser import browse_material
from irh.application.state_version_diff import diff_state_versions
from irh.infrastructure.artifacts.store import ArtifactStore

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
CSP_HEADER = (
    "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
    "connect-src 'self'; img-src data:;"
)


def validate_loopback_host(host: str) -> str:
    """Ensure the dashboard server binds exclusively to a local loopback address."""
    cleaned = host.strip()
    if cleaned not in LOOPBACK_HOSTS:
        raise ValueError(f"NON_LOOPBACK_HOST_FORBIDDEN:{host}")
    return cleaned


def _read_full_report_view(workspace: Path, build_id: str) -> dict[str, Any]:
    """Read an immutable report build artifact and compute dynamic retraction alerts (?mode=ro)."""
    if not build_id or not build_id.strip():
        raise ValueError("EMPTY_BUILD_ID")
    bundle = build_workspace_visualization_bundle(workspace)
    matches = [r for r in bundle["report_builds"] if r["build_id"] == build_id]
    if not matches:
        raise ValueError(f"REPORT_BUILD_NOT_FOUND:{build_id}")
    rep = matches[0]

    db = workspace.resolve() / "state.sqlite3"
    store = ArtifactStore(workspace.resolve(), readonly=True)
    connection = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, isolation_level=None)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("BEGIN")
        full_info = _read_artifact_text_preview(
            connection,
            store,
            workspace.resolve(),
            rep["artifact_hash"],
            max_chars=500_000,
        )
    finally:
        if connection.in_transaction:
            connection.rollback()
        connection.close()

    return {
        "status": "OK",
        "build_id": rep["build_id"],
        "window": rep["window"],
        "state_version": rep["state_version"],
        "artifact_hash": rep["artifact_hash"],
        "has_correction_alert": rep["has_correction_alert"],
        "post_publication_retractions": rep["post_publication_retractions"],
        "content": full_info["preview"],
    }


def _enrich_material_result(workspace: Path, res: dict[str, Any]) -> dict[str, Any]:
    """Populate fallback full UTF-8 text when legacy ingest uses non-saved-content media types."""
    ws_root = workspace.resolve()
    db = ws_root / "state.sqlite3"
    store = ArtifactStore(ws_root, readonly=True)
    connection = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, isolation_level=None)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("BEGIN")
        if res.get("operation") == "diff":
            comp_body = (res.get("components") or {}).get("body") or {}
            old_item = res.get("old") or {}
            new_item = res.get("new") or {}
            if (
                comp_body.get("status") == "UNAVAILABLE"
                and not old_item.get("issues")
                and not new_item.get("issues")
                and old_item.get("body_status") == "UNSUPPORTED_OR_METADATA_ONLY"
                and new_item.get("body_status") == "UNSUPPORTED_OR_METADATA_ONLY"
            ):
                old_info = _read_artifact_text_preview(
                    connection, store, ws_root, old_item.get("normalized_hash"), max_chars=500_000
                )
                new_info = _read_artifact_text_preview(
                    connection, store, ws_root, new_item.get("normalized_hash"), max_chars=500_000
                )
                if old_info["available"] and new_info["available"]:
                    left = old_info["preview"]
                    right = new_info["preview"]
                    diff_lines = list(
                        difflib.unified_diff(
                            left.splitlines(keepends=True),
                            right.splitlines(keepends=True),
                            fromfile=str(old_item.get("snapshot_id") or "old"),
                            tofile=str(new_item.get("snapshot_id") or "new"),
                        )
                    )
                    res["components"]["body"] = {
                        "status": "NO_CHANGE" if left == right else "CHANGED",
                        "unified_diff": "".join(diff_lines),
                    }
            return res

        items = res.get("items")
        if not isinstance(items, list):
            return res
        for item in items:
            if (
                item.get("body") is None
                and not item.get("issues")
                and item.get("body_status") == "UNSUPPORTED_OR_METADATA_ONLY"
            ):
                info = _read_artifact_text_preview(
                    connection, store, ws_root, item.get("normalized_hash"), max_chars=500_000
                )
                if info["available"] and info["preview"]:
                    item["body"] = info["preview"]
                    item["snippet"] = info["preview"][:240]
                    item["body_status"] = "LEGACY_TEXT_PREVIEW"
        if res.get("operation") == "search" and not items and res.get("query"):
            q = str(res["query"]).casefold()
            src_filter = res.get("source_id")
            rows = connection.execute(
                "SELECT s.*, src.publisher, src.canonical_locator "
                "FROM source_snapshots s JOIN sources src ON s.source_id = src.source_id "
                "ORDER BY s.acquired_at DESC, s.snapshot_id ASC"
            ).fetchall()
            fallback_items: list[dict[str, Any]] = []
            for row in rows:
                if src_filter and row["source_id"] != src_filter:
                    continue
                info = _read_artifact_text_preview(
                    connection, store, ws_root, row["normalized_hash"], max_chars=500_000
                )
                text = info["preview"]
                if info["available"] and q in text.casefold():
                    fallback_items.append(
                        {
                            "snapshot_id": row["snapshot_id"],
                            "source_id": row["source_id"],
                            "publisher": row["publisher"],
                            "canonical_locator": row["canonical_locator"],
                            "published_at": row["published_at"],
                            "acquired_at": row["acquired_at"],
                            "normalized_hash": row["normalized_hash"],
                            "body_status": "LEGACY_TEXT_PREVIEW",
                            "body": text,
                            "snippet": text[:240],
                        }
                    )
            res["items"] = fallback_items
            res["total"] = len(fallback_items)
            res["returned"] = len(fallback_items)
        return res
    finally:
        if connection.in_transaction:
            connection.rollback()
        connection.close()


class DashboardApplication:
    """Read-only HTTP dispatcher over a target IRH workspace."""

    def __init__(self, workspace: Path | None, *, title: str | None = None) -> None:
        if workspace is None:
            raise ValueError("EXPLICIT_EXISTING_WORKSPACE_REQUIRED")
        self.workspace = workspace.resolve()
        self.title = title
        # Validate workspace upfront via a read-only bundle build
        build_workspace_visualization_bundle(self.workspace)

    def dispatch_get(self, path_and_query: str) -> tuple[int, str, bytes]:
        """Dispatch a read-only GET request and return (status_code, content_type, body_bytes)."""
        parsed = urlparse(path_and_query)
        route = parsed.path
        params = parse_qs(parsed.query, keep_blank_values=True)

        def _first(key: str, default: str | None = None) -> str | None:
            vals = params.get(key)
            return vals[0] if vals else default

        try:
            if route in {"/", "/index.html"}:
                bundle = build_workspace_visualization_bundle(self.workspace)
                html_doc = render_dashboard_html(bundle, title=self.title)
                return 200, "text/html; charset=utf-8", html_doc.encode("utf-8")

            if route == "/api/overview":
                bundle = build_workspace_visualization_bundle(self.workspace)
                return (
                    200,
                    "application/json; charset=utf-8",
                    json.dumps(bundle, ensure_ascii=False, sort_keys=True).encode("utf-8"),
                )

            if route == "/api/materials":
                source_id = _first("source_id") or None
                limit = int(_first("limit", "50") or "50")
                offset = int(_first("offset", "0") or "0")
                res = _enrich_material_result(
                    self.workspace,
                    browse_material(
                        self.workspace,
                        "list",
                        source_id=source_id,
                        limit=limit,
                        offset=offset,
                    ),
                )
                return (
                    200,
                    "application/json; charset=utf-8",
                    json.dumps(res, ensure_ascii=False, sort_keys=True).encode("utf-8"),
                )

            if route == "/api/materials/show":
                snapshot_id = _first("snapshot_id")
                if not snapshot_id:
                    raise ValueError("SNAPSHOT_ID_REQUIRED")
                res = _enrich_material_result(
                    self.workspace,
                    browse_material(
                        self.workspace,
                        "show",
                        snapshot_id=snapshot_id,
                    ),
                )
                return (
                    200,
                    "application/json; charset=utf-8",
                    json.dumps(res, ensure_ascii=False, sort_keys=True).encode("utf-8"),
                )

            if route == "/api/materials/search":
                query = _first("query")
                source_id = _first("source_id") or None
                limit = int(_first("limit", "50") or "50")
                offset = int(_first("offset", "0") or "0")
                res = _enrich_material_result(
                    self.workspace,
                    browse_material(
                        self.workspace,
                        "search",
                        query=query,
                        source_id=source_id,
                        limit=limit,
                        offset=offset,
                    ),
                )
                return (
                    200,
                    "application/json; charset=utf-8",
                    json.dumps(res, ensure_ascii=False, sort_keys=True).encode("utf-8"),
                )

            if route == "/api/materials/diff":
                from_snap = _first("from_snapshot_id")
                to_snap = _first("to_snapshot_id")
                if not from_snap or not to_snap:
                    raise ValueError("BOTH_SNAPSHOT_IDS_REQUIRED")
                res = _enrich_material_result(
                    self.workspace,
                    browse_material(
                        self.workspace,
                        "diff",
                        snapshot_id=from_snap,
                        new_snapshot_id=to_snap,
                    ),
                )
                return (
                    200,
                    "application/json; charset=utf-8",
                    json.dumps(res, ensure_ascii=False, sort_keys=True).encode("utf-8"),
                )

            if route == "/api/state/diff":
                from_raw = _first("from_version")
                to_raw = _first("to_version")
                if from_raw is None or to_raw is None:
                    raise ValueError("FROM_AND_TO_VERSION_REQUIRED")
                res = diff_state_versions(
                    self.workspace,
                    from_version=int(from_raw),
                    to_version=int(to_raw),
                )
                return (
                    200,
                    "application/json; charset=utf-8",
                    json.dumps(res, ensure_ascii=False, sort_keys=True).encode("utf-8"),
                )

            if route == "/api/reports/view":
                build_id = _first("build_id") or ""
                res = _read_full_report_view(self.workspace, build_id)
                return (
                    200,
                    "application/json; charset=utf-8",
                    json.dumps(res, ensure_ascii=False, sort_keys=True).encode("utf-8"),
                )

            not_found = {"status": "NOT_FOUND", "error": f"Unknown route: {route}"}
            return (
                404,
                "application/json; charset=utf-8",
                json.dumps(not_found, ensure_ascii=False).encode("utf-8"),
            )
        except (ValueError, OSError, sqlite3.Error) as exc:
            err_payload = {"status": "REJECTED", "error": str(exc)}
            return (
                400,
                "application/json; charset=utf-8",
                json.dumps(err_payload, ensure_ascii=False).encode("utf-8"),
            )


def create_dashboard_http_server(
    workspace: Path,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    title: str | None = None,
) -> ThreadingHTTPServer:
    """Create a loopback-bound ThreadingHTTPServer serving the read-only Web Dashboard."""
    validated_host = validate_loopback_host(host)
    if isinstance(port, bool) or not isinstance(port, int) or not (0 <= port <= 65535):
        raise ValueError("INVALID_PORT")

    app_instance = DashboardApplication(workspace, title=title)

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            code, content_type, data = app_instance.dispatch_get(self.path)
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Content-Security-Policy", CSP_HEADER)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_HEAD(self) -> None:
            code, content_type, data = app_instance.dispatch_get(self.path)
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Content-Security-Policy", CSP_HEADER)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()

        def _reject_mutation_method(self) -> None:
            body = json.dumps(
                {
                    "status": "REJECTED",
                    "error": "READ_ONLY_DASHBOARD_METHOD_NOT_ALLOWED",
                }
            ).encode("utf-8")
            self.send_response(405)
            self.send_header("Allow", "GET, HEAD")
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_POST = _reject_mutation_method
        do_PUT = _reject_mutation_method
        do_DELETE = _reject_mutation_method
        do_PATCH = _reject_mutation_method

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    return ThreadingHTTPServer((validated_host, port), _Handler)


def render_dashboard_html(
    initial_bundle: dict[str, Any],
    *,
    title: str | None = None,
) -> str:
    """Render the interactive Local Read-Only Web Dashboard HTML application."""
    ws = initial_bundle["workspace"]
    page_title = title or (
        f"IRH Local Read-Only Web Dashboard — {ws['topic_id']} (v{ws['current_state_version']})"
    )
    escaped_title = html.escape(page_title, quote=True)
    embedded_json = _safe_json_for_html(initial_bundle)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="{CSP_HEADER}">
<title>{escaped_title}</title>
<style>
:root {{
  --bg: #0b1120;
  --surface: #162032;
  --surface-2: #1f2d46;
  --border: #334155;
  --fg: #f8fafc;
  --muted: #94a3b8;
  --accent: #38bdf8;
  --success: #22c55e;
  --warning: #f59e0b;
  --danger: #ef4444;
  --purple: #a855f7;
  --font: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
  --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
}}
* {{ box-sizing: border-box; }}
body {{
  margin: 0;
  background: var(--bg);
  color: var(--fg);
  font-family: var(--font);
  font-size: 14px;
  line-height: 1.5;
}}
.banner {{
  background: rgba(34, 197, 94, 0.12);
  border-bottom: 1px solid rgba(34, 197, 94, 0.4);
  padding: 9px 24px;
  font-size: 12.5px;
  color: #bbf7d0;
  display: flex;
  justify-content: space-between;
  align-items: center;
  flex-wrap: wrap;
  gap: 12px;
}}
.header {{
  padding: 16px 24px;
  background: var(--surface);
  border-bottom: 1px solid var(--border);
  display: flex;
  justify-content: space-between;
  align-items: center;
  flex-wrap: wrap;
  gap: 16px;
}}
.header h1 {{ margin: 0 0 5px 0; font-size: 20px; font-weight: 600; }}
.meta-row {{ display: flex; flex-wrap: wrap; gap: 10px; color: var(--muted); font-size: 12.5px; align-items: center; }}
.badge {{
  display: inline-flex;
  align-items: center;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 11.5px;
  font-weight: 600;
  font-family: var(--mono);
  border: 1px solid transparent;
}}
.badge-active {{ background: rgba(34, 197, 94, 0.16); color: #86efac; border-color: rgba(34, 197, 94, 0.4); }}
.badge-retracted {{ background: rgba(239, 68, 68, 0.16); color: #fca5a5; border-color: rgba(239, 68, 68, 0.45); }}
.badge-warning {{ background: rgba(245, 158, 11, 0.16); color: #fcd34d; border-color: rgba(245, 158, 11, 0.45); }}
.badge-info {{ background: rgba(56, 189, 248, 0.16); color: #7dd3fc; border-color: rgba(56, 189, 248, 0.4); }}
.badge-purple {{ background: rgba(168, 85, 247, 0.16); color: #d8b4fe; border-color: rgba(168, 85, 247, 0.4); }}
.kpi-strip {{
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
  gap: 12px;
  padding: 14px 24px;
  border-bottom: 1px solid var(--border);
}}
.kpi-card {{ background: var(--surface); border: 1px solid var(--border); border-radius: 8px; padding: 11px 14px; }}
.kpi-label {{ color: var(--muted); font-size: 11px; text-transform: uppercase; }}
.kpi-val {{ font-size: 21px; font-weight: 700; margin-top: 3px; font-family: var(--mono); }}
.kpi-sub {{ color: var(--muted); font-size: 11.5px; margin-top: 2px; }}
.tabs {{
  display: flex;
  gap: 6px;
  padding: 10px 24px 0 24px;
  background: var(--surface);
  border-bottom: 1px solid var(--border);
  overflow-x: auto;
}}
.tab-btn {{
  background: transparent;
  color: var(--muted);
  border: none;
  border-bottom: 2px solid transparent;
  padding: 10px 14px;
  font-size: 13.5px;
  font-weight: 600;
  cursor: pointer;
  white-space: nowrap;
}}
.tab-btn.active {{ color: var(--accent); border-bottom-color: var(--accent); }}
.main-layout {{
  display: grid;
  grid-template-columns: 1fr 400px;
  gap: 18px;
  padding: 20px 24px;
  align-items: start;
}}
@media (max-width: 1120px) {{ .main-layout {{ grid-template-columns: 1fr; }} }}
.panel {{
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 16px;
  margin-bottom: 16px;
}}
.panel h2 {{
  margin: 0 0 12px 0;
  font-size: 15.5px;
  font-weight: 600;
  display: flex;
  justify-content: space-between;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}}
.controls-bar {{
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  align-items: center;
  padding: 10px 12px;
  background: var(--surface-2);
  border: 1px solid var(--border);
  border-radius: 6px;
  margin-bottom: 12px;
}}
select, input[type="text"] {{
  background: var(--bg);
  color: var(--fg);
  border: 1px solid var(--border);
  border-radius: 5px;
  padding: 6px 10px;
  font-size: 13px;
  font-family: var(--mono);
}}
.btn {{
  background: var(--surface-2);
  color: var(--fg);
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 6px 12px;
  font-size: 13px;
  font-weight: 600;
  cursor: pointer;
}}
.btn:hover {{ border-color: var(--accent); color: var(--accent); }}
table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
th, td {{ text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--border); vertical-align: top; }}
th {{ color: var(--muted); font-size: 11.5px; text-transform: uppercase; background: rgba(15, 23, 42, 0.4); }}
tr.clickable-row {{ cursor: pointer; }}
tr.clickable-row:hover {{ background: rgba(56, 189, 248, 0.08); }}
.mono {{ font-family: var(--mono); font-size: 12px; overflow-wrap: anywhere; }}
.svg-wrap {{ width: 100%; overflow-x: auto; background: #080d1a; border: 1px solid var(--border); border-radius: 8px; padding: 8px; }}
pre.code-block {{
  background: #080d1a;
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 10px 12px;
  font-family: var(--mono);
  font-size: 12px;
  overflow-x: auto;
  white-space: pre-wrap;
  word-break: break-word;
  margin: 6px 0;
  max-height: 440px;
  overflow-y: auto;
}}
.hidden {{ display: none !important; }}
</style>
</head>
<body>

<div class="banner">
  <div>
    <strong>本地只读实时看板 (LOCAL READ-ONLY WEB DASHBOARD ?mode=ro):</strong>
    <span id="dash-disclaimer"></span>
  </div>
  <div class="mono" id="dash-scope"></div>
</div>

<div class="header">
  <div>
    <h1>{escaped_title}</h1>
    <div class="meta-row" id="dash-meta-row"></div>
  </div>
  <div class="controls-bar" style="margin:0;">
    <label for="dash-ver-select"><strong>状态版本 (State Version):</strong></label>
    <select id="dash-ver-select"></select>
    <button class="btn" id="btn-live-refresh" title="Reload live state from ?mode=ro SQLite">&#8635; 刷新实时状态 (Refresh Live State)</button>
  </div>
</div>

<div class="kpi-strip" id="dash-kpi-strip"></div>

<div class="tabs" role="tablist">
  <button class="tab-btn active" data-tab="pane-graph" role="tab">1. 证据关系图与记录列表</button>
  <button class="tab-btn" data-tab="pane-e1" role="tab">2. 原始资料库与全文搜索 (E1)</button>
  <button class="tab-btn" data-tab="pane-e2" role="tab">3. 同源资料版本对比 (E2)</button>
  <button class="tab-btn" data-tab="pane-e3" role="tab">4. 状态版本差异对比 (E3)</button>
  <button class="tab-btn" data-tab="pane-gov" role="tab">5. 历史报告与预测账本</button>
</div>

<div class="main-layout">
  <div>
    <!-- PANE 1: GRAPH & STATE OBJECTS -->
    <section id="pane-graph" class="tab-pane">
      <div class="panel">
        <h2>
          <span>四层证据关系图 (@ <span id="dash-graph-ver">v0</span>)</span>
          <span class="meta-row">
            <span class="badge badge-purple">Thesis (核心观点)</span>
            <span class="badge badge-info">Claim (具体判断)</span>
            <span class="badge badge-active">Evidence (原文引文)</span>
            <span class="badge badge-warning">SourceSnapshot (资料快照)</span>
          </span>
        </h2>
        <div class="svg-wrap" id="dash-graph-svg"></div>
      </div>

      <div class="panel">
        <h2>
          <span>当前版本记录列表</span>
          <input type="text" id="dash-obj-filter" placeholder="输入关键词筛选..." style="width:240px;">
        </h2>
        <table>
          <thead>
            <tr>
              <th>Object ID</th>
              <th>Rev</th>
              <th>Kind</th>
              <th>Validity</th>
              <th>Confidence</th>
              <th>Summary</th>
            </tr>
          </thead>
          <tbody id="dash-objects-tbody"></tbody>
        </table>
      </div>
    </section>

    <!-- PANE 2: LIVE E1 MATERIAL BROWSER & FULL-TEXT SEARCH -->
    <section id="pane-e1" class="tab-pane hidden">
      <div class="panel">
        <h2>
          <span>实时入库资料浏览与全文检索 (Live Saved Material Browser &amp; Search E1 API)</span>
          <span class="badge badge-info" id="e1-status-badge">READY</span>
        </h2>
        <div class="controls-bar">
          <label for="e1-source-select">来源 (Source):</label>
          <select id="e1-source-select"><option value="">全部来源 (All Sources)</option></select>
          <input type="text" id="e1-search-input" placeholder="输入关键词搜索标题或全文 (Search title/body)..." style="width:280px;">
          <button class="btn" id="btn-e1-search">搜索 (Search E1)</button>
          <button class="btn" id="btn-e1-reset">显示全部 (Show All)</button>
        </div>
        <table>
          <thead>
            <tr>
              <th>Snapshot ID</th>
              <th>Source / Publisher</th>
              <th>Body Status</th>
              <th>Published / Acquired</th>
              <th>Snippet / Preview (Click row for Full Text)</th>
            </tr>
          </thead>
          <tbody id="e1-materials-tbody"></tbody>
        </table>
      </div>
    </section>

    <!-- PANE 3: LIVE E2 MATERIAL REVISION DIFF -->
    <section id="pane-e2" class="tab-pane hidden">
      <div class="panel">
        <h2>
          <span>实时同源资料快照修订对比 (Live Material Revision Comparison E2 API)</span>
          <span class="badge badge-info" id="e2-status-badge">SELECT SNAPSHOTS</span>
        </h2>
        <div class="controls-bar">
          <label for="e2-old-select">旧快照 (Old):</label>
          <select id="e2-old-select"></select>
          <span>&rarr;</span>
          <label for="e2-new-select">新快照 (New):</label>
          <select id="e2-new-select"></select>
          <button class="btn" id="btn-e2-diff">执行对比 (Run E2 Diff)</button>
        </div>
        <div id="e2-diff-result-box">
          <p style="color:var(--muted);">Select two snapshots from the same source and click "Run E2 Diff" to compare raw bytes, normalized artifacts, metadata fields, and unified line diffs via <code>/api/materials/diff</code>.</p>
        </div>
      </div>
    </section>

    <!-- PANE 4: LIVE E3 STATE VERSION DIFF -->
    <section id="pane-e3" class="tab-pane hidden">
      <div class="panel">
        <h2>
          <span>实时规范状态版本对比器 (Live Canonical State Version Comparator E3 API)</span>
          <span class="badge badge-info" id="e3-status-badge"></span>
        </h2>
        <div class="controls-bar">
          <label for="e3-from-select">起始版本 (From):</label>
          <select id="e3-from-select"></select>
          <span>&rarr;</span>
          <label for="e3-to-select">目标版本 (To):</label>
          <select id="e3-to-select"></select>
          <button class="btn" id="btn-e3-diff">对比版本 (Compare Versions)</button>
        </div>
        <div id="e3-summary-bar" class="meta-row" style="margin-bottom:12px;"></div>
        <table>
          <thead>
            <tr>
              <th>Object ID</th>
              <th>Kind</th>
              <th>Primary Change</th>
              <th>Revision</th>
              <th>Validity</th>
              <th>Summary &amp; Field Changes</th>
            </tr>
          </thead>
          <tbody id="e3-changes-tbody"></tbody>
        </table>
      </div>
    </section>

    <!-- PANE 5: REPORTS & GOVERNANCE -->
    <section id="pane-gov" class="tab-pane hidden">
      <div class="panel">
        <h2><span>不可变历史报告与全文阅读器 (Immutable Reports &amp; Live Reader — 点击行查看全文)</span></h2>
        <table>
          <thead>
            <tr>
              <th>Build ID</th>
              <th>Window</th>
              <th>State Ver</th>
              <th>Post-Publication Status</th>
              <th>Artifact SHA-256</th>
            </tr>
          </thead>
          <tbody id="gov-reports-tbody"></tbody>
        </table>
      </div>

      <div class="panel">
        <h2><span>WP3 失败归因六分类与 WP1 预测台账 (Failure Attribution &amp; Forecast Ledger)</span></h2>
        <div id="gov-failure-grid" class="kpi-strip" style="padding:0 0 12px 0; border:none;"></div>
        <table>
          <thead>
            <tr>
              <th>Forecast ID</th>
              <th>Rev</th>
              <th>Status</th>
              <th>Scoreability</th>
              <th>Horizon End</th>
              <th>Outcome Label</th>
              <th>Statement</th>
            </tr>
          </thead>
          <tbody id="gov-forecasts-tbody"></tbody>
        </table>
      </div>
    </section>
  </div>

  <!-- RIGHT INSPECTOR / FULL READER PANEL -->
  <aside class="panel" style="position:sticky; top:16px;">
    <h2>
      <span id="inspector-title">实时溯源检查与全文阅读器 (Live Inspector &amp; Reader)</span>
      <span class="badge badge-info" id="inspector-badge">Ready</span>
    </h2>
    <div id="inspector-content">
      <p style="color:var(--muted);">Click any graph node, canonical object, saved material snapshot, or report build row to inspect its full un-truncated content and lineage via the local read-only API.</p>
    </div>
  </aside>
</div>

<script id="irh-initial-dashboard-bundle" type="application/json">{embedded_json}</script>
<script>
(function() {{
  "use strict";
  let BUNDLE = JSON.parse(document.getElementById("irh-initial-dashboard-bundle").textContent);
  let currentVer = BUNDLE.workspace.current_state_version;
  let selectedId = null;

  function esc(v) {{
    if (v === null || v === undefined) return "";
    return String(v)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }}

  function valBadge(v) {{
    const s = String(v || "unknown");
    if (s === "active") return '<span class="badge badge-active">active</span>';
    if (s === "retracted" || s === "invalidated") return '<span class="badge badge-retracted">' + esc(s) + '</span>';
    return '<span class="badge badge-warning">' + esc(s) + '</span>';
  }}

  function initHeaderAndSelectors() {{
    const ws = BUNDLE.workspace;
    document.getElementById("dash-disclaimer").textContent =
      "本地只读看板连接 SQLite (?mode=ro)，零写入、零外部调用、不构成任何投资或交易建议。 | " +
      BUNDLE.governance_notice.non_trading_disclaimer;
    document.getElementById("dash-scope").textContent = BUNDLE.governance_notice.scope_statement;
    document.getElementById("dash-meta-row").innerHTML = [
      '<span>工作区 (Workspace): <strong class="mono">' + esc(ws.workspace_id) + '</strong></span>',
      '<span>研究主题 (Topic): <strong class="mono">' + esc(ws.topic_id) + '</strong></span>',
      '<span>模式 (Mode): <span class="badge badge-info">' + esc(ws.mode) + '</span></span>',
      '<span>最新状态 (Head): <strong class="mono">v' + esc(ws.current_state_version) + '</strong></span>'
    ].join(" &bull; ");

    const sum = BUNDLE.summary;
    const kpis = [
      {{ label: "当前状态版本 (State Head)", val: "v" + sum.current_state_version, sub: sum.total_commits + " 次提交 (commits)" }},
      {{ label: "有效对象 (Active Objects)", val: sum.active_objects + " / " + sum.total_objects, sub: sum.invalidated_or_review_objects + " 个已撤回/替代 (retracted/superseded)" }},
      {{ label: "入库资料快照 (Saved Snapshots)", val: sum.snapshot_count, sub: sum.source_count + " 个来源 (sources)" }},
      {{ label: "报告产物 (Report Builds)", val: sum.report_build_count, sub: sum.report_correction_alert_count + " 条撤回告警 (retraction alerts)" }},
      {{ label: "预登记预测 (Forecasts)", val: sum.forecast_count, sub: "SAMPLE_READY = false" }}
    ];
    document.getElementById("dash-kpi-strip").innerHTML = kpis.map(function(k) {{
      return '<div class="kpi-card"><div class="kpi-label">' + esc(k.label) + '</div><div class="kpi-val">' + esc(k.val) + '</div><div class="kpi-sub">' + esc(k.sub) + '</div></div>';
    }}).join("");

    const verSel = document.getElementById("dash-ver-select");
    const e3From = document.getElementById("e3-from-select");
    const e3To = document.getElementById("e3-to-select");
    verSel.innerHTML = "";
    e3From.innerHTML = "";
    e3To.innerHTML = "";
    for (let v = 0; v <= ws.current_state_version; v++) {{
      const opt = '<option value="' + v + '">v' + v + '</option>';
      verSel.insertAdjacentHTML("beforeend", opt);
      e3From.insertAdjacentHTML("beforeend", opt);
      e3To.insertAdjacentHTML("beforeend", opt);
    }}
    verSel.value = String(currentVer);
    e3From.value = "0";
    e3To.value = String(ws.current_state_version);

    // Populate E1 source selector and E2 snapshot selectors
    const srcSel = document.getElementById("e1-source-select");
    srcSel.innerHTML = '<option value="">All Sources</option>';
    (BUNDLE.materials.sources || []).forEach(function(src) {{
      srcSel.insertAdjacentHTML("beforeend", '<option value="' + esc(src.source_id) + '">' + esc(src.publisher) + ' (' + esc(src.source_id.slice(0, 10)) + '…)</option>');
    }});

    const e2Old = document.getElementById("e2-old-select");
    const e2New = document.getElementById("e2-new-select");
    e2Old.innerHTML = "";
    e2New.innerHTML = "";
    (BUNDLE.materials.snapshots || []).forEach(function(s) {{
      const opt = '<option value="' + esc(s.snapshot_id) + '">' + esc(s.snapshot_id.slice(0, 12)) + '… — ' + esc(s.publisher) + ' (' + esc(s.published_at) + ')</option>';
      e2Old.insertAdjacentHTML("beforeend", opt);
      e2New.insertAdjacentHTML("beforeend", opt);
    }});
    if ((BUNDLE.materials.snapshots || []).length >= 2) {{
      e2New.selectedIndex = 1;
    }}
  }}

  function renderGraphAndObjects() {{
    document.getElementById("dash-graph-ver").textContent = "v" + currentVer;
    const snap = BUNDLE.version_snapshots[String(currentVer)];
    const svgBox = document.getElementById("dash-graph-svg");
    if (!snap || !snap.graph || !snap.graph.nodes.length) {{
      svgBox.innerHTML = '<div style="padding:24px; text-align:center; color:var(--muted);">No objects at v' + esc(currentVer) + '.</div>';
    }} else {{
      const g = snap.graph;
      const nodeMap = {{}};
      g.nodes.forEach(function(n) {{ nodeMap[n.node_id] = n; }});
      let svg = '<svg viewBox="0 0 920 500" width="100%" height="420" xmlns="http://www.w3.org/2000/svg">';
      g.edges.forEach(function(e) {{
        const src = nodeMap[e.owner_id], tgt = nodeMap[e.target_id];
        if (!src || !tgt) return;
        const stroke = e.relation === "contradicts" ? "#ef4444" : (e.is_provenance ? "#64748b" : "#22c55e");
        const dash = e.relation === "contradicts" ? 'stroke-dasharray="6 4"' : (e.is_provenance ? 'stroke-dasharray="3 3"' : '');
        const x1 = src.x, y1 = src.y + 22, x2 = tgt.x, y2 = tgt.y - 24;
        const midX = (x1 + x2) / 2, midY = (y1 + y2) / 2;
        svg += '<path d="M ' + x1 + ' ' + y1 + ' C ' + x1 + ' ' + midY + ', ' + x2 + ' ' + midY + ', ' + x2 + ' ' + y2 + '" fill="none" stroke="' + stroke + '" stroke-width="2" ' + dash + '/>';
        svg += '<text x="' + midX + '" y="' + (midY - 4) + '" fill="' + stroke + '" font-size="10" text-anchor="middle" font-family="monospace">' + esc(e.relation) + '</text>';
      }});
      g.nodes.forEach(function(n) {{
        let fill = "#1e293b", stroke = "#38bdf8";
        if (n.validity === "retracted") {{ fill = "#3b181e"; stroke = "#ef4444"; }}
        else if (n.kind === "thesis") {{ stroke = "#a855f7"; }}
        else if (n.kind === "evidence") {{ stroke = "#22c55e"; }}
        else if (n.kind === "source_snapshot" || n.kind === "source") {{ stroke = "#f59e0b"; }}
        const w = 180, h = 44, rx = n.x - w / 2, ry = n.y - h / 2;
        const shortLabel = n.label.length > 18 ? n.label.slice(0, 8) + "…" + n.label.slice(-6) : n.label;
        const shortSum = n.summary.length > 26 ? n.summary.slice(0, 25) + "…" : n.summary;
        svg += '<g class="dash-node" data-id="' + esc(n.node_id) + '" style="cursor:pointer;">';
        svg += '<rect x="' + rx + '" y="' + ry + '" width="' + w + '" height="' + h + '" rx="7" fill="' + fill + '" stroke="' + stroke + '" stroke-width="2"/>';
        svg += '<text x="' + n.x + '" y="' + (ry + 16) + '" fill="#f8fafc" font-size="11" font-weight="bold" text-anchor="middle" font-family="monospace">' + esc(shortLabel) + ' (r' + esc(n.revision) + ')</text>';
        svg += '<text x="' + n.x + '" y="' + (ry + 33) + '" fill="#94a3b8" font-size="10" text-anchor="middle">' + esc(shortSum) + '</text>';
        svg += '</g>';
      }});
      svg += '</svg>';
      svgBox.innerHTML = svg;
      svgBox.querySelectorAll(".dash-node").forEach(function(el) {{
        el.addEventListener("click", function() {{ inspectCanonicalObject(el.getAttribute("data-id")); }});
      }});
    }}

    const filterText = (document.getElementById("dash-obj-filter").value || "").toLowerCase();
    const tbody = document.getElementById("dash-objects-tbody");
    const objs = (snap && snap.objects) || {{}};
    const rows = Object.keys(objs).sort().filter(function(oid) {{
      const o = objs[oid];
      return !filterText || (oid + " " + o.kind + " " + o.summary).toLowerCase().indexOf(filterText) !== -1;
    }}).map(function(oid) {{
      const o = objs[oid];
      return '<tr class="clickable-row" data-id="' + esc(oid) + '">' +
        '<td class="mono"><strong>' + esc(oid) + '</strong></td>' +
        '<td class="mono">r' + esc(o.revision) + '</td>' +
        '<td class="mono">' + esc(o.kind) + '</td>' +
        '<td>' + valBadge(o.validity) + '</td>' +
        '<td class="mono">' + esc(o.confidence) + '</td>' +
        '<td>' + esc(o.summary) + '</td>' +
      '</tr>';
    }});
    tbody.innerHTML = rows.length ? rows.join("") : '<tr><td colspan="6" style="text-align:center; color:var(--muted);">No matching objects.</td></tr>';
    tbody.querySelectorAll("tr.clickable-row").forEach(function(tr) {{
      tr.addEventListener("click", function() {{ inspectCanonicalObject(tr.getAttribute("data-id")); }});
    }});
  }}

  function inspectCanonicalObject(oid) {{
    selectedId = oid;
    document.getElementById("inspector-title").textContent = "Object Inspector";
    document.getElementById("inspector-badge").textContent = oid;
    const hist = BUNDLE.object_histories[oid];
    if (!hist || !hist.length) {{
      inspectMaterialSnapshot(oid);
      return;
    }}
    const contentEl = document.getElementById("inspector-content");
    contentEl.innerHTML = hist.map(function(r) {{
      const retHtml = r.retraction_reason ? '<div style="color:#fca5a5; margin-top:4px;">Retracted: ' + esc(r.retraction_reason) + '</div>' : '';
      return '<div style="border-bottom:1px solid var(--border); padding:8px 0;">' +
        '<div class="mono"><strong>r' + esc(r.revision) + '</strong> @ v' + esc(r.state_version) + ' ' + valBadge(r.validity) + ' (conf: ' + esc(r.confidence) + ')</div>' +
        '<div style="margin-top:4px;">' + esc(r.summary) + '</div>' +
        retHtml +
      '</div>';
    }}).join("");
  }}

  async function loadE1Materials(searchQuery) {{
    const sourceId = document.getElementById("e1-source-select").value;
    const badge = document.getElementById("e1-status-badge");
    let url = "/api/materials?limit=50";
    if (searchQuery) {{
      url = "/api/materials/search?query=" + encodeURIComponent(searchQuery) + "&limit=50";
    }}
    if (sourceId) {{
      url += "&source_id=" + encodeURIComponent(sourceId);
    }}
    const resp = await fetch(url);
    const data = await resp.json();
    badge.textContent = (data.status || "OK") + " (" + (data.returned || 0) + " items)";
    const tbody = document.getElementById("e1-materials-tbody");
    const items = data.items || [];
    tbody.innerHTML = items.length ? items.map(function(m) {{
      const preview = m.snippet || (m.body ? m.body.slice(0, 200) : m.title || "");
      return '<tr class="clickable-row" data-snap="' + esc(m.snapshot_id) + '">' +
        '<td class="mono"><strong>' + esc(m.snapshot_id) + '</strong></td>' +
        '<td><strong>' + esc(m.publisher) + '</strong><br><span class="mono" style="color:var(--muted);">' + esc(m.canonical_locator) + '</span></td>' +
        '<td><span class="badge badge-info">' + esc(m.body_status) + '</span></td>' +
        '<td class="mono">pub: ' + esc(m.published_at) + '<br>acq: ' + esc(m.acquired_at) + '</td>' +
        '<td>' + esc(preview) + '</td>' +
      '</tr>';
    }}).join("") : '<tr><td colspan="5" style="text-align:center; color:var(--muted);">No materials matched.</td></tr>';

    tbody.querySelectorAll("tr.clickable-row").forEach(function(tr) {{
      tr.addEventListener("click", function() {{ inspectMaterialSnapshot(tr.getAttribute("data-snap")); }});
    }});
  }}

  async function inspectMaterialSnapshot(snapshotId) {{
    document.getElementById("inspector-title").textContent = "Full Material Reader (E1)";
    document.getElementById("inspector-badge").textContent = snapshotId;
    const contentEl = document.getElementById("inspector-content");
    const resp = await fetch("/api/materials/show?snapshot_id=" + encodeURIComponent(snapshotId));
    const data = await resp.json();
    if (!resp.ok || !data.items || !data.items.length) {{
      contentEl.innerHTML = '<p style="color:#fca5a5;">' + esc(data.error || "Snapshot not found.") + '</p>';
      return;
    }}
    const m = data.items[0];
    contentEl.innerHTML = [
      '<div class="mono"><strong>Publisher:</strong> ' + esc(m.publisher) + '</div>',
      '<div class="mono"><strong>Locator:</strong> ' + esc(m.canonical_locator) + '</div>',
      '<div class="mono"><strong>Body Status:</strong> <span class="badge badge-active">' + esc(m.body_status) + '</span></div>',
      '<div class="mono"><strong>Normalized SHA-256:</strong> ' + esc(m.normalized_hash) + '</div>',
      '<div style="margin-top:8px;"><strong>Full Verified Saved Text:</strong><pre class="code-block">' + esc(m.body || "(no text body)") + '</pre></div>'
    ].join("");
  }}

  async function runLiveE2Diff() {{
    const oldId = document.getElementById("e2-old-select").value;
    const newId = document.getElementById("e2-new-select").value;
    const badge = document.getElementById("e2-status-badge");
    const box = document.getElementById("e2-diff-result-box");
    const resp = await fetch("/api/materials/diff?from_snapshot_id=" + encodeURIComponent(oldId) + "&to_snapshot_id=" + encodeURIComponent(newId));
    const data = await resp.json();
    if (!resp.ok) {{
      badge.textContent = "REJECTED";
      badge.className = "badge badge-retracted";
      box.innerHTML = '<div style="color:#fca5a5;">E2 Diff rejected: ' + esc(data.error || "Unknown error") + '</div>';
      return;
    }}
    badge.textContent = data.status;
    badge.className = "badge badge-active";
    const comp = data.components || {{}};
    const bodyComp = comp.body || {{}};
    box.innerHTML = [
      '<div class="meta-row" style="margin-bottom:10px;">' +
        '<span class="badge badge-info">Raw Bytes: ' + esc((comp.raw || {{}}).status) + '</span>' +
        '<span class="badge badge-info">Normalized: ' + esc((comp.normalized || {{}}).status) + '</span>' +
        '<span class="badge badge-warning">Body Text: ' + esc(bodyComp.status) + '</span>' +
      '</div>',
      '<pre class="code-block">' + esc(bodyComp.unified_diff || "(Zero line differences between selected snapshots)") + '</pre>'
    ].join("");
  }}

  async function runLiveE3Diff() {{
    const fromVer = document.getElementById("e3-from-select").value;
    const toVer = document.getElementById("e3-to-select").value;
    const badge = document.getElementById("e3-status-badge");
    const sumBar = document.getElementById("e3-summary-bar");
    const tbody = document.getElementById("e3-changes-tbody");

    const resp = await fetch("/api/state/diff?from_version=" + encodeURIComponent(fromVer) + "&to_version=" + encodeURIComponent(toVer));
    const data = await resp.json();
    if (!resp.ok) {{
      badge.textContent = "REJECTED: " + (data.error || "");
      badge.className = "badge badge-retracted";
      tbody.innerHTML = "";
      return;
    }}
    badge.textContent = "v" + fromVer + " -> v" + toVer + " (" + data.change_status + ")";
    badge.className = "badge badge-active";
    const s = data.summary;
    sumBar.innerHTML = [
      '<span class="badge badge-info">Commits: ' + s.commit_count_in_range + '</span>',
      '<span class="badge badge-info">Added: ' + s.added_count + '</span>',
      '<span class="badge badge-info">Updated: ' + s.updated_count + '</span>',
      '<span class="badge badge-retracted">Retracted: ' + s.retracted_count + '</span>',
      '<span class="badge badge-warning">Superseded: ' + s.superseded_count + '</span>'
    ].join(" ");

    const changes = data.object_changes || [];
    tbody.innerHTML = changes.length ? changes.map(function(c) {{
      const oldRev = c.from ? "r" + c.from.revision : "none";
      const newRev = "r" + c.to.revision;
      return '<tr class="clickable-row" data-id="' + esc(c.object_id) + '">' +
        '<td class="mono"><strong>' + esc(c.object_id) + '</strong></td>' +
        '<td class="mono">' + esc(c.kind) + '</td>' +
        '<td class="mono">' + esc(c.primary_change) + '</td>' +
        '<td class="mono">' + esc(oldRev) + ' &rarr; ' + esc(newRev) + '</td>' +
        '<td>' + valBadge(c.to.validity) + '</td>' +
        '<td>' + esc(c.to.summary) + '</td>' +
      '</tr>';
    }}).join("") : '<tr><td colspan="6" style="text-align:center; color:var(--muted);">No changes in selected range.</td></tr>';

    tbody.querySelectorAll("tr.clickable-row").forEach(function(tr) {{
      tr.addEventListener("click", function() {{ inspectCanonicalObject(tr.getAttribute("data-id")); }});
    }});
  }}

  function renderGovernancePane() {{
    const reports = BUNDLE.report_builds || [];
    const repTbody = document.getElementById("gov-reports-tbody");
    repTbody.innerHTML = reports.length ? reports.map(function(r) {{
      const alertBadge = r.has_correction_alert
        ? '<span class="badge badge-retracted">POST-PUB RETRACTION ALERT (' + r.post_publication_retractions.length + ')</span>'
        : '<span class="badge badge-active">CLEAN</span>';
      return '<tr class="clickable-row" data-build="' + esc(r.build_id) + '">' +
        '<td class="mono"><strong>' + esc(r.build_id) + '</strong></td>' +
        '<td class="mono">' + esc(r.window) + '</td>' +
        '<td class="mono">v' + esc(r.state_version) + '</td>' +
        '<td>' + alertBadge + '</td>' +
        '<td class="mono">' + esc(r.artifact_hash.slice(0, 16)) + '…</td>' +
      '</tr>';
    }}).join("") : '<tr><td colspan="5" style="text-align:center; color:var(--muted);">No report builds.</td></tr>';

    repTbody.querySelectorAll("tr.clickable-row").forEach(function(tr) {{
      tr.addEventListener("click", async function() {{
        const buildId = tr.getAttribute("data-build");
        document.getElementById("inspector-title").textContent = "Full Report Artifact";
        document.getElementById("inspector-badge").textContent = buildId;
        const resp = await fetch("/api/reports/view?build_id=" + encodeURIComponent(buildId));
        const data = await resp.json();
        const alertHtml = data.has_correction_alert
          ? '<div style="padding:8px 10px; background:rgba(239,68,68,0.16); border:1px solid #ef4444; border-radius:6px; color:#fca5a5; margin-bottom:8px;"><strong>DYNAMIC POST-PUBLICATION RETRACTION ALERT:</strong> ' +
            data.post_publication_retractions.map(function(p) {{ return esc(p.object_id) + ' -> ' + esc(p.current_validity) + ' @ v' + esc(p.invalidated_at_version); }}).join("; ") + '</div>'
          : '';
        document.getElementById("inspector-content").innerHTML = alertHtml + '<pre class="code-block">' + esc(data.content || "") + '</pre>';
      }});
    }});

    const qaGov = BUNDLE.qa_and_governance;
    const cats = ["retrieval", "contract", "executor", "qa", "state", "policy"];
    document.getElementById("gov-failure-grid").innerHTML = cats.map(function(c) {{
      return '<div class="kpi-card"><div class="kpi-label">WP3: ' + esc(c) + '</div><div class="kpi-val">' + esc((qaGov.failure_counts_by_category || {{}})[c] || 0) + '</div></div>';
    }}).join("");

    const forecasts = qaGov.forecasts || [];
    const fTbody = document.getElementById("gov-forecasts-tbody");
    fTbody.innerHTML = forecasts.length ? forecasts.map(function(f) {{
      return '<tr class="clickable-row" data-id="' + esc(f.forecast_id) + '">' +
        '<td class="mono"><strong>' + esc(f.forecast_id) + '</strong></td>' +
        '<td class="mono">r' + esc(f.revision) + '</td>' +
        '<td class="mono">' + esc(f.status) + '</td>' +
        '<td class="mono">' + esc(f.scoreability) + '</td>' +
        '<td class="mono">' + esc(f.horizon_end) + '</td>' +
        '<td><span class="badge badge-info">' + esc(f.outcome_label) + '</span></td>' +
        '<td>' + esc(f.statement) + '</td>' +
      '</tr>';
    }}).join("") : '<tr><td colspan="7" style="text-align:center; color:var(--muted);">No Forecast Ledger items.</td></tr>';

    fTbody.querySelectorAll("tr.clickable-row").forEach(function(tr) {{
      tr.addEventListener("click", function() {{ inspectCanonicalObject(tr.getAttribute("data-id")); }});
    }});
  }}

  // Wire Controls
  document.getElementById("dash-ver-select").addEventListener("change", function(ev) {{
    currentVer = Number(ev.target.value);
    renderGraphAndObjects();
  }});
  document.getElementById("dash-obj-filter").addEventListener("input", renderGraphAndObjects);
  document.getElementById("btn-live-refresh").addEventListener("click", async function() {{
    const resp = await fetch("/api/overview");
    if (resp.ok) {{
      BUNDLE = await resp.json();
      currentVer = BUNDLE.workspace.current_state_version;
      initHeaderAndSelectors();
      renderGraphAndObjects();
      renderGovernancePane();
    }}
  }});
  document.getElementById("btn-e1-search").addEventListener("click", function() {{
    const q = document.getElementById("e1-search-input").value.trim();
    loadE1Materials(q || null);
  }});
  document.getElementById("btn-e1-reset").addEventListener("click", function() {{
    document.getElementById("e1-search-input").value = "";
    loadE1Materials(null);
  }});
  document.getElementById("e1-source-select").addEventListener("change", function() {{
    const q = document.getElementById("e1-search-input").value.trim();
    loadE1Materials(q || null);
  }});
  document.getElementById("btn-e2-diff").addEventListener("click", runLiveE2Diff);
  document.getElementById("btn-e3-diff").addEventListener("click", runLiveE3Diff);

  document.querySelectorAll(".tab-btn").forEach(function(btn) {{
    btn.addEventListener("click", function() {{
      document.querySelectorAll(".tab-btn").forEach(function(b) {{ b.classList.remove("active"); }});
      document.querySelectorAll(".tab-pane").forEach(function(p) {{ p.classList.add("hidden"); }});
      btn.classList.add("active");
      const pane = document.getElementById(btn.getAttribute("data-tab"));
      if (pane) pane.classList.remove("hidden");
    }});
  }});

  initHeaderAndSelectors();
  renderGraphAndObjects();
  loadE1Materials(null);
  runLiveE3Diff();
  renderGovernancePane();
}})();
</script>
</body>
</html>
"""
