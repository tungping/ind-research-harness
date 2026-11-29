"""Read-only single-file offline HTML interactive report generator.

Reads a workspace in a single rollback-journal SQLite read-only transaction
(?mode=ro) and renders a self-contained, zero-network-dependency interactive
HTML report covering:
1. Canonical State version evolution & E3 version-to-version diffs (v0..vN)
2. Interactive SVG Knowledge Graph & Evidence Provenance Chain
   (SourceSnapshot <- Evidence <- Claim <- Thesis / Falsifiers / CONTRADICTS)
3. Saved Materials & Multi-Snapshot Revision Diffs (E1/E2) + Report Builds with
   Dynamic Post-Publication Correction Alerts
4. 5-Stage QA Gate Trail, WP3 Failure Attribution (6 categories), and WP1
   Forecast Ledger Governance Summary (with strict SAMPLE_READY boundaries)
"""

from __future__ import annotations

import difflib
import hashlib
import html
import json
import sqlite3
from pathlib import Path
from typing import Any

from irh.application.scenario_matrix import (
    build_competing_scenarios_view,
    build_cross_period_metric_matrix,
)
from irh.application.state_version_diff import (
    _link_identity,
    _load_validated_revisions_and_links,
    _payload_diff,
    _snapshot_at_version,
    _validate_and_load_commits,
)
from irh.application.workspace import load_workspace_config
from irh.contracts.canonical import ObjectKind, ValidityStatus
from irh.domain.domain_pack import (
    DomainPack,
    DomainPackError,
    load_domain_pack,
    load_workspace_domain_pack,
)
from irh.infrastructure.artifacts.store import ArtifactStore
from irh.infrastructure.persistence.database import get_head_revision

MAX_PREVIEW_CHARS = 1200
FAILURE_CATEGORIES = ("retrieval", "contract", "executor", "qa", "state", "policy")


def _safe_json_for_html(data: Any) -> str:
    """Serialize data to JSON with HTML-sensitive characters escaped for <script> embedding."""
    raw = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return (
        raw.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _read_artifact_text_preview(
    connection: sqlite3.Connection,
    store: ArtifactStore,
    workspace: Path,
    sha256: str | None,
    *,
    max_chars: int = MAX_PREVIEW_CHARS,
) -> dict[str, Any]:
    """Safely read a UTF-8 text preview from the CAS without mutating anything."""
    if not isinstance(sha256, str) or len(sha256) != 64:
        return {"available": False, "media_type": "UNKNOWN", "byte_size": 0, "preview": ""}
    row = connection.execute(
        "SELECT sha256, relative_path, media_type, byte_size, synthetic FROM artifacts WHERE sha256 = ?",
        (sha256,),
    ).fetchone()
    if row is None:
        return {"available": False, "media_type": "UNKNOWN", "byte_size": 0, "preview": ""}
    raw_bytes: bytes | None = None
    try:
        raw_bytes = store.retrieve(sha256)
    except Exception:
        rel_path = row["relative_path"]
        if isinstance(rel_path, str) and rel_path and not Path(rel_path).is_absolute():
            ws_root = workspace.resolve()
            candidate = ws_root / rel_path
            try:
                resolved = candidate.resolve(strict=True)
                if (
                    resolved.is_relative_to(ws_root)
                    and resolved.is_file()
                    and not candidate.is_symlink()
                ):
                    data = resolved.read_bytes()
                    if hashlib.sha256(data).hexdigest() == sha256:
                        raw_bytes = data
            except Exception:
                raw_bytes = None
    if raw_bytes is None:
        return {
            "available": False,
            "media_type": row["media_type"],
            "byte_size": row["byte_size"],
            "preview": "",
        }
    text = raw_bytes.decode("utf-8", errors="replace")
    # If saved-content envelope JSON, extract readable body text if present
    if row["media_type"] == "application/json":
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict) and isinstance(parsed.get("body_text"), str):
                text = parsed["body_text"]
        except Exception:
            pass
    cleaned = text.strip()
    truncated = len(cleaned) > max_chars
    return {
        "available": True,
        "media_type": row["media_type"],
        "byte_size": len(raw_bytes),
        "synthetic": bool(row["synthetic"]),
        "truncated": truncated,
        "preview": cleaned[:max_chars] + ("…" if truncated else ""),
    }


def _build_version_graph(
    snapshot: dict[str, Any],
    snapshots_by_id: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Compute a deterministic layered provenance graph for a state version snapshot."""
    objects: dict[str, dict[str, Any]] = snapshot["objects"]
    links: list[dict[str, Any]] = snapshot["links"]

    # Layer assignment:
    # Layer 0: thesis
    # Layer 1: claim / open_question / entity / metric / event / context_slice
    # Layer 2: evidence
    # Layer 3: source_snapshot (referenced by evidence)
    nodes: list[dict[str, Any]] = []
    referenced_snapshot_ids: set[str] = set()
    provenance_edges: list[dict[str, Any]] = []

    for oid in sorted(objects):
        obj = objects[oid]
        kind = obj["kind"]
        if kind == ObjectKind.THESIS.value:
            layer = 0
        elif kind == ObjectKind.EVIDENCE.value:
            layer = 2
        elif kind in {
            ObjectKind.SOURCE_SNAPSHOT.value,
            ObjectKind.SOURCE.value,
            ObjectKind.OBSERVATION.value,
        }:
            layer = 3
        else:
            layer = 1

        payload = obj.get("payload") or {}
        falsifiers = (
            payload.get("falsifiers") if isinstance(payload.get("falsifiers"), list) else []
        )
        snap_id = (
            payload.get("snapshot_id") if isinstance(payload.get("snapshot_id"), str) else None
        )
        if snap_id:
            referenced_snapshot_ids.add(snap_id)
            provenance_edges.append(
                {
                    "edge_id": f"prov:{oid}:r{obj['revision']}->{snap_id}",
                    "owner_id": oid,
                    "owner_revision": obj["revision"],
                    "target_id": snap_id,
                    "target_revision": 1,
                    "relation": "cites_snapshot",
                    "rationale": f"Locator: {payload.get('locator', 'N/A')}",
                    "is_provenance": True,
                    "target_validity": "active" if snap_id in snapshots_by_id else "missing",
                }
            )

        nodes.append(
            {
                "node_id": oid,
                "label": oid,
                "revision": obj["revision"],
                "kind": kind,
                "layer": layer,
                "validity": obj["validity"],
                "confidence": obj["confidence"],
                "summary": obj["summary"] or oid,
                "retraction_reason": obj.get("retraction_reason"),
                "superseded_by": obj.get("superseded_by"),
                "falsifiers": falsifiers,
                "commit_id": obj["commit_id"],
                "state_version": obj["state_version"],
            }
        )

    for snap_id in sorted(referenced_snapshot_ids):
        if snap_id in objects:
            continue
        snap_info = snapshots_by_id.get(snap_id)
        publisher = snap_info["publisher"] if snap_info else "Unregistered Snapshot"
        published_at = snap_info["published_at"] if snap_info else "N/A"
        summary = (
            f"{publisher} ({published_at}) — {snap_info['canonical_locator']}"
            if snap_info
            else f"Snapshot {snap_id}"
        )
        nodes.append(
            {
                "node_id": snap_id,
                "label": snap_id,
                "revision": 1,
                "kind": "source_snapshot",
                "layer": 3,
                "validity": "active" if snap_info else "missing",
                "confidence": "high" if snap_info and not snap_info["synthetic"] else "medium",
                "summary": summary,
                "retraction_reason": None,
                "superseded_by": None,
                "falsifiers": [],
                "commit_id": None,
                "state_version": snapshot["state_version"],
            }
        )

    # Assign deterministic (x, y) coordinates per layer
    layers: dict[int, list[dict[str, Any]]] = {0: [], 1: [], 2: [], 3: []}
    for node in nodes:
        layers.setdefault(node["layer"], []).append(node)

    layer_y = {0: 70, 1: 200, 2: 330, 3: 455}
    canvas_width = 920
    for layer_idx, layer_nodes in layers.items():
        count = len(layer_nodes)
        if count == 0:
            continue
        spacing = canvas_width / (count + 1)
        for idx, node in enumerate(layer_nodes, start=1):
            node["x"] = round(spacing * idx, 1)
            node["y"] = layer_y.get(layer_idx, 200)

    edges: list[dict[str, Any]] = []
    for lnk in links:
        edges.append(
            {
                "edge_id": (
                    f"{lnk['owner_id']}:r{lnk['owner_revision']}->"
                    f"{lnk['target_id']}:r{lnk['target_revision']}:{lnk['relation']}"
                ),
                "owner_id": lnk["owner_id"],
                "owner_revision": lnk["owner_revision"],
                "target_id": lnk["target_id"],
                "target_revision": lnk["target_revision"],
                "relation": lnk["relation"],
                "rationale": lnk["rationale"],
                "is_provenance": False,
                "target_validity": lnk["target_validity_at_version"],
            }
        )
    edges.extend(provenance_edges)

    return {
        "nodes": nodes,
        "edges": edges,
        "node_count": len(nodes),
        "edge_count": len(edges),
    }


def _diff_loaded_snapshots(
    *,
    workspace_id: str,
    topic_id: str,
    current_state_version: int,
    from_version: int,
    to_version: int,
    commits_by_version: dict[int, dict[str, Any]],
    all_revisions: list[dict[str, Any]],
    version_snapshots: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Compute E3 state version diff from already-loaded snapshots within one RO transaction."""
    from_snapshot = version_snapshots[str(from_version)]
    to_snapshot = version_snapshots[str(to_version)]
    commits_in_range = [commits_by_version[v] for v in range(from_version + 1, to_version + 1)]

    revisions_in_range_by_obj: dict[str, list[dict[str, Any]]] = {}
    for rev in all_revisions:
        if from_version < rev["state_version"] <= to_version:
            revisions_in_range_by_obj.setdefault(rev["object_id"], []).append(
                {
                    "revision": rev["revision"],
                    "validity": rev["validity"],
                    "confidence": rev["confidence"],
                    "superseded_by": rev["superseded_by"],
                    "retraction_reason": rev["retraction_reason"],
                    "commit_id": rev["commit_id"],
                    "state_version": rev["state_version"],
                    "parent_version": rev["parent_version"],
                    "proposal_id": rev["proposal_id"],
                    "run_id": rev["run_id"],
                    "policy_id": rev["policy_id"],
                    "committed_at": rev["committed_at"],
                }
            )

    from_objects = from_snapshot["objects"]
    to_objects = to_snapshot["objects"]
    all_object_ids = sorted(set(from_objects) | set(to_objects))

    added_objects: list[dict[str, Any]] = []
    updated_objects: list[dict[str, Any]] = []
    validity_changed_objects: list[dict[str, Any]] = []
    retracted_objects: list[dict[str, Any]] = []
    superseded_objects: list[dict[str, Any]] = []
    unchanged_object_ids: list[str] = []
    object_changes: list[dict[str, Any]] = []

    for oid in all_object_ids:
        old_obj = from_objects.get(oid)
        new_obj = to_objects[oid]
        in_range = revisions_in_range_by_obj.get(oid, [])
        if old_obj is None:
            change_types = ["added"]
            if new_obj["validity"] == ValidityStatus.RETRACTED.value:
                change_types.append("retracted")
            elif new_obj["validity"] == ValidityStatus.SUPERSEDED.value:
                change_types.append("superseded")
            elif new_obj["validity"] != ValidityStatus.ACTIVE.value:
                change_types.append("validity_non_active")
            if len(in_range) > 1:
                change_types.append("revision_advanced")
            entry = {
                "object_id": oid,
                "kind": new_obj["kind"],
                "topic_id": new_obj["topic_id"],
                "primary_change": "added",
                "change_types": change_types,
                "from": None,
                "to": new_obj,
                "revisions_in_range": in_range,
                "field_changes": {},
                "payload_diff": _payload_diff({}, new_obj["payload"]),
            }
            added_objects.append(entry)
            object_changes.append(entry)
            if new_obj["validity"] == ValidityStatus.RETRACTED.value:
                retracted_objects.append(entry)
            elif new_obj["validity"] == ValidityStatus.SUPERSEDED.value:
                superseded_objects.append(entry)
            continue

        if old_obj["revision"] == new_obj["revision"]:
            unchanged_object_ids.append(oid)
            continue

        change_types = ["revision_advanced"]
        if old_obj["validity"] != new_obj["validity"]:
            change_types.append("validity_changed")
        if new_obj["validity"] == ValidityStatus.RETRACTED.value and (
            old_obj["validity"] != ValidityStatus.RETRACTED.value
            or old_obj["retraction_reason"] != new_obj["retraction_reason"]
        ):
            change_types.append("retracted")
        if new_obj["validity"] == ValidityStatus.SUPERSEDED.value and (
            old_obj["validity"] != ValidityStatus.SUPERSEDED.value
            or old_obj["superseded_by"] != new_obj["superseded_by"]
        ):
            change_types.append("superseded")
        if old_obj["confidence"] != new_obj["confidence"]:
            change_types.append("confidence_changed")
        if old_obj["payload"] != new_obj["payload"]:
            change_types.append("payload_changed")
        if [_link_identity(lnk) for lnk in old_obj["links"]] != [
            _link_identity(lnk) for lnk in new_obj["links"]
        ]:
            change_types.append("links_changed")

        if "retracted" in change_types:
            primary = "retracted"
        elif "superseded" in change_types:
            primary = "superseded"
        elif "validity_changed" in change_types:
            primary = "validity_changed"
        else:
            primary = "updated"

        field_changes: dict[str, dict[str, Any]] = {}
        for field in (
            "revision",
            "validity",
            "confidence",
            "superseded_by",
            "retraction_reason",
            "payload",
            "search_text",
        ):
            if old_obj[field] != new_obj[field]:
                field_changes[field] = {"from": old_obj[field], "to": new_obj[field]}

        entry = {
            "object_id": oid,
            "kind": new_obj["kind"],
            "topic_id": new_obj["topic_id"],
            "primary_change": primary,
            "change_types": change_types,
            "from": old_obj,
            "to": new_obj,
            "revisions_in_range": in_range,
            "field_changes": field_changes,
            "payload_diff": _payload_diff(old_obj["payload"], new_obj["payload"]),
        }
        object_changes.append(entry)
        if primary == "updated":
            updated_objects.append(entry)
        if "validity_changed" in change_types:
            validity_changed_objects.append(entry)
        if "retracted" in change_types:
            retracted_objects.append(entry)
        if "superseded" in change_types:
            superseded_objects.append(entry)

    from_links_by_key = {_link_identity(lnk): lnk for lnk in from_snapshot["links"]}
    to_links_by_key = {_link_identity(lnk): lnk for lnk in to_snapshot["links"]}
    added_links = [
        to_links_by_key[k] for k in sorted(set(to_links_by_key) - set(from_links_by_key))
    ]
    removed_links = [
        from_links_by_key[k] for k in sorted(set(from_links_by_key) - set(to_links_by_key))
    ]
    target_state_changes: list[dict[str, Any]] = []
    for k in sorted(set(from_links_by_key) & set(to_links_by_key)):
        old_lnk = from_links_by_key[k]
        new_lnk = to_links_by_key[k]
        if (
            old_lnk["target_effective_revision_at_version"]
            != new_lnk["target_effective_revision_at_version"]
            or old_lnk["target_validity_at_version"] != new_lnk["target_validity_at_version"]
            or old_lnk["target_confidence_at_version"] != new_lnk["target_confidence_at_version"]
        ):
            target_state_changes.append(
                {
                    "owner_id": new_lnk["owner_id"],
                    "owner_revision_from": old_lnk["owner_revision"],
                    "owner_revision_to": new_lnk["owner_revision"],
                    "target_id": new_lnk["target_id"],
                    "bound_target_revision": new_lnk["target_revision"],
                    "relation": new_lnk["relation"],
                    "from_target_effective_revision": old_lnk[
                        "target_effective_revision_at_version"
                    ],
                    "to_target_effective_revision": new_lnk["target_effective_revision_at_version"],
                    "from_target_validity": old_lnk["target_validity_at_version"],
                    "to_target_validity": new_lnk["target_validity_at_version"],
                }
            )

    has_changes = bool(object_changes or added_links or removed_links or target_state_changes)
    return {
        "operation": "state_diff",
        "status": "COMPLETE_STATE_VERSION_COMPARISON",
        "change_status": "CHANGED" if has_changes else "NO_CHANGE",
        "workspace_id": workspace_id,
        "topic_id": topic_id,
        "current_state_version": current_state_version,
        "from_version": from_version,
        "to_version": to_version,
        "from_state": {
            "state_version": from_snapshot["state_version"],
            "commit": from_snapshot["commit"],
            "object_count": from_snapshot["object_count"],
            "active_object_count": from_snapshot["active_object_count"],
            "link_count": from_snapshot["link_count"],
            "epistemic_breakdown": from_snapshot["epistemic_breakdown"],
        },
        "to_state": {
            "state_version": to_snapshot["state_version"],
            "commit": to_snapshot["commit"],
            "object_count": to_snapshot["object_count"],
            "active_object_count": to_snapshot["active_object_count"],
            "link_count": to_snapshot["link_count"],
            "epistemic_breakdown": to_snapshot["epistemic_breakdown"],
        },
        "commits_in_range": commits_in_range,
        "summary": {
            "commit_count_in_range": len(commits_in_range),
            "added_count": len(added_objects),
            "updated_count": len(updated_objects),
            "validity_changed_count": len(validity_changed_objects),
            "retracted_count": len(retracted_objects),
            "superseded_count": len(superseded_objects),
            "unchanged_count": len(unchanged_object_ids),
            "added_link_count": len(added_links),
            "removed_link_count": len(removed_links),
            "target_state_changed_link_count": len(target_state_changes),
        },
        "object_changes": object_changes,
        "link_changes": {
            "added_links": added_links,
            "removed_links": removed_links,
            "target_state_changes": target_state_changes,
        },
    }


def build_workspace_visualization_bundle(
    workspace: Path | None,
    *,
    from_version: int | None = None,
    to_version: int | None = None,
) -> dict[str, Any]:
    """Read workspace state and audit records in a single read-only SQLite transaction."""
    if workspace is None:
        raise ValueError("EXPLICIT_EXISTING_WORKSPACE_REQUIRED")
    workspace = workspace.resolve()
    if not workspace.is_dir():
        raise ValueError("WORKSPACE_NOT_FOUND")
    if not (workspace / "workspace.toml").is_file():
        raise ValueError("WORKSPACE_CONFIG_NOT_FOUND")
    config = load_workspace_config(workspace)
    db = workspace / "state.sqlite3"
    if not db.is_file() or db.is_symlink():
        raise ValueError("DATABASE_NOT_FOUND_OR_SYMLINK")
    with db.open("rb") as stream:
        header = stream.read(100)
    if header[:16] != b"SQLite format 3\x00" or len(header) != 100:
        raise ValueError("INVALID_SQLITE_HEADER")
    if header[18:20] != b"\x01\x01":
        raise ValueError("BLOCKED_WAL_OR_UNSUPPORTED_JOURNAL")
    if any(Path(str(db) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
        raise ValueError("BLOCKED_DATABASE_SIDECAR")
    store = ArtifactStore(workspace, readonly=True)
    connection = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, isolation_level=None)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("BEGIN")
        if connection.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
            raise ValueError("BLOCKED_WAL_OR_UNSUPPORTED_JOURNAL")
        revisions_rows = connection.execute("SELECT version_num FROM alembic_version").fetchall()
        if len(revisions_rows) != 1 or revisions_rows[0][0] != get_head_revision():
            raise ValueError("UNSUPPORTED_SCHEMA")
        metas = connection.execute("SELECT * FROM workspace_meta").fetchall()
        if (
            len(metas) != 1
            or metas[0]["workspace_id"] != config.workspace_id
            or metas[0]["mode"] != config.mode.value
        ):
            raise ValueError("WORKSPACE_ID_MISMATCH")
        current_state_version = metas[0]["state_version"]
        active_policy_id = metas[0]["active_policy_id"]
        if not isinstance(current_state_version, int) or current_state_version < 0:
            raise ValueError("INVALID_WORKSPACE_STATE_VERSION")

        eff_from = 0 if from_version is None else from_version
        eff_to = current_state_version if to_version is None else to_version
        if (
            isinstance(eff_from, bool)
            or isinstance(eff_to, bool)
            or not isinstance(eff_from, int)
            or not isinstance(eff_to, int)
        ):
            raise ValueError("INVALID_STATE_VERSION_TYPE")
        if eff_from < 0 or eff_to < 0:
            raise ValueError("NEGATIVE_STATE_VERSION")
        if eff_from > eff_to:
            raise ValueError("INVALID_VERSION_ORDER")
        if eff_to > current_state_version:
            raise ValueError("UNKNOWN_OR_FUTURE_STATE_VERSION")

        commits_by_version = _validate_and_load_commits(connection, current_state_version)
        all_revisions, links_by_owner = _load_validated_revisions_and_links(
            connection, commits_by_version
        )

        # Load sources & snapshots (E1/E2)
        source_rows = connection.execute("SELECT * FROM sources ORDER BY source_id ASC").fetchall()
        sources_by_id = {row["source_id"]: dict(row) for row in source_rows}

        snapshot_rows = connection.execute(
            "SELECT * FROM source_snapshots ORDER BY acquired_at ASC, snapshot_id ASC"
        ).fetchall()
        snapshots_list: list[dict[str, Any]] = []
        snapshots_by_id: dict[str, dict[str, Any]] = {}
        snapshots_by_source: dict[str, list[dict[str, Any]]] = {}

        for row in snapshot_rows:
            src = sources_by_id.get(row["source_id"], {})
            norm_preview = _read_artifact_text_preview(
                connection, store, workspace, row["normalized_hash"]
            )
            item = {
                "snapshot_id": row["snapshot_id"],
                "source_id": row["source_id"],
                "publisher": src.get("publisher", "UNKNOWN"),
                "canonical_locator": src.get("canonical_locator", "UNKNOWN"),
                "source_type": src.get("source_type", "UNKNOWN"),
                "identity_key": src.get("identity_key", "UNKNOWN"),
                "raw_hash": row["raw_hash"],
                "normalized_hash": row["normalized_hash"],
                "published_at": row["published_at"],
                "acquired_at": row["acquired_at"],
                "provenance": row["provenance"],
                "synthetic": bool(row["synthetic"]),
                "preview": norm_preview["preview"],
                "byte_size": norm_preview["byte_size"],
                "media_type": norm_preview["media_type"],
            }
            snapshots_list.append(item)
            snapshots_by_id[item["snapshot_id"]] = item
            snapshots_by_source.setdefault(item["source_id"], []).append(item)

        # Compute E2 material revision diffs for sources with multiple snapshots
        material_revision_diffs: list[dict[str, Any]] = []
        for source_id, src_snaps in sorted(snapshots_by_source.items()):
            if len(src_snaps) < 2:
                continue
            for idx in range(1, len(src_snaps)):
                older = src_snaps[idx - 1]
                newer = src_snaps[idx]
                diff_lines = list(
                    difflib.unified_diff(
                        older["preview"].splitlines(),
                        newer["preview"].splitlines(),
                        fromfile=older["snapshot_id"],
                        tofile=newer["snapshot_id"],
                        lineterm="",
                    )
                )
                material_revision_diffs.append(
                    {
                        "source_id": source_id,
                        "publisher": newer["publisher"],
                        "canonical_locator": newer["canonical_locator"],
                        "from_snapshot_id": older["snapshot_id"],
                        "to_snapshot_id": newer["snapshot_id"],
                        "identical_normalized_hash": (
                            older["normalized_hash"] == newer["normalized_hash"]
                        ),
                        "unified_diff": "\n".join(diff_lines[:80]),
                    }
                )

        # Build snapshots & layered graphs for every version 0..current_state_version
        try:
            domain_pack: DomainPack = load_workspace_domain_pack(workspace)
        except DomainPackError:
            domain_pack = load_domain_pack("semiconductor")
        version_snapshots: dict[str, dict[str, Any]] = {}
        for ver in range(0, current_state_version + 1):
            snap = _snapshot_at_version(ver, commits_by_version, all_revisions, links_by_owner)
            snap["graph"] = _build_version_graph(snap, snapshots_by_id)
            snap["competing_scenarios"] = build_competing_scenarios_view(snap)
            snap["metric_matrix"] = build_cross_period_metric_matrix(snap, domain_pack=domain_pack)
            version_snapshots[str(ver)] = snap

        # Build object revision history index
        object_histories: dict[str, list[dict[str, Any]]] = {}
        for rev in all_revisions:
            owner_links = links_by_owner.get((rev["object_id"], rev["revision"]), [])
            object_histories.setdefault(rev["object_id"], []).append(
                {
                    **rev,
                    "links": owner_links,
                }
            )

        # Build report builds with dynamic post-publication correction notices
        current_objects = version_snapshots[str(current_state_version)]["objects"]
        report_rows = connection.execute(
            "SELECT * FROM report_builds ORDER BY state_version ASC, window ASC, build_id ASC"
        ).fetchall()
        report_builds: list[dict[str, Any]] = []
        for row in report_rows:
            rep_ver = row["state_version"]
            rep_snap = version_snapshots.get(str(rep_ver), {"objects": {}})
            retracted_after_pub: list[dict[str, Any]] = []
            for oid, obj_at_pub in rep_snap["objects"].items():
                if obj_at_pub["validity"] == ValidityStatus.ACTIVE.value:
                    curr_obj = current_objects.get(oid)
                    if curr_obj and curr_obj["validity"] != ValidityStatus.ACTIVE.value:
                        retracted_after_pub.append(
                            {
                                "object_id": oid,
                                "kind": curr_obj["kind"],
                                "current_validity": curr_obj["validity"],
                                "retraction_reason": curr_obj.get("retraction_reason"),
                                "superseded_by": curr_obj.get("superseded_by"),
                                "invalidated_at_version": curr_obj["state_version"],
                            }
                        )
            preview_info = _read_artifact_text_preview(
                connection, store, workspace, row["artifact_hash"], max_chars=800
            )
            report_builds.append(
                {
                    "build_id": row["build_id"],
                    "run_id": row["run_id"],
                    "topic_id": row["topic_id"],
                    "window": row["window"],
                    "state_version": rep_ver,
                    "template_version": row["template_version"],
                    "artifact_hash": row["artifact_hash"],
                    "status": row["status"],
                    "has_correction_alert": len(retracted_after_pub) > 0,
                    "post_publication_retractions": retracted_after_pub,
                    "preview": preview_info["preview"],
                }
            )

        # Load Runs, 5-Stage QA records, and WP3 Failure Attribution signals
        run_rows = connection.execute("SELECT * FROM runs ORDER BY run_id ASC").fetchall()
        record_rows = connection.execute(
            "SELECT * FROM run_records ORDER BY created_at ASC, record_id ASC"
        ).fetchall()

        records_by_run: dict[str, list[dict[str, Any]]] = {}
        qa_reports: list[dict[str, Any]] = []
        failure_counts: dict[str, int] = dict.fromkeys(FAILURE_CATEGORIES, 0)
        failure_records: list[dict[str, Any]] = []
        forecast_outcome_labels: dict[str, list[dict[str, Any]]] = {}

        signal_to_category = {
            "retrieval_failure": "retrieval",
            "contract_validation_failure": "contract",
            "executor_failure": "executor",
            "state_conflict": "state",
            "policy_gate_rejected": "policy",
        }

        for row in record_rows:
            try:
                payload = json.loads(row["payload_json"])
            except Exception:
                payload = {}
            rec = {
                "record_id": row["record_id"],
                "run_id": row["run_id"],
                "record_kind": row["record_kind"],
                "stage": row["stage"],
                "attempt_no": row["attempt_no"],
                "input_digest": row["input_digest"],
                "artifact_hash": row["artifact_hash"],
                "created_at": row["created_at"],
                "payload": payload,
            }
            records_by_run.setdefault(row["run_id"], []).append(rec)

            rkind = row["record_kind"]
            if rkind == "qa_report" and isinstance(payload, dict):
                verdict = str(payload.get("overall_verdict") or "").upper()
                passed = bool(payload.get("passed", False)) or verdict == "PASS"
                stage_results = payload.get("stage_results")
                if not isinstance(stage_results, list):
                    checks = payload.get("checks")
                    if isinstance(checks, list):
                        stages_seen: dict[str, bool] = {}
                        for chk in checks:
                            if isinstance(chk, dict):
                                st = str(chk.get("stage") or "QA")
                                chk_pass = str(chk.get("verdict") or "").upper() in {
                                    "PASS",
                                    "NOT_APPLICABLE",
                                }
                                stages_seen[st] = stages_seen.get(st, True) and chk_pass
                        stage_results = [
                            {"stage": st, "passed": st_pass} for st, st_pass in stages_seen.items()
                        ]
                    else:
                        stage_results = []
                qa_reports.append(
                    {
                        "record_id": row["record_id"],
                        "run_id": row["run_id"],
                        "created_at": row["created_at"],
                        "passed": passed,
                        "stage_count": len(stage_results),
                        "stage_results": stage_results,
                        "blocking_errors": payload.get("blocking_errors", []),
                    }
                )
                if not passed:
                    failure_counts["qa"] += 1
            elif rkind in signal_to_category:
                cat = signal_to_category[rkind]
                failure_counts[cat] += 1
                failure_records.append(
                    {
                        "record_id": row["record_id"],
                        "run_id": row["run_id"],
                        "category": cat,
                        "record_kind": rkind,
                        "created_at": row["created_at"],
                        "summary": str(payload.get("reason") or payload.get("error") or rkind),
                    }
                )
            elif rkind == "failure_attribution" and isinstance(payload, dict):
                primary = payload.get("primary_cause") or {}
                cat = str(primary.get("category", "unknown")).lower()
                if cat in failure_counts:
                    failure_counts[cat] += 1
                failure_records.append(
                    {
                        "record_id": row["record_id"],
                        "run_id": row["run_id"],
                        "category": cat,
                        "record_kind": rkind,
                        "created_at": row["created_at"],
                        "summary": str(
                            primary.get("rationale")
                            or payload.get("unattributed_reason")
                            or payload.get("next_step")
                            or payload.get("summary")
                            or primary.get("summary")
                            or primary.get("code")
                            or "failure_attribution"
                        ),
                    }
                )
            elif rkind == "forecast_outcome_label" and isinstance(payload, dict):
                fid = str(payload.get("forecast_id") or "")
                if fid:
                    forecast_outcome_labels.setdefault(fid, []).append(payload)

        runs_summary: list[dict[str, Any]] = []
        for row in run_rows:
            r_recs = records_by_run.get(row["run_id"], [])
            runs_summary.append(
                {
                    "run_id": row["run_id"],
                    "kind": row["kind"],
                    "topic_id": row["topic_id"],
                    "lifecycle": row["lifecycle"],
                    "stage": row["stage"],
                    "completeness": row["completeness"],
                    "resolution": row["resolution"],
                    "commit_disposition": row["commit_disposition"],
                    "record_count": len(r_recs),
                }
            )

        # Extract Forecast Ledger items from current state objects
        forecasts: list[dict[str, Any]] = []
        for oid, obj in sorted(current_objects.items()):
            payload = obj.get("payload") or {}
            if payload.get("claim_type") == "forecast" or "forecast_ledger" in payload:
                fl = payload.get("forecast_ledger") or {}
                terms = fl.get("terms") or {}
                labels = forecast_outcome_labels.get(oid, [])
                latest_label = labels[-1] if labels else None
                scoreability = terms.get("scoreability") or ("scoreable" if fl else "UNKNOWN")
                horizon_end = (
                    terms.get("horizon_end") or (terms.get("horizon") or {}).get("end_at") or "N/A"
                )
                res_source = (
                    terms.get("resolution_source") or terms.get("resolution_source_id") or "N/A"
                )
                out_label = (
                    (latest_label.get("label") or latest_label.get("outcome_label"))
                    if latest_label
                    else None
                ) or "UNRESOLVED"
                forecasts.append(
                    {
                        "forecast_id": oid,
                        "revision": obj["revision"],
                        "validity": obj["validity"],
                        "confidence": obj["confidence"],
                        "statement": obj["summary"],
                        "status": fl.get("status", "UNKNOWN"),
                        "scoreability": scoreability,
                        "horizon_end": horizon_end,
                        "resolution_source_id": res_source,
                        "outcome_label": out_label,
                        "label_version": (
                            latest_label.get("label_version") if latest_label else None
                        ),
                    }
                )

        selected_diff = _diff_loaded_snapshots(
            workspace_id=config.workspace_id,
            topic_id=config.topic_id,
            current_state_version=current_state_version,
            from_version=eff_from,
            to_version=eff_to,
            commits_by_version=commits_by_version,
            all_revisions=all_revisions,
            version_snapshots=version_snapshots,
        )
        step_diffs: list[dict[str, Any]] = [
            _diff_loaded_snapshots(
                workspace_id=config.workspace_id,
                topic_id=config.topic_id,
                current_state_version=current_state_version,
                from_version=ver - 1,
                to_version=ver,
                commits_by_version=commits_by_version,
                all_revisions=all_revisions,
                version_snapshots=version_snapshots,
            )
            for ver in range(1, current_state_version + 1)
        ]
    finally:
        if connection.in_transaction:
            connection.rollback()
        connection.close()
    synthetic_snapshot_count = sum(1 for s in snapshots_list if s["synthetic"])
    resolved_scoreable_count = sum(
        1
        for f in forecasts
        if f["scoreability"] == "scoreable"
        and f["outcome_label"] in {"TRUE", "FALSE", "hit", "miss", "mixed"}
    )

    current_snap = version_snapshots[str(current_state_version)]
    return {
        "schema": "irh.workspace-html-visualization.v1",
        "status": "OK",
        "workspace": {
            "workspace_id": config.workspace_id,
            "topic_id": config.topic_id,
            "mode": config.mode.value,
            "active_policy_id": active_policy_id,
            "current_state_version": current_state_version,
        },
        "governance_notice": {
            "view_only": True,
            "non_trading_disclaimer": (
                "Reporting is a read-only epistemic view over committed Canonical State. "
                "It provides no trading execution, position sizing, security selection, or "
                "investment return promises."
            ),
            "sample_ready": False,
            "resolved_scoreable_forecast_count": resolved_scoreable_count,
            "synthetic_snapshot_count": synthetic_snapshot_count,
            "total_snapshot_count": len(snapshots_list),
            "scope_statement": (
                f"Workspace mode='{config.mode.value}', state_version=v{current_state_version}, "
                f"synthetic_snapshots={synthetic_snapshot_count}/{len(snapshots_list)}, "
                f"resolved_scoreable_forecasts={resolved_scoreable_count} (SAMPLE_READY=false)."
            ),
        },
        "selected_range": {
            "from_version": eff_from,
            "to_version": eff_to,
        },
        "summary": {
            "current_state_version": current_state_version,
            "total_commits": len(commits_by_version),
            "total_objects": current_snap["object_count"],
            "active_objects": current_snap["active_object_count"],
            "invalidated_or_review_objects": len(
                current_snap["epistemic_breakdown"]["invalidated_or_needs_review_object_ids"]
            ),
            "active_links": current_snap["link_count"],
            "source_count": len(sources_by_id),
            "snapshot_count": len(snapshots_list),
            "material_revision_diff_count": len(material_revision_diffs),
            "report_build_count": len(report_builds),
            "report_correction_alert_count": sum(
                1 for r in report_builds if r["has_correction_alert"]
            ),
            "run_count": len(runs_summary),
            "qa_report_count": len(qa_reports),
            "qa_pass_count": sum(1 for q in qa_reports if q["passed"]),
            "forecast_count": len(forecasts),
            "active_scenario_branches": current_snap["competing_scenarios"]["active_branch_count"],
            "coexisting_active_scenarios": current_snap["competing_scenarios"][
                "coexisting_active_scenarios"
            ],
            "metric_matrix_rows": current_snap["metric_matrix"]["row_count"],
        },
        "commits": [commits_by_version[v] for v in range(1, current_state_version + 1)],
        "version_snapshots": version_snapshots,
        "selected_diff": selected_diff,
        "step_diffs": step_diffs,
        "object_histories": object_histories,
        "competing_scenarios": current_snap["competing_scenarios"],
        "metric_matrix": current_snap["metric_matrix"],
        "materials": {
            "sources": [sources_by_id[k] for k in sorted(sources_by_id)],
            "snapshots": snapshots_list,
            "revision_diffs": material_revision_diffs,
        },
        "report_builds": report_builds,
        "qa_and_governance": {
            "runs": runs_summary,
            "qa_reports": qa_reports,
            "failure_counts_by_category": failure_counts,
            "failure_records": failure_records,
            "forecasts": forecasts,
        },
    }


def render_workspace_html_report(
    bundle: dict[str, Any],
    *,
    title: str | None = None,
) -> str:
    """Render a deterministic, single-file offline HTML interactive report from a bundle."""
    ws = bundle["workspace"]
    page_title = title or (
        f"IRH Epistemic State & Provenance Report — {ws['topic_id']} (v{ws['current_state_version']})"
    )
    escaped_title = html.escape(page_title, quote=True)
    embedded_json = _safe_json_for_html(bundle)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data:;">
<title>{escaped_title}</title>
<style>
:root {{
  --bg: #0f172a;
  --surface: #1e293b;
  --surface-2: #263449;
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
  background: rgba(245, 158, 11, 0.12);
  border-bottom: 1px solid rgba(245, 158, 11, 0.4);
  padding: 10px 24px;
  font-size: 12.5px;
  color: #fde68a;
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 16px;
  flex-wrap: wrap;
}}
.header {{
  padding: 18px 24px;
  border-bottom: 1px solid var(--border);
  background: var(--surface);
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  flex-wrap: wrap;
  gap: 16px;
}}
.header h1 {{
  margin: 0 0 6px 0;
  font-size: 20px;
  font-weight: 600;
}}
.meta-row {{
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  color: var(--muted);
  font-size: 12.5px;
}}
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
.badge-active {{ background: rgba(34, 197, 94, 0.15); color: #86efac; border-color: rgba(34, 197, 94, 0.4); }}
.badge-retracted, .badge-invalidated {{ background: rgba(239, 68, 68, 0.16); color: #fca5a5; border-color: rgba(239, 68, 68, 0.45); }}
.badge-superseded, .badge-warning {{ background: rgba(245, 158, 11, 0.16); color: #fcd34d; border-color: rgba(245, 158, 11, 0.45); }}
.badge-info {{ background: rgba(56, 189, 248, 0.15); color: #7dd3fc; border-color: rgba(56, 189, 248, 0.4); }}
.badge-purple {{ background: rgba(168, 85, 247, 0.16); color: #d8b4fe; border-color: rgba(168, 85, 247, 0.4); }}
.kpi-strip {{
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(155px, 1fr));
  gap: 12px;
  padding: 16px 24px;
  border-bottom: 1px solid var(--border);
}}
.kpi-card {{
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 12px 14px;
}}
.kpi-label {{ color: var(--muted); font-size: 11.5px; text-transform: uppercase; letter-spacing: 0.04em; }}
.kpi-val {{ font-size: 22px; font-weight: 700; margin-top: 4px; font-family: var(--mono); }}
.kpi-sub {{ color: var(--muted); font-size: 11.5px; margin-top: 2px; }}
.tabs {{
  display: flex;
  gap: 6px;
  padding: 10px 24px 0 24px;
  border-bottom: 1px solid var(--border);
  background: var(--surface);
  overflow-x: auto;
}}
.tab-btn {{
  background: transparent;
  color: var(--muted);
  border: none;
  border-bottom: 2px solid transparent;
  padding: 10px 14px;
  cursor: pointer;
  font-size: 13.5px;
  font-weight: 600;
  white-space: nowrap;
}}
.tab-btn:hover {{ color: var(--fg); }}
.tab-btn.active {{
  color: var(--accent);
  border-bottom-color: var(--accent);
}}
.main-layout {{
  display: grid;
  grid-template-columns: 1fr 390px;
  gap: 18px;
  padding: 20px 24px;
  align-items: start;
}}
@media (max-width: 1100px) {{
  .main-layout {{ grid-template-columns: 1fr; }}
}}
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
}}
.controls-bar {{
  display: flex;
  flex-wrap: wrap;
  gap: 12px;
  align-items: center;
  margin-bottom: 14px;
  padding: 10px 12px;
  background: var(--surface-2);
  border-radius: 6px;
  border: 1px solid var(--border);
}}
select, input[type="text"], input[type="range"] {{
  background: var(--bg);
  color: var(--fg);
  border: 1px solid var(--border);
  border-radius: 5px;
  padding: 6px 10px;
  font-size: 13px;
  font-family: var(--mono);
}}
table {{
  width: 100%;
  border-collapse: collapse;
  font-size: 13px;
}}
th, td {{
  text-align: left;
  padding: 8px 10px;
  border-bottom: 1px solid var(--border);
  vertical-align: top;
}}
th {{
  color: var(--muted);
  font-weight: 600;
  font-size: 11.5px;
  text-transform: uppercase;
  background: rgba(15, 23, 42, 0.4);
}}
tr.clickable-row {{ cursor: pointer; }}
tr.clickable-row:hover {{ background: rgba(56, 189, 248, 0.08); }}
.mono {{ font-family: var(--mono); font-size: 12px; }}
.svg-wrap {{
  width: 100%;
  overflow-x: auto;
  background: #0b1120;
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 8px;
}}
pre.code-block {{
  background: #0b1120;
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 10px 12px;
  font-family: var(--mono);
  font-size: 12px;
  overflow-x: auto;
  white-space: pre-wrap;
  word-break: break-word;
  margin: 6px 0;
}}
.inspector-sticky {{
  position: sticky;
  top: 16px;
}}
.timeline-item {{
  border-left: 2px solid var(--border);
  padding: 0 0 14px 14px;
  margin-left: 8px;
  position: relative;
}}
.timeline-item::before {{
  content: "";
  position: absolute;
  left: -6px;
  top: 4px;
  width: 10px;
  height: 10px;
  border-radius: 50%;
  background: var(--accent);
}}
.hidden {{ display: none !important; }}
</style>
</head>
<body>

<div class="banner">
  <div>
    <strong data-zh="使用说明：" data-en="READ-ONLY VIEW NOTICE:">使用说明：</strong>
    <span id="banner-disclaimer"></span>
  </div>
  <div class="mono" id="banner-scope"></div>
</div>

<div class="header">
  <div>
    <h1 id="page-heading">{escaped_title}</h1>
    <div class="meta-row" id="workspace-meta-row"></div>
  </div>
  <div class="controls-bar" style="margin:0;">
    <label for="global-version-select"><strong data-zh="切换状态版本：" data-en="State Snapshot:">切换状态版本：</strong></label>
    <select id="global-version-select" aria-label="State Version Selector"></select>
    <input id="global-version-slider" type="range" min="0" max="0" value="0" style="width:140px;">
    <button id="btn-lang-toggle" type="button" style="background:var(--bg); color:var(--accent); border:1px solid var(--accent); border-radius:5px; padding:5px 10px; cursor:pointer; font-weight:600; font-size:12.5px;">🌐 简体中文 / EN</button>
  </div>
</div>

<div class="kpi-strip" id="kpi-strip"></div>

<div class="tabs" role="tablist">
  <button class="tab-btn active" data-tab="tab-graph" role="tab" data-zh="1. 证据关系图与结论列表" data-en="1. Knowledge Graph &amp; Objects">1. 证据关系图与结论列表</button>
  <button class="tab-btn" data-tab="tab-diff" role="tab" data-zh="2. 版本变更对比 (State Diff)" data-en="2. Version Diff (E3)">2. 版本变更对比 (State Diff)</button>
  <button class="tab-btn" data-tab="tab-materials" role="tab" data-zh="3. 原始资料库与历史报告" data-en="3. Saved Materials &amp; Reports">3. 原始资料库与历史报告</button>
  <button class="tab-btn" data-tab="tab-qa" role="tab" data-zh="4. 质检记录与预测账本" data-en="4. QA Checks &amp; Forecast Ledger">4. 质检记录与预测账本</button>
</div>

<div class="main-layout">
  <div id="tab-container">
    <!-- TAB 1: GRAPH & OBJECTS AT SELECTED VERSION -->
    <section id="tab-graph" class="tab-pane">
      <div class="panel">
        <h2>
          <span><span data-zh="四层证据溯源图" data-en="Layered Epistemic Provenance Graph">四层证据溯源图</span> (<span id="graph-ver-label">v0</span>)</span>
          <span class="meta-row" style="font-size:12px; font-weight:normal;">
            <span class="badge badge-purple">Thesis (核心观点)</span>
            <span class="badge badge-info">Claim (具体判断)</span>
            <span class="badge badge-active">Evidence (原文引文)</span>
            <span class="badge badge-warning">SourceSnapshot (资料快照)</span>
          </span>
        </h2>
        <div class="svg-wrap" id="graph-svg-container"></div>
      </div>
      <div class="panel">
        <h2>
          <span data-zh="多空竞争情景并存对比 (Bull / Base / Bear)" data-en="Competing Scenarios &amp; Hypotheses (Bull / Base / Bear)">多空竞争情景并存对比 (Bull / Base / Bear)</span>
          <span id="scenarios-coexistence-badge" class="badge badge-info"></span>
        </h2>
        <div id="competing-scenarios-container"></div>
      </div>

      <div class="panel">
        <h2>
          <span data-zh="跨期定量指标矩阵 (Entity &times; Metric &times; Period)" data-en="Cross-Period Metric Matrix (Entity &times; Metric &times; Period)">跨期定量指标矩阵 (Entity &times; Metric &times; Period)</span>
          <span id="metric-matrix-badge" class="badge badge-info"></span>
        </h2>
        <div id="metric-matrix-container"></div>
      </div>


      <div class="panel">
        <h2>
          <span data-zh="当前版本记录列表" data-en="Objects at Selected Version">当前版本记录列表</span>
          <input type="text" id="object-filter-input" placeholder="按 ID、类型、状态或关键词筛选..." style="width:280px;">
        </h2>
        <div id="epistemic-buckets-bar" class="meta-row" style="margin-bottom:12px;"></div>
        <table>
          <thead>
            <tr>
              <th>Object ID</th>
              <th>Rev</th>
              <th>Kind</th>
              <th>Validity</th>
              <th>Confidence</th>
              <th>Statement / Summary</th>
              <th>Links</th>
            </tr>
          </thead>
          <tbody id="version-objects-tbody"></tbody>
        </table>
      </div>
    </section>

    <!-- TAB 2: STATE VERSION DIFF (E3) -->
    <section id="tab-diff" class="tab-pane hidden">
      <div class="panel">
        <h2>
          <span data-zh="版本差异对比 (State Diff)" data-en="Interactive State Version Comparator (E3)">版本差异对比 (State Diff)</span>
        </h2>
        <div class="controls-bar">
          <label for="diff-from-select" data-zh="起始版本 (From):" data-en="From Version:">起始版本 (From):</label>
          <select id="diff-from-select"></select>
          <span>&rarr;</span>
          <label for="diff-to-select" data-zh="目标版本 (To):" data-en="To Version:">目标版本 (To):</label>
          <select id="diff-to-select"></select>
          <span id="diff-status-badge" class="badge badge-info"></span>
        </div>
        <div id="diff-summary-cards" class="meta-row" style="margin-bottom:14px;"></div>
        <table>
          <thead>
            <tr>
              <th>Object ID</th>
              <th>Kind</th>
              <th>Primary Change</th>
              <th>Revision</th>
              <th>Validity Transition</th>
              <th>Confidence</th>
              <th>Summary / Retraction Reason</th>
            </tr>
          </thead>
          <tbody id="diff-changes-tbody"></tbody>
        </table>
      </div>

      <div class="panel">
        <h2><span data-zh="历次版本提交记录" data-en="Commit-by-Commit Timeline">历次版本提交记录</span></h2>
        <div id="commit-timeline-container"></div>
      </div>
    </section>

    <!-- TAB 3: SAVED MATERIALS & REPORTS -->
    <section id="tab-materials" class="tab-pane hidden">
      <div class="panel">
        <h2><span data-zh="已入库原始资料快照 (E1)" data-en="Saved Source Snapshots (E1)">已入库原始资料快照 (E1)</span></h2>
        <table>
          <thead>
            <tr>
              <th>Snapshot ID</th>
              <th>Source / Publisher</th>
              <th>Published / Acquired</th>
              <th>Provenance</th>
              <th>Normalized SHA-256</th>
              <th>Excerpt Preview</th>
            </tr>
          </thead>
          <tbody id="snapshots-tbody"></tbody>
        </table>
      </div>

      <div class="panel">
        <h2><span data-zh="同一来源资料的跨版本对比 (E2)" data-en="Material Revision Diffs (E2)">同一来源资料的跨版本对比 (E2)</span></h2>
        <div id="material-diffs-container"></div>
      </div>

      <div class="panel">
        <h2><span data-zh="历史研究报告与事后撤回提醒" data-en="Immutable Reports &amp; Correction Alerts">历史研究报告与事后撤回提醒</span></h2>
        <table>
          <thead>
            <tr>
              <th>Build ID</th>
              <th>Window</th>
              <th>State Ver</th>
              <th>Correction Status</th>
              <th>Artifact Hash &amp; Preview</th>
            </tr>
          </thead>
          <tbody id="reports-tbody"></tbody>
        </table>
      </div>
    </section>

    <!-- TAB 4: QA & GOVERNANCE -->
    <section id="tab-qa" class="tab-pane hidden">
      <div class="panel">
        <h2><span data-zh="运行异常与拦截原因统计 (WP3)" data-en="Failure Attribution Summary (WP3)">运行异常与拦截原因统计 (WP3)</span></h2>
        <div id="failure-category-grid" class="kpi-strip" style="padding:0 0 12px 0; border:none;"></div>
        <table>
          <thead>
            <tr>
              <th>Record ID</th>
              <th>Run ID</th>
              <th>Category</th>
              <th>Signal / Kind</th>
              <th>Created At</th>
              <th>Summary</th>
            </tr>
          </thead>
          <tbody id="failure-records-tbody"></tbody>
        </table>
      </div>

      <div class="panel">
        <h2><span data-zh="历次研究运行与 5 道质检结果" data-en="5-Stage QA Verdicts &amp; Research Runs">历次研究运行与 5 道质检结果</span></h2>
        <table>
          <thead>
            <tr>
              <th>Run ID</th>
              <th>Lifecycle / Stage</th>
              <th>Completeness</th>
              <th>Commit Disposition</th>
              <th>Records</th>
            </tr>
          </thead>
          <tbody id="runs-tbody"></tbody>
        </table>
        <div id="qa-reports-container" style="margin-top:14px;"></div>
      </div>

      <div class="panel">
        <h2><span data-zh="预测登记账本与样本状态 (WP1)" data-en="Forecast Ledger &amp; Sample Readiness (WP1)">预测登记账本与样本状态 (WP1)</span></h2>
        <div id="forecast-governance-note" class="meta-row" style="margin-bottom:10px;"></div>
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
          <tbody id="forecasts-tbody"></tbody>
        </table>
      </div>
    </section>
  </div>

  <!-- STICKY INSPECTOR PANEL -->
  <aside class="panel inspector-sticky" id="inspector-panel">
    <h2>
      <span data-zh="节点详情与证据链" data-en="Object &amp; Provenance Inspector">节点详情与证据链</span>
      <span class="badge badge-info" id="inspector-badge">点击左侧节点查看</span>
    </h2>
    <div id="inspector-body">
      <p style="color:var(--muted);">
        Click any node in the Knowledge Graph or any row in the Canonical Objects / Diff tables to inspect its complete revision history (<code>r1..rK</code>), supporting evidence links, <code>CONTRADICTS</code> counter-evidence, falsifiers, and source snapshot locators.
      </p>
    </div>
  </aside>
</div>

<script id="irh-visualization-bundle" type="application/json">{embedded_json}</script>
<script>
(function() {{
  "use strict";
  const bundleEl = document.getElementById("irh-visualization-bundle");
  const BUNDLE = JSON.parse(bundleEl.textContent);
  const ws = BUNDLE.workspace;
  const maxVer = ws.current_state_version;
  let currentVer = BUNDLE.selected_range.to_version;
  let selectedObjectId = null;
  let currentLang = "zh";
  function tr(zhText, enText) {{ return currentLang === "zh" ? zhText : enText; }}

  function esc(val) {{
    if (val === null || val === undefined) return "";
    return String(val)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }}

  function validityBadge(v) {{
    const s = String(v || "unknown");
    if (s === "active") return '<span class="badge badge-active">active</span>';
    if (s === "retracted" || s === "invalidated") return '<span class="badge badge-retracted">' + esc(s) + '</span>';
    if (s === "superseded" || s === "needs_review" || s === "weakened") return '<span class="badge badge-superseded">' + esc(s) + '</span>';
    return '<span class="badge badge-info">' + esc(s) + '</span>';
  }}

  function kindBadge(k) {{
    const s = String(k || "");
    if (s === "thesis") return '<span class="badge badge-purple">thesis</span>';
    if (s === "claim") return '<span class="badge badge-info">claim</span>';
    if (s === "evidence") return '<span class="badge badge-active">evidence</span>';
    if (s === "source_snapshot") return '<span class="badge badge-warning">snapshot</span>';
    return '<span class="badge badge-info">' + esc(s) + '</span>';
  }}

  // Initialize Banner & Header
  function renderHeaderAndKpis() {{
    document.getElementById("banner-disclaimer").textContent =
      tr("本页面仅展示当前工作区的证据链与历史版本记录，不构成任何买卖建议或收益承诺。 | ", "") +
      BUNDLE.governance_notice.non_trading_disclaimer;
    document.getElementById("banner-scope").textContent = BUNDLE.governance_notice.scope_statement;
    document.getElementById("workspace-meta-row").innerHTML = [
      '<span>' + tr("工作区", "Workspace") + ': <strong class="mono">' + esc(ws.workspace_id) + '</strong></span>',
      '<span>' + tr("研究主题", "Topic") + ': <strong class="mono">' + esc(ws.topic_id) + '</strong></span>',
      '<span>' + tr("模式", "Mode") + ': <span class="badge badge-info">' + esc(ws.mode) + '</span></span>',
      '<span>' + tr("策略配置", "Policy") + ': <strong class="mono">' + esc(ws.active_policy_id) + '</strong></span>',
      '<span>' + tr("最新版本", "Head Version") + ': <strong class="mono">v' + esc(ws.current_state_version) + '</strong></span>'
    ].join(" &bull; ");

    const sum = BUNDLE.summary;
    const kpis = [
      {{ label: tr("当前版本", "State Head"), val: "v" + sum.current_state_version, sub: sum.total_commits + tr(" 次版本提交", " commits") }},
      {{ label: tr("有效记录 / 总记录", "Active / Total Objects"), val: sum.active_objects + " / " + sum.total_objects, sub: sum.invalidated_or_review_objects + tr(" 条已撤回或替代", " retracted/superseded") }},
      {{ label: tr("支持与反驳关联", "Explicit Links"), val: sum.active_links, sub: tr("连接观点、判断与原文证据", "Provenance & counter-evidence") }},
      {{ label: tr("已存档原文快照", "Saved Snapshots"), val: sum.snapshot_count, sub: sum.source_count + tr(" 个来源（", " sources (") + sum.material_revision_diff_count + tr(" 处版本差异）", " rev diffs)") }},
      {{ label: tr("已生成报告", "Report Builds"), val: sum.report_build_count, sub: sum.report_correction_alert_count + tr(" 份含事后撤回提醒", " with retraction alerts") }},
      {{ label: tr("质检通过 / 总运行", "QA Pass / Runs"), val: sum.qa_pass_count + " / " + sum.run_count, sub: "SAMPLE_READY = false" }}
    ];
    document.getElementById("kpi-strip").innerHTML = kpis.map(function(k) {{
      return '<div class="kpi-card"><div class="kpi-label">' + esc(k.label) + '</div><div class="kpi-val">' + esc(k.val) + '</div><div class="kpi-sub">' + esc(k.sub) + '</div></div>';
    }}).join("");

    document.querySelectorAll("[data-zh]").forEach(function(el) {{
      el.innerHTML = currentLang === "zh" ? el.getAttribute("data-zh") : el.getAttribute("data-en");
    }});
  }}
  renderHeaderAndKpis();
  document.getElementById("btn-lang-toggle").addEventListener("click", function() {{
    currentLang = currentLang === "zh" ? "en" : "zh";
    renderHeaderAndKpis();
  }});
  // Version Selectors
  const verSelect = document.getElementById("global-version-select");
  const verSlider = document.getElementById("global-version-slider");
  verSlider.max = String(maxVer);
  verSlider.value = String(currentVer);

  const fromSelect = document.getElementById("diff-from-select");
  const toSelect = document.getElementById("diff-to-select");

  for (let v = 0; v <= maxVer; v++) {{
    const snap = BUNDLE.version_snapshots[String(v)];
    const commitInfo = snap && snap.commit ? " (" + snap.commit.commit_id + ")" : " (empty state)";
    const optHtml = '<option value="' + v + '">v' + v + esc(commitInfo) + '</option>';
    verSelect.insertAdjacentHTML("beforeend", optHtml);
    fromSelect.insertAdjacentHTML("beforeend", optHtml);
    toSelect.insertAdjacentHTML("beforeend", optHtml);
  }}
  verSelect.value = String(currentVer);
  fromSelect.value = String(BUNDLE.selected_range.from_version);
  toSelect.value = String(BUNDLE.selected_range.to_version);

  function renderGraphAtVersion(ver) {{
    const snap = BUNDLE.version_snapshots[String(ver)];
    document.getElementById("graph-ver-label").textContent = "v" + ver;
    const container = document.getElementById("graph-svg-container");
    if (!snap || !snap.graph || snap.graph.nodes.length === 0) {{
      container.innerHTML = '<div style="padding:32px; text-align:center; color:var(--muted);">No Canonical State objects committed at v' + esc(ver) + '.</div>';
      return;
    }}
    const g = snap.graph;
    const nodeMap = {{}};
    g.nodes.forEach(function(n) {{ nodeMap[n.node_id] = n; }});

    let svg = '<svg viewBox="0 0 920 520" width="100%" height="460" xmlns="http://www.w3.org/2000/svg">';
    svg += '<defs>';
    svg += '<marker id="arrow-supports" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M 0 1 L 10 5 L 0 9 z" fill="#22c55e"/></marker>';
    svg += '<marker id="arrow-contradicts" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M 0 1 L 10 5 L 0 9 z" fill="#ef4444"/></marker>';
    svg += '<marker id="arrow-prov" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M 0 1 L 10 5 L 0 9 z" fill="#94a3b8"/></marker>';
    svg += '</defs>';

    // Layer guide bands
    const bandLabels = [
      {{ y: 70, text: "THESIS / HYPOTHESIS" }},
      {{ y: 200, text: "CLAIMS & FORECASTS" }},
      {{ y: 330, text: "EXTRACTED EVIDENCE" }},
      {{ y: 455, text: "SOURCE SNAPSHOTS (CAS)" }}
    ];
    bandLabels.forEach(function(b) {{
      svg += '<line x1="20" y1="' + b.y + '" x2="900" y2="' + b.y + '" stroke="#1e293b" stroke-dasharray="4 4" stroke-width="1"/>';
      svg += '<text x="24" y="' + (b.y - 26) + '" fill="#64748b" font-size="10" font-family="monospace">' + esc(b.text) + '</text>';
    }});

    // Edges
    g.edges.forEach(function(e) {{
      const src = nodeMap[e.owner_id];
      const tgt = nodeMap[e.target_id];
      if (!src || !tgt) return;
      let stroke = "#22c55e";
      let dash = "";
      let marker = "url(#arrow-supports)";
      if (e.relation === "contradicts") {{
        stroke = "#ef4444";
        dash = 'stroke-dasharray="6 4"';
        marker = "url(#arrow-contradicts)";
      }} else if (e.is_provenance) {{
        stroke = "#64748b";
        dash = 'stroke-dasharray="3 3"';
        marker = "url(#arrow-prov)";
      }}
      const x1 = src.x;
      const y1 = src.y + 22;
      const x2 = tgt.x;
      const y2 = tgt.y - 24;
      const midX = (x1 + x2) / 2;
      const midY = (y1 + y2) / 2;
      svg += '<path d="M ' + x1 + ' ' + y1 + ' C ' + x1 + ' ' + midY + ', ' + x2 + ' ' + midY + ', ' + x2 + ' ' + y2 + '" fill="none" stroke="' + stroke + '" stroke-width="2" ' + dash + ' marker-end="' + marker + '"/>';
      svg += '<text x="' + midX + '" y="' + (midY - 4) + '" fill="' + stroke + '" font-size="10" text-anchor="middle" font-family="monospace">' + esc(e.relation) + '</text>';
    }});

    // Nodes
    g.nodes.forEach(function(n) {{
      let fill = "#1e293b";
      let stroke = "#38bdf8";
      if (n.validity === "retracted" || n.validity === "invalidated") {{
        fill = "#3b181e";
        stroke = "#ef4444";
      }} else if (n.validity === "superseded" || n.validity === "needs_review") {{
        fill = "#3b2a14";
        stroke = "#f59e0b";
      }} else if (n.kind === "thesis") {{
        stroke = "#a855f7";
      }} else if (n.kind === "evidence") {{
        stroke = "#22c55e";
      }} else if (n.kind === "source_snapshot") {{
        stroke = "#f59e0b";
      }}
      if (selectedObjectId === n.node_id) {{
        stroke = "#f8fafc";
      }}
      const w = 180;
      const h = 44;
      const rx = n.x - w / 2;
      const ry = n.y - h / 2;
      const shortLabel = n.label.length > 18 ? n.label.slice(0, 8) + "…" + n.label.slice(-6) : n.label;
      const shortSum = n.summary.length > 26 ? n.summary.slice(0, 25) + "…" : n.summary;
      svg += '<g class="graph-node" data-id="' + esc(n.node_id) + '" style="cursor:pointer;">';
      svg += '<rect x="' + rx + '" y="' + ry + '" width="' + w + '" height="' + h + '" rx="7" fill="' + fill + '" stroke="' + stroke + '" stroke-width="2"/>';
      svg += '<text x="' + n.x + '" y="' + (ry + 16) + '" fill="#f8fafc" font-size="11.5" font-weight="bold" text-anchor="middle" font-family="monospace">' + esc(shortLabel) + ' (r' + esc(n.revision) + ')</text>';
      svg += '<text x="' + n.x + '" y="' + (ry + 33) + '" fill="#94a3b8" font-size="10.5" text-anchor="middle">' + esc(shortSum) + '</text>';
      svg += '</g>';
    }});

    svg += '</svg>';
    container.innerHTML = svg;

    container.querySelectorAll(".graph-node").forEach(function(el) {{
      el.addEventListener("click", function() {{
        inspectObject(el.getAttribute("data-id"));
      }});
    }});
  }}

  function renderVersionObjectsTable(ver) {{
    const snap = BUNDLE.version_snapshots[String(ver)];
    const filterText = (document.getElementById("object-filter-input").value || "").toLowerCase();
    const tbody = document.getElementById("version-objects-tbody");
    const bucketsBar = document.getElementById("epistemic-buckets-bar");

    if (!snap) {{
      tbody.innerHTML = "";
      return;
    }}
    const eb = snap.epistemic_breakdown;
    bucketsBar.innerHTML = [
      '<span class="badge badge-active">Accepted Active (Evidence/Claim): ' + eb.accepted_active_object_ids.length + '</span>',
      '<span class="badge badge-purple">Unconfirmed Thesis / Unknown Conf: ' + eb.unconfirmed_thesis_or_unknown_confidence_ids.length + '</span>',
      '<span class="badge badge-retracted">Invalidated / Retracted / Review: ' + eb.invalidated_or_needs_review_object_ids.length + '</span>'
    ].join(" ");

    const keys = Object.keys(snap.objects).sort();
    const rows = [];
    keys.forEach(function(oid) {{
      const obj = snap.objects[oid];
      const hay = (oid + " " + obj.kind + " " + obj.validity + " " + obj.summary + " " + (obj.retraction_reason || "")).toLowerCase();
      if (filterText && hay.indexOf(filterText) === -1) return;
      const reasonHtml = obj.retraction_reason
        ? '<div style="color:#fca5a5; font-size:11.5px; margin-top:3px;">Retracted: ' + esc(obj.retraction_reason) + '</div>'
        : '';
      rows.push(
        '<tr class="clickable-row" data-id="' + esc(oid) + '">' +
        '<td class="mono"><strong>' + esc(oid) + '</strong></td>' +
        '<td class="mono">r' + esc(obj.revision) + '</td>' +
        '<td>' + kindBadge(obj.kind) + '</td>' +
        '<td>' + validityBadge(obj.validity) + '</td>' +
        '<td class="mono">' + esc(obj.confidence) + '</td>' +
        '<td>' + esc(obj.summary) + reasonHtml + '</td>' +
        '<td class="mono">' + esc((obj.links || []).length) + '</td>' +
        '</tr>'
      );
    }});
    tbody.innerHTML = rows.length ? rows.join("") : '<tr><td colspan="7" style="text-align:center; color:var(--muted);">No matching objects at this version.</td></tr>';
    tbody.querySelectorAll("tr.clickable-row").forEach(function(tr) {{
      tr.addEventListener("click", function() {{
        inspectObject(tr.getAttribute("data-id"));
      }});
    }});
  }}

  function renderScenariosAndMatrixAtVersion(ver) {{
    const snap = BUNDLE.version_snapshots[String(ver)] || {{}};
    const scen = snap.competing_scenarios || BUNDLE.competing_scenarios || {{ branches: [] }};
    const scenBadge = document.getElementById("scenarios-coexistence-badge");
    const scenContainer = document.getElementById("competing-scenarios-container");
    if (scenBadge && scenContainer) {{
      scenBadge.textContent = scen.coexisting_active_scenarios
        ? "COEXISTING ACTIVE SCENARIOS (" + scen.active_branch_count + ")"
        : "ACTIVE BRANCHES: " + (scen.active_branch_count || 0);
      scenBadge.className = scen.coexisting_active_scenarios ? "badge badge-active" : "badge badge-info";
      const branches = scen.branches || [];
      if (!branches.length) {{
        scenContainer.innerHTML = '<div style="color:var(--muted);">No scenario branches or theses committed at v' + esc(ver) + '.</div>';
      }} else {{
        const rows = branches.map(function(b) {{
          let roleClass = "badge-purple";
          if (b.branch_role === "BULL") roleClass = "badge-active";
          else if (b.branch_role === "BASE") roleClass = "badge-info";
          else if (b.branch_role === "BEAR") roleClass = "badge-retracted";
          const falsifierNote = (b.falsifiers && b.falsifiers.length)
            ? '<div style="font-size:11.5px; color:var(--muted); margin-top:3px;">Falsifiers: ' + esc(b.falsifiers.join(" | ")) + '</div>'
            : '';
          const retNote = b.retraction_reason
            ? '<div style="font-size:11.5px; color:#fca5a5; margin-top:3px;">Retracted: ' + esc(b.retraction_reason) + '</div>'
            : '';
          return '<tr class="clickable-row" data-id="' + esc(b.object_id) + '">' +
            '<td><span class="badge ' + roleClass + '">' + esc(b.branch_role) + '</span></td>' +
            '<td class="mono"><strong>' + esc(b.object_id) + '</strong> (r' + esc(b.revision) + ')</td>' +
            '<td>' + validityBadge(b.validity) + '</td>' +
            '<td class="mono">' + esc(b.confidence) + '</td>' +
            '<td class="mono">+' + esc(b.supports_count) + ' / -' + esc(b.contradicts_count) + ' (net ' + esc(b.net_support_score) + ')</td>' +
            '<td><strong>' + esc(b.hypothesis) + '</strong>: ' + esc(b.statement) + falsifierNote + retNote + '</td>' +
          '</tr>';
        }});
        scenContainer.innerHTML = '<table><thead><tr><th>Branch Role</th><th>Object ID</th><th>Validity</th><th>Conf</th><th>Support / Contradict</th><th>Hypothesis &amp; Statement</th></tr></thead><tbody>' + rows.join("") + '</tbody></table>';
        scenContainer.querySelectorAll("tr.clickable-row").forEach(function(tr) {{
          tr.addEventListener("click", function() {{ inspectObject(tr.getAttribute("data-id")); }});
        }});
      }}
    }}

    const mat = snap.metric_matrix || BUNDLE.metric_matrix || {{ periods: [], rows: [] }};
    const matBadge = document.getElementById("metric-matrix-badge");
    const matContainer = document.getElementById("metric-matrix-container");
    if (matBadge && matContainer) {{
      const periods = mat.periods || [];
      const mrows = mat.rows || [];
      matBadge.textContent = mrows.length + " series / " + periods.length + " periods";
      if (!mrows.length) {{
        matContainer.innerHTML = '<div style="color:var(--muted);">No structured numeric facts committed at v' + esc(ver) + '.</div>';
      }} else {{
        const pHeaders = periods.map(function(p) {{ return '<th class="mono">' + esc(p) + '</th>'; }}).join("");
        const bodyRows = mrows.map(function(r) {{
          const pCells = periods.map(function(p) {{
            const cell = (r.cells_by_period || {{}})[p];
            if (!cell) return '<td class="mono" style="color:var(--muted);">&mdash;</td>';
            return '<td class="mono"><strong>' + esc(cell.value) + '</strong> ' + esc(cell.unit) + '<div style="font-size:10.5px; color:var(--muted);">' + esc(cell.object_id) + '</div></td>';
          }}).join("");
          const deltaHtml = r.delta_pct !== null && r.delta_pct !== undefined
            ? '<span class="mono">' + esc(r.delta_pct) + '%</span>'
            : '<span class="mono" style="color:var(--muted);">&mdash;</span>';
          return '<tr><td><strong>' + esc(r.entity) + '</strong></td><td>' + esc(r.metric) + '</td><td class="mono">' + esc(r.unit) + '</td>' + pCells + '<td>' + deltaHtml + '</td></tr>';
        }});
        matContainer.innerHTML = '<table><thead><tr><th>Entity</th><th>Metric</th><th>Unit</th>' + pHeaders + '<th>Latest &Delta;%</th></tr></thead><tbody>' + bodyRows.join("") + '</tbody></table>';
      }}
    }}
  }}

  function inspectObject(objectId) {{
    selectedObjectId = objectId;
    const badge = document.getElementById("inspector-badge");
    const body = document.getElementById("inspector-body");
    badge.textContent = objectId;

    // Check if it is a source_snapshot
    const snapMatch = (BUNDLE.materials.snapshots || []).find(function(s) {{ return s.snapshot_id === objectId; }});
    if (snapMatch) {{
      body.innerHTML = [
        '<div style="margin-bottom:10px;">' + kindBadge("source_snapshot") + ' <span class="mono">' + esc(snapMatch.snapshot_id) + '</span></div>',
        '<p><strong>Publisher:</strong> ' + esc(snapMatch.publisher) + '</p>',
        '<p><strong>Locator:</strong> <span class="mono">' + esc(snapMatch.canonical_locator) + '</span></p>',
        '<p><strong>Published At:</strong> <span class="mono">' + esc(snapMatch.published_at) + '</span></p>',
        '<p><strong>Normalized SHA-256:</strong> <span class="mono">' + esc(snapMatch.normalized_hash.slice(0, 16)) + '…</span></p>',
        '<div><strong>Saved Material Preview:</strong><pre class="code-block">' + esc(snapMatch.preview || "(empty)") + '</pre></div>'
      ].join("");
      renderGraphAtVersion(currentVer);
      return;
    }}

    const hist = BUNDLE.object_histories[objectId];
    if (!hist || !hist.length) {{
      body.innerHTML = '<p style="color:var(--muted);">No canonical revision history found for ' + esc(objectId) + '.</p>';
      return;
    }}
    const latest = hist[hist.length - 1];
    const payload = latest.payload || {{}};
    const falsifiers = Array.isArray(payload.falsifiers) ? payload.falsifiers : [];

    let htmlParts = [
      '<div style="margin-bottom:10px; display:flex; gap:6px; align-items:center; flex-wrap:wrap;">' +
        kindBadge(latest.kind) + validityBadge(latest.validity) +
        '<span class="badge badge-info">conf: ' + esc(latest.confidence) + '</span>' +
      '</div>',
      '<p style="margin:6px 0;"><strong>Latest Statement (r' + esc(latest.revision) + ' @ v' + esc(latest.state_version) + '):</strong><br>' + esc(latest.summary) + '</p>'
    ];

    if (latest.retraction_reason) {{
      htmlParts.push('<div style="padding:8px 10px; background:rgba(239,68,68,0.14); border:1px solid rgba(239,68,68,0.4); border-radius:6px; color:#fca5a5; margin:8px 0;"><strong>Retraction / Invalidation Notice:</strong> ' + esc(latest.retraction_reason) + '</div>');
    }}
    if (falsifiers.length) {{
      htmlParts.push('<div style="margin:8px 0;"><strong>Registered Falsifiers:</strong><ul style="margin:4px 0 0 18px; padding:0;">' + falsifiers.map(function(f) {{ return '<li>' + esc(f) + '</li>'; }}).join("") + '</ul></div>');
    }}
    if (payload.snapshot_id) {{
      htmlParts.push('<p class="mono" style="margin:6px 0;"><strong>Source Snapshot:</strong> <a href="#" data-snap="' + esc(payload.snapshot_id) + '" style="color:var(--accent);">' + esc(payload.snapshot_id) + '</a> (locator: ' + esc(payload.locator || "N/A") + ')</p>');
    }}

    // Links on latest revision
    const links = latest.links || [];
    if (links.length) {{
      htmlParts.push('<div style="margin:10px 0;"><strong>Explicit Links (r' + esc(latest.revision) + '):</strong><ul style="margin:4px 0 0 18px; padding:0;">' +
        links.map(function(l) {{
          const relColor = l.relation === "contradicts" ? "#fca5a5" : "#86efac";
          return '<li class="mono"><span style="color:' + relColor + ';">' + esc(l.relation) + '</span> &rarr; ' + esc(l.target_id) + ' (r' + esc(l.target_revision) + ') — ' + esc(l.rationale) + '</li>';
        }}).join("") + '</ul></div>');
    }}

    // Full revision timeline
    htmlParts.push('<div style="margin-top:12px;"><strong>Revision History (' + hist.length + ' revisions):</strong>');
    hist.forEach(function(r) {{
      htmlParts.push(
        '<div style="border-top:1px solid var(--border); padding:6px 0; margin-top:6px; font-size:12.5px;">' +
        '<div class="mono"><strong>r' + esc(r.revision) + '</strong> &bull; v' + esc(r.state_version) + ' &bull; ' + validityBadge(r.validity) + ' &bull; commit: ' + esc(r.commit_id) + '</div>' +
        '<div style="color:var(--muted); margin-top:2px;">' + esc(r.summary) + '</div>' +
        '</div>'
      );
    }});
    htmlParts.push('</div>');

    body.innerHTML = htmlParts.join("");
    body.querySelectorAll("a[data-snap]").forEach(function(a) {{
      a.addEventListener("click", function(ev) {{
        ev.preventDefault();
        inspectObject(a.getAttribute("data-snap"));
      }});
    }});
    renderGraphAtVersion(currentVer);
  }}

  // Interactive E3 Diff computation between any two versions in browser
  function renderStateDiff(fromVer, toVer) {{
    const badge = document.getElementById("diff-status-badge");
    const cards = document.getElementById("diff-summary-cards");
    const tbody = document.getElementById("diff-changes-tbody");

    if (fromVer > toVer) {{
      badge.textContent = "INVALID_VERSION_ORDER (from > to)";
      badge.className = "badge badge-retracted";
      cards.innerHTML = "";
      tbody.innerHTML = '<tr><td colspan="7" style="color:#fca5a5;">from_version must be &le; to_version.</td></tr>';
      return;
    }}

    const fromSnap = BUNDLE.version_snapshots[String(fromVer)];
    const toSnap = BUNDLE.version_snapshots[String(toVer)];
    const fromObjs = (fromSnap && fromSnap.objects) || {{}};
    const toObjs = (toSnap && toSnap.objects) || {{}};
    const allIds = Array.from(new Set(Object.keys(fromObjs).concat(Object.keys(toObjs)))).sort();

    let added = 0, updated = 0, validityChanged = 0, retracted = 0, superseded = 0, unchanged = 0;
    const rows = [];

    allIds.forEach(function(oid) {{
      const oldObj = fromObjs[oid] || null;
      const newObj = toObjs[oid];
      if (!oldObj) {{
        added++;
        if (newObj.validity === "retracted") retracted++;
        if (newObj.validity === "superseded") superseded++;
        rows.push({{
          oid: oid,
          kind: newObj.kind,
          primary: "added",
          revText: "none &rarr; r" + newObj.revision,
          valText: "none &rarr; " + validityBadge(newObj.validity),
          confText: newObj.confidence,
          summary: newObj.summary,
          retraction: newObj.retraction_reason
        }});
        return;
      }}
      if (oldObj.revision === newObj.revision) {{
        unchanged++;
        return;
      }}
      let primary = "updated";
      if (oldObj.validity !== newObj.validity) {{
        validityChanged++;
        primary = "validity_changed";
      }}
      if (newObj.validity === "retracted" && (oldObj.validity !== "retracted" || oldObj.retraction_reason !== newObj.retraction_reason)) {{
        retracted++;
        primary = "retracted";
      }} else if (newObj.validity === "superseded" && (oldObj.validity !== "superseded" || oldObj.superseded_by !== newObj.superseded_by)) {{
        superseded++;
        primary = "superseded";
      }}
      if (primary === "updated") updated++;

      rows.push({{
        oid: oid,
        kind: newObj.kind,
        primary: primary,
        revText: "r" + oldObj.revision + " &rarr; r" + newObj.revision,
        valText: validityBadge(oldObj.validity) + " &rarr; " + validityBadge(newObj.validity),
        confText: oldObj.confidence + " &rarr; " + newObj.confidence,
        summary: newObj.summary,
        retraction: newObj.retraction_reason
      }});
    }});

    const changeStatus = rows.length > 0 ? "CHANGED" : "NO_CHANGE";
    badge.textContent = "v" + fromVer + " -> v" + toVer + " : " + changeStatus;
    badge.className = rows.length > 0 ? "badge badge-active" : "badge badge-info";

    cards.innerHTML = [
      '<span class="badge badge-info">Added: ' + added + '</span>',
      '<span class="badge badge-info">Updated: ' + updated + '</span>',
      '<span class="badge badge-warning">Validity Changed: ' + validityChanged + '</span>',
      '<span class="badge badge-retracted">Retracted: ' + retracted + '</span>',
      '<span class="badge badge-superseded">Superseded: ' + superseded + '</span>',
      '<span class="badge badge-active">Unchanged: ' + unchanged + '</span>'
    ].join(" ");

    tbody.innerHTML = rows.length ? rows.map(function(r) {{
      const retNote = r.retraction ? '<div style="color:#fca5a5; font-size:11.5px;">Reason: ' + esc(r.retraction) + '</div>' : '';
      return '<tr class="clickable-row" data-id="' + esc(r.oid) + '">' +
        '<td class="mono"><strong>' + esc(r.oid) + '</strong></td>' +
        '<td>' + kindBadge(r.kind) + '</td>' +
        '<td class="mono">' + esc(r.primary) + '</td>' +
        '<td class="mono">' + r.revText + '</td>' +
        '<td>' + r.valText + '</td>' +
        '<td class="mono">' + esc(r.confText) + '</td>' +
        '<td>' + esc(r.summary) + retNote + '</td>' +
      '</tr>';
    }}).join("") : '<tr><td colspan="7" style="text-align:center; color:var(--muted);">No Canonical State changes between v' + fromVer + ' and v' + toVer + '.</td></tr>';

    tbody.querySelectorAll("tr.clickable-row").forEach(function(tr) {{
      tr.addEventListener("click", function() {{
        inspectObject(tr.getAttribute("data-id"));
      }});
    }});
  }}

  // Render Commit Timeline
  function renderCommitTimeline() {{
    const container = document.getElementById("commit-timeline-container");
    const stepDiffs = BUNDLE.step_diffs || [];
    if (!stepDiffs.length) {{
      container.innerHTML = '<p style="color:var(--muted);">No commits recorded in workspace.</p>';
      return;
    }}
    container.innerHTML = stepDiffs.map(function(sd) {{
      const c = (sd.to_state && sd.to_state.commit) || {{}};
      const s = sd.summary;
      const changesList = (sd.object_changes || []).map(function(oc) {{
        return '<li class="mono"><strong>' + esc(oc.object_id) + '</strong> (' + esc(oc.kind) + '): ' + esc(oc.primary_change) + ' &rarr; r' + esc(oc.to.revision) + ' [' + esc(oc.to.validity) + '] — ' + esc(oc.to.summary) + '</li>';
      }}).join("");
      return '<div class="timeline-item">' +
        '<div style="display:flex; gap:10px; align-items:center; flex-wrap:wrap;">' +
          '<strong class="mono">v' + esc(sd.from_version) + ' &rarr; v' + esc(sd.to_version) + '</strong>' +
          '<span class="badge badge-info">commit: ' + esc(c.commit_id || "N/A") + '</span>' +
          '<span class="mono" style="color:var(--muted);">' + esc(c.committed_at || "") + '</span>' +
          '<span class="mono">added=' + s.added_count + ' updated=' + s.updated_count + ' retracted=' + s.retracted_count + '</span>' +
        '</div>' +
        '<ul style="margin:6px 0 0 18px; padding:0;">' + changesList + '</ul>' +
      '</div>';
    }}).join("");
  }}

  // Render Saved Materials & Reports
  function renderMaterialsAndReports() {{
    const snaps = BUNDLE.materials.snapshots || [];
    const snapsTbody = document.getElementById("snapshots-tbody");
    snapsTbody.innerHTML = snaps.length ? snaps.map(function(s) {{
      const synBadge = s.synthetic ? ' <span class="badge badge-warning">synthetic</span>' : '';
      return '<tr class="clickable-row" data-id="' + esc(s.snapshot_id) + '">' +
        '<td class="mono"><strong>' + esc(s.snapshot_id) + '</strong>' + synBadge + '</td>' +
        '<td><strong>' + esc(s.publisher) + '</strong><br><span class="mono" style="color:var(--muted);">' + esc(s.canonical_locator) + '</span></td>' +
        '<td class="mono">pub: ' + esc(s.published_at) + '<br>acq: ' + esc(s.acquired_at) + '</td>' +
        '<td class="mono">' + esc(s.provenance) + '</td>' +
        '<td class="mono">' + esc(s.normalized_hash.slice(0, 16)) + '…</td>' +
        '<td>' + esc(s.preview.slice(0, 180)) + (s.preview.length > 180 ? "…" : "") + '</td>' +
      '</tr>';
    }}).join("") : '<tr><td colspan="6" style="text-align:center; color:var(--muted);">No saved source snapshots.</td></tr>';

    snapsTbody.querySelectorAll("tr.clickable-row").forEach(function(tr) {{
      tr.addEventListener("click", function() {{
        inspectObject(tr.getAttribute("data-id"));
      }});
    }});

    const revDiffs = BUNDLE.materials.revision_diffs || [];
    const diffsContainer = document.getElementById("material-diffs-container");
    diffsContainer.innerHTML = revDiffs.length ? revDiffs.map(function(d) {{
      const statusBadge = d.identical_normalized_hash
        ? '<span class="badge badge-info">IDENTICAL_NORMALIZED_CONTENT</span>'
        : '<span class="badge badge-warning">MATERIAL_REVISION_CHANGED</span>';
      return '<div style="margin-bottom:12px;">' +
        '<div class="mono"><strong>' + esc(d.source_id) + '</strong> (' + esc(d.publisher) + '): ' +
        esc(d.from_snapshot_id) + ' &rarr; ' + esc(d.to_snapshot_id) + ' ' + statusBadge + '</div>' +
        (d.unified_diff ? '<pre class="code-block">' + esc(d.unified_diff) + '</pre>' : '') +
      '</div>';
    }}).join("") : '<p style="color:var(--muted);">No multi-snapshot revision diffs recorded.</p>';

    const reports = BUNDLE.report_builds || [];
    const repTbody = document.getElementById("reports-tbody");
    repTbody.innerHTML = reports.length ? reports.map(function(r) {{
      const alertHtml = r.has_correction_alert
        ? '<span class="badge badge-retracted">POST-PUBLICATION RETRACTION ALERT (' + r.post_publication_retractions.length + ')</span>' +
          '<div style="color:#fca5a5; font-size:11.5px; margin-top:4px;">' +
          r.post_publication_retractions.map(function(p) {{
            return esc(p.object_id) + ' &rarr; ' + esc(p.current_validity) + ' @ v' + esc(p.invalidated_at_version) + (p.retraction_reason ? ' (' + esc(p.retraction_reason) + ')' : '');
          }}).join("; ") + '</div>'
        : '<span class="badge badge-active">CLEAN</span>';
      return '<tr>' +
        '<td class="mono"><strong>' + esc(r.build_id) + '</strong></td>' +
        '<td class="mono">' + esc(r.window) + '</td>' +
        '<td class="mono">v' + esc(r.state_version) + '</td>' +
        '<td>' + alertHtml + '</td>' +
        '<td><div class="mono">sha256: ' + esc(r.artifact_hash.slice(0, 16)) + '…</div>' +
        (r.preview ? '<pre class="code-block">' + esc(r.preview.slice(0, 260)) + (r.preview.length > 260 ? "…" : "") + '</pre>' : '') + '</td>' +
      '</tr>';
    }}).join("") : '<tr><td colspan="5" style="text-align:center; color:var(--muted);">No report builds recorded.</td></tr>';
  }}

  // Render QA & Governance
  function renderQaAndGovernance() {{
    const qaGov = BUNDLE.qa_and_governance;
    const fCounts = qaGov.failure_counts_by_category || {{}};
    const cats = ["retrieval", "contract", "executor", "qa", "state", "policy"];
    document.getElementById("failure-category-grid").innerHTML = cats.map(function(c) {{
      const n = fCounts[c] || 0;
      return '<div class="kpi-card"><div class="kpi-label">WP3: ' + esc(c) + '</div><div class="kpi-val">' + esc(n) + '</div><div class="kpi-sub">attributed signals</div></div>';
    }}).join("");

    const fRecs = qaGov.failure_records || [];
    document.getElementById("failure-records-tbody").innerHTML = fRecs.length ? fRecs.map(function(f) {{
      return '<tr>' +
        '<td class="mono">' + esc(f.record_id) + '</td>' +
        '<td class="mono">' + esc(f.run_id) + '</td>' +
        '<td><span class="badge badge-warning">' + esc(f.category) + '</span></td>' +
        '<td class="mono">' + esc(f.record_kind) + '</td>' +
        '<td class="mono">' + esc(f.created_at) + '</td>' +
        '<td>' + esc(f.summary) + '</td>' +
      '</tr>';
    }}).join("") : '<tr><td colspan="6" style="text-align:center; color:var(--muted);">Zero failure signals recorded across runs.</td></tr>';

    const runs = qaGov.runs || [];
    document.getElementById("runs-tbody").innerHTML = runs.length ? runs.map(function(r) {{
      return '<tr>' +
        '<td class="mono"><strong>' + esc(r.run_id) + '</strong></td>' +
        '<td class="mono">' + esc(r.lifecycle) + ' / ' + esc(r.stage) + '</td>' +
        '<td class="mono">' + esc(r.completeness || "N/A") + '</td>' +
        '<td class="mono">' + esc(r.commit_disposition || "N/A") + '</td>' +
        '<td class="mono">' + esc(r.record_count) + '</td>' +
      '</tr>';
    }}).join("") : '<tr><td colspan="5" style="text-align:center; color:var(--muted);">No research runs recorded.</td></tr>';

    const qaReps = qaGov.qa_reports || [];
    document.getElementById("qa-reports-container").innerHTML = qaReps.map(function(q) {{
      const pBadge = q.passed ? '<span class="badge badge-active">QA PASSED</span>' : '<span class="badge badge-retracted">QA REJECTED</span>';
      const stages = (q.stage_results || []).map(function(sr) {{
        const stBadge = sr.passed ? '<span class="badge badge-active">PASS</span>' : '<span class="badge badge-retracted">FAIL</span>';
        return '<span class="mono" style="margin-right:10px;">' + esc(sr.stage) + ': ' + stBadge + '</span>';
      }}).join("");
      return '<div style="border-top:1px solid var(--border); padding-top:8px; margin-top:8px;">' +
        '<div class="mono"><strong>QA Record ' + esc(q.record_id) + '</strong> (Run: ' + esc(q.run_id) + ') ' + pBadge + '</div>' +
        '<div style="margin-top:4px;">' + stages + '</div>' +
      '</div>';
    }}).join("");

    document.getElementById("forecast-governance-note").innerHTML =
      '<span class="badge badge-warning">SAMPLE_READY = false</span> ' +
      '<span>Resolved scoreable forecasts: <strong>' + esc(BUNDLE.governance_notice.resolved_scoreable_forecast_count) + '</strong> (Empirical calibration gate requires mature cohort; diagnostic/single-sample runs are non-transferable).</span>';

    const forecasts = qaGov.forecasts || [];
    const forecastsTbody = document.getElementById("forecasts-tbody");
    forecastsTbody.innerHTML = forecasts.length ? forecasts.map(function(f) {{
      return '<tr class="clickable-row" data-id="' + esc(f.forecast_id) + '">' +
        '<td class="mono"><strong>' + esc(f.forecast_id) + '</strong></td>' +
        '<td class="mono">r' + esc(f.revision) + '</td>' +
        '<td class="mono">' + esc(f.status) + '</td>' +
        '<td class="mono">' + esc(f.scoreability) + '</td>' +
        '<td class="mono">' + esc(f.horizon_end) + '</td>' +
        '<td><span class="badge badge-info">' + esc(f.outcome_label) + '</span></td>' +
        '<td>' + esc(f.statement) + '</td>' +
      '</tr>';
    }}).join("") : '<tr><td colspan="7" style="text-align:center; color:var(--muted);">No Forecast Ledger claims in current workspace.</td></tr>';
    forecastsTbody.querySelectorAll("tr.clickable-row").forEach(function(tr) {{
      tr.addEventListener("click", function() {{
        inspectObject(tr.getAttribute("data-id"));
      }});
    }});
  }}

  // Event Listeners
  function syncVersion(ver) {{
    currentVer = Number(ver);
    verSelect.value = String(currentVer);
    verSlider.value = String(currentVer);
    renderGraphAtVersion(currentVer);
    renderVersionObjectsTable(currentVer);
    renderScenariosAndMatrixAtVersion(currentVer);
  }}

  verSelect.addEventListener("change", function() {{ syncVersion(verSelect.value); }});
  verSlider.addEventListener("input", function() {{ syncVersion(verSlider.value); }});
  document.getElementById("object-filter-input").addEventListener("input", function() {{
    renderVersionObjectsTable(currentVer);
  }});
  fromSelect.addEventListener("change", function() {{
    renderStateDiff(Number(fromSelect.value), Number(toSelect.value));
  }});
  toSelect.addEventListener("change", function() {{
    renderStateDiff(Number(fromSelect.value), Number(toSelect.value));
  }});

  document.querySelectorAll(".tab-btn").forEach(function(btn) {{
    btn.addEventListener("click", function() {{
      document.querySelectorAll(".tab-btn").forEach(function(b) {{ b.classList.remove("active"); }});
      document.querySelectorAll(".tab-pane").forEach(function(p) {{ p.classList.add("hidden"); }});
      btn.classList.add("active");
      const target = document.getElementById(btn.getAttribute("data-tab"));
      if (target) target.classList.remove("hidden");
    }});
  }});

  // Initial render
  syncVersion(currentVer);
  renderStateDiff(Number(fromSelect.value), Number(toSelect.value));
  renderCommitTimeline();
  renderMaterialsAndReports();
  renderQaAndGovernance();

  // Auto-select first object at current version if available
  const initObjs = Object.keys((BUNDLE.version_snapshots[String(currentVer)] || {{}}).objects || {{}}).sort();
  if (initObjs.length > 0) {{
    inspectObject(initObjs[0]);
  }}
}})();
</script>
</body>
</html>
"""


def export_workspace_html_report(
    workspace: Path | None,
    *,
    out_path: Path,
    from_version: int | None = None,
    to_version: int | None = None,
    title: str | None = None,
) -> dict[str, Any]:
    """Build and write a single-file offline HTML interactive report without mutating workspace."""
    if workspace is None:
        raise ValueError("EXPLICIT_EXISTING_WORKSPACE_REQUIRED")
    resolved_ws = workspace.resolve()
    resolved_out = out_path.resolve()

    if resolved_out == resolved_ws or resolved_ws in resolved_out.parents:
        raise ValueError("OUTPUT_INSIDE_WORKSPACE_FORBIDDEN")
    if resolved_out.exists() and resolved_out.is_dir():
        raise ValueError("OUTPUT_PATH_IS_DIRECTORY")

    bundle = build_workspace_visualization_bundle(
        resolved_ws,
        from_version=from_version,
        to_version=to_version,
    )
    html_text = render_workspace_html_report(bundle, title=title)
    html_bytes = html_text.encode("utf-8")
    digest = hashlib.sha256(html_bytes).hexdigest()

    resolved_out.parent.mkdir(parents=True, exist_ok=True)
    resolved_out.write_bytes(html_bytes)

    return {
        "operation": "report_html",
        "status": "OK",
        "workspace_id": bundle["workspace"]["workspace_id"],
        "topic_id": bundle["workspace"]["topic_id"],
        "mode": bundle["workspace"]["mode"],
        "current_state_version": bundle["workspace"]["current_state_version"],
        "from_version": bundle["selected_range"]["from_version"],
        "to_version": bundle["selected_range"]["to_version"],
        "output_path": str(resolved_out),
        "output_sha256": digest,
        "byte_length": len(html_bytes),
        "summary": bundle["summary"],
        "governance_notice": bundle["governance_notice"],
    }
