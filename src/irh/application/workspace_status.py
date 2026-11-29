"""Read-only workspace status overview (v0.5 Porcelain 'irh status')."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from irh.application.cli_config import load_effective_cli_config
from irh.application.workspace import load_workspace_config
from irh.infrastructure.executors.call_ledger import is_real_execution_opted_in


def build_workspace_status(
    workspace_path: Path,
    *,
    resolution_source: str = "explicit",
) -> dict[str, Any]:
    """Inspect a workspace in strict read-only mode (?mode=ro) and return an overview."""
    ws = workspace_path.resolve()
    config_file = ws / "workspace.toml"
    db_file = ws / "state.sqlite3"

    if not ws.is_dir():
        raise ValueError(f"Workspace directory not found: {ws}")
    if not config_file.is_file() or not db_file.is_file():
        raise ValueError(
            f"Not an initialized IRH workspace (missing workspace.toml or state.sqlite3): {ws}"
        )

    ws_config = load_workspace_config(ws)
    uri = db_file.as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        meta_row = conn.execute(
            "SELECT workspace_id, mode, state_version, active_policy_id FROM workspace_meta LIMIT 1"
        ).fetchone()
        state_version = int(meta_row["state_version"]) if meta_row else 0
        workspace_id = str(meta_row["workspace_id"]) if meta_row else ws_config.workspace_id
        mode = str(meta_row["mode"]) if meta_row else ws_config.mode.value
        active_policy_id = (
            str(meta_row["active_policy_id"])
            if meta_row and meta_row["active_policy_id"]
            else ws_config.policy_name
        )

        commit_count = int(conn.execute("SELECT COUNT(*) FROM commits").fetchone()[0])

        # Latest revision per object_id
        rev_rows = conn.execute(
            """
            SELECT r.object_id, r.kind, r.validity
            FROM canonical_revisions r
            INNER JOIN (
                SELECT object_id, MAX(revision) AS max_rev
                FROM canonical_revisions
                GROUP BY object_id
            ) latest
            ON r.object_id = latest.object_id AND r.revision = latest.max_rev
            """
        ).fetchall()

        active_by_kind: dict[str, int] = {
            "THESIS": 0,
            "CLAIM": 0,
            "EVIDENCE": 0,
            "FALSIFIER": 0,
        }
        validity_counts: dict[str, int] = {
            "ACTIVE": 0,
            "WEAKENED": 0,
            "RETRACTED": 0,
            "SUPERSEDED": 0,
            "EXPIRED": 0,
        }
        for row in rev_rows:
            kind = str(row["kind"]).upper()
            val = str(row["validity"]).upper()
            validity_counts[val] = validity_counts.get(val, 0) + 1
            if val in ("ACTIVE", "WEAKENED"):
                active_by_kind[kind] = active_by_kind.get(kind, 0) + 1
        source_count = int(conn.execute("SELECT COUNT(*) FROM sources").fetchone()[0])
        snapshot_count = int(conn.execute("SELECT COUNT(*) FROM source_snapshots").fetchone()[0])
        artifact_count = int(conn.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0])

        run_rows = conn.execute(
            "SELECT lifecycle, resolution, COUNT(*) AS cnt FROM runs GROUP BY lifecycle, resolution"
        ).fetchall()
        runs_total = 0
        runs_committed = 0
        runs_waiting = 0
        runs_rejected = 0
        for row in run_rows:
            cnt = int(row["cnt"])
            runs_total += cnt
            lifecycle = str(row["lifecycle"] or "")
            resolution = str(row["resolution"] or "")
            if resolution == "COMMITTED":
                runs_committed += cnt
            elif lifecycle == "WAITING":
                runs_waiting += cnt
            elif resolution == "REJECTED" or lifecycle == "FAILED":
                runs_rejected += cnt

        # Forecasts summary from canonical_revisions + forecast_outcome_label run_records
        label_rows = conn.execute(
            "SELECT payload_json FROM run_records WHERE record_kind = 'forecast_outcome_label'"
        ).fetchall()
        latest_label_by_forecast: dict[str, tuple[int, str]] = {}
        for l_row in label_rows:
            try:
                l_payload = json.loads(l_row["payload_json"])
            except json.JSONDecodeError:
                continue
            if isinstance(l_payload, dict):
                fid = str(l_payload.get("forecast_id") or "")
                ver = int(l_payload.get("label_version") or l_payload.get("version") or 0)
                lbl = str(l_payload.get("outcome_label") or l_payload.get("label") or "").lower()
                if fid and ver >= latest_label_by_forecast.get(fid, (-1, ""))[0]:
                    latest_label_by_forecast[fid] = (ver, lbl)

        forecast_rows = conn.execute(
            """
            SELECT r.object_id, r.payload_json
            FROM canonical_revisions r
            INNER JOIN (
                SELECT object_id, MAX(revision) AS max_rev
                FROM canonical_revisions
                GROUP BY object_id
            ) latest
            ON r.object_id = latest.object_id AND r.revision = latest.max_rev
            WHERE UPPER(r.kind) = 'CLAIM' AND UPPER(r.validity) = 'ACTIVE'
            """
        ).fetchall()
        forecasts_total = 0
        forecasts_resolved = 0
        forecasts_unresolved = 0
        for f_row in forecast_rows:
            try:
                payload = json.loads(f_row["payload_json"])
            except json.JSONDecodeError:
                continue
            if (
                isinstance(payload, dict)
                and str(payload.get("claim_type", "")).upper() == "FORECAST"
            ):
                forecasts_total += 1
                fid = str(f_row["object_id"])
                latest_lbl = latest_label_by_forecast.get(fid, (0, ""))[1]
                fl = payload.get("forecast_ledger")
                status_str = (
                    str(fl.get("status", "UNRESOLVED")).upper()
                    if isinstance(fl, dict)
                    else "UNRESOLVED"
                )
                if latest_lbl in ("hit", "miss", "mixed") or status_str == "RESOLVED":
                    forecasts_resolved += 1
                else:
                    forecasts_unresolved += 1
    finally:
        conn.close()

    cli_cfg = load_effective_cli_config(workspace_path=ws)

    return {
        "status": "OK",
        "workspace": {
            "path": str(ws),
            "workspace_id": workspace_id,
            "topic_id": ws_config.topic_id,
            "mode": mode,
            "active_policy_id": active_policy_id,
            "resolution_source": resolution_source,
        },
        "state": {
            "state_version": state_version,
            "commit_count": commit_count,
            "total_objects": len(rev_rows),
            "active_by_kind": active_by_kind,
            "validity_counts": validity_counts,
        },
        "materials": {
            "sources": source_count,
            "snapshots": snapshot_count,
            "cas_artifacts": artifact_count,
        },
        "runs": {
            "total": runs_total,
            "committed": runs_committed,
            "waiting_review": runs_waiting,
            "rejected": runs_rejected,
        },
        "forecasts": {
            "total": forecasts_total,
            "unresolved": forecasts_unresolved,
            "resolved": forecasts_resolved,
        },
        "models": {
            "executor": cli_cfg.executor.model_dump(mode="json"),
            "reviewer": cli_cfg.reviewer.model_dump(mode="json"),
            "custom_models": cli_cfg.custom_models,
            "real_execution_opted_in": is_real_execution_opted_in(),
        },
    }
