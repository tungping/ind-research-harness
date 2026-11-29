"""Read saved snapshot material, without initializing or repairing its workspace.

Each call uses one rollback-journal SQLite read transaction. Search scans its
entire source scope before pagination; damaged candidates make it incomplete.
This is saved-content inspection, not official-full-text or semantic acceptance.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from irh.application.workspace import load_workspace_config
from irh.infrastructure.artifacts.store import ArtifactStore
from irh.infrastructure.persistence.database import get_head_revision

UNKNOWN = "UNKNOWN"
MAX_BYTES = 20 * 1024 * 1024
SAVED_SCHEMA = "irh.offline-saved-content-observation.v1"


def _artifact(
    connection: sqlite3.Connection, store: ArtifactStore, digest: Any
) -> tuple[bytes, str]:
    if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        raise ValueError("INVALID_ARTIFACT_HASH")
    row = connection.execute("SELECT * FROM artifacts WHERE sha256=?", (digest,)).fetchone()
    if row is None:
        raise ValueError("MISSING_ARTIFACT_METADATA")
    relative = f"artifacts/sha256/{digest[:2]}/{digest}"
    if row["relative_path"] != relative:
        raise ValueError("INVALID_CAS_PATH")
    target = store.artifacts_base / digest[:2] / digest
    current = store.root_path
    for component in Path(relative).parts:
        current = current / component
        if current.is_symlink():
            raise ValueError("SYMLINK_CAS_PATH")
    if target.resolve() != store.root_path / relative:
        raise ValueError("INVALID_CAS_RESOLUTION")
    if not target.is_file():
        raise ValueError("MISSING_ARTIFACT_FILE")
    size = row["byte_size"]
    if not isinstance(size, int) or size < 0:
        raise ValueError("INVALID_ARTIFACT_SIZE")
    if size > MAX_BYTES or target.stat().st_size > MAX_BYTES:
        raise ValueError("ARTIFACT_OVER_20_MIB")
    # Bounded even if the file grows between stat and read; never truncate as success.
    with target.open("rb") as stream:
        data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("ARTIFACT_OVER_20_MIB")
    if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("ARTIFACT_BYTES_MISMATCH")
    return data, row["media_type"]


def _time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.astimezone(UTC) if parsed.utcoffset() is not None else None
    except (ValueError, OverflowError):
        return None


def _material(
    connection: sqlite3.Connection, store: ArtifactStore, snapshot: sqlite3.Row
) -> dict[str, Any]:
    item = dict(snapshot)
    item.pop("provenance")
    item["synthetic"] = bool(item["synthetic"])
    item.update(
        title=UNKNOWN,
        content_role=UNKNOWN,
        body=None,
        body_hash=None,
        body_status="UNKNOWN",
        limitations=[],
        issues=[],
        candidate_links=[],
        published_temporal={"raw_text": UNKNOWN, "normalized_value": UNKNOWN, "precision": UNKNOWN},
    )
    for key in ("acquired_at", "available_at", "published_at", "event_time", "data_period"):
        item[key] = item[key] or UNKNOWN
    item["acquired_at_saved"] = snapshot["acquired_at"] or UNKNOWN
    acquired = _time(snapshot["acquired_at"])
    item["acquired_at_utc"] = acquired.isoformat() if acquired else UNKNOWN
    if acquired is None:
        item["acquired_at"] = UNKNOWN
        item["limitations"].append("UNKNOWN_ACQUISITION_TIME")
    source = connection.execute(
        "SELECT * FROM sources WHERE source_id=?", (snapshot["source_id"],)
    ).fetchone()
    item.update(
        {
            key: source[key] if source else UNKNOWN
            for key in ("publisher", "canonical_locator", "source_type")
        }
    )
    observations = [
        dict(row)
        for row in connection.execute(
            "SELECT observation_id,locator,text_hash,identity_key FROM observations "
            "WHERE snapshot_id=? ORDER BY observation_id",
            (snapshot["snapshot_id"],),
        )
    ]
    item["observations"] = observations
    if any(
        not isinstance(o["text_hash"], str) or re.fullmatch(r"[0-9a-f]{64}", o["text_hash"]) is None
        for o in observations
    ):
        item["issues"].append({"component": "observation", "error": "INVALID_TEXT_HASH"})
    if source is None:
        item["issues"].append({"component": "source", "error": "MISSING_SOURCE"})
    artifacts: dict[str, tuple[bytes, str]] = {}
    for name in ("raw", "normalized"):
        try:
            artifacts[name] = _artifact(connection, store, snapshot[f"{name}_hash"])
        except (ValueError, OSError) as exc:
            item["issues"].append({"component": name, "error": str(exc)})
    try:
        provenance = json.loads(snapshot["provenance"])
    except (ValueError, TypeError):
        provenance = None
    saved = isinstance(provenance, dict) and provenance.get("schema") == SAVED_SCHEMA
    try:
        if saved:
            assert isinstance(provenance, dict)
            fields = provenance["fields"]
            role = provenance["document_role"]
            title = fields["title"]["value"]
            declared_body = fields["body"]["value"]
            if (
                role not in {"article", "listing"}
                or not isinstance(title, str)
                or not isinstance(declared_body, str)
            ):
                raise ValueError("INVALID_SAVED_INTERPRETATION")
            # The saved body declaration is binding input, never a display fallback.
            item.update(
                title=title or UNKNOWN,
                content_role=role,
                fields={key: value for key, value in fields.items() if key != "body"},
                published_temporal=provenance["published_temporal"],
                candidate_links=provenance["candidate_links"],
            )
            if not isinstance(provenance["limitations"], list) or not isinstance(
                item["candidate_links"], list
            ):
                raise ValueError("INVALID_SAVED_INTERPRETATION")
            item["limitations"].extend(provenance["limitations"])
            binding = provenance["provenance"]
            canonical = fields["canonical_url"]["value"]
            if (
                source is None
                or provenance["source_id"] != source["identity_key"]
                or binding["raw_sha256"] != snapshot["raw_hash"]
                or binding["declared_url"] != item["canonical_locator"]
                or canonical not in {UNKNOWN, item["canonical_locator"]}
                or item["published_temporal"]["normalized_value"] != snapshot["published_at"]
            ):
                raise ValueError("PROVENANCE_BINDING_MISMATCH")
            if "raw" in artifacts and binding["raw_byte_length"] != len(artifacts["raw"][0]):
                raise ValueError("PROVENANCE_RAW_SIZE_MISMATCH")
            has_body = role == "article" and declared_body not in {UNKNOWN, ""}
            if has_body:
                item["body_status"] = "UNVERIFIED"
                body_observations = [
                    o for o in observations if o["locator"] == "saved-content/body"
                ]
                if not body_observations or any(
                    o["text_hash"] != snapshot["normalized_hash"]
                    or o["identity_key"]
                    != f"{snapshot['snapshot_id']}:saved-content/body:{snapshot['normalized_hash']}"
                    for o in body_observations
                ):
                    raise ValueError("BODY_OBSERVATION_MISMATCH")
                if "normalized" in artifacts:
                    data, media = artifacts["normalized"]
                    if media != "text/plain" or data.decode("utf-8") != declared_body:
                        raise ValueError("BODY_PROVENANCE_MISMATCH")
                    item.update(
                        body=data.decode("utf-8"),
                        body_hash=snapshot["normalized_hash"],
                        body_status="VERIFIED_SAVED_ARTICLE",
                    )
            else:
                item["body_status"] = "DECLARED_NO_BODY"
                item["limitations"].append("ONLY_SAVED_TITLE_SEARCHABLE")
                if any(o["locator"] == "saved-content/body" for o in observations):
                    raise ValueError("UNEXPECTED_BODY_OBSERVATION")
                if "normalized" in artifacts:
                    data, media = artifacts["normalized"]
                    expected = {
                        key: provenance[key]
                        for key in (
                            "fields",
                            "document_role",
                            "candidate_links",
                            "published_temporal",
                            "limitations",
                        )
                    }
                    if media != "application/json" or json.loads(data.decode("utf-8")) != expected:
                        raise ValueError("METADATA_PROVENANCE_MISMATCH")
        else:
            item["limitations"].append("LEGACY_INTERPRETATION_UNKNOWN_NOT_OFFICIAL_FULL_TEXT")
            if "normalized" in artifacts:
                data, media = artifacts["normalized"]
                if media == "text/plain":
                    item.update(
                        body=data.decode("utf-8"),
                        body_hash=snapshot["normalized_hash"],
                        body_status="VERIFIED_SAVED_TEXT_UNKNOWN_ROLE",
                    )
                else:
                    item["body_status"] = "UNSUPPORTED_OR_METADATA_ONLY"
                    item["limitations"].append("NORMALIZED_FORMAT_NOT_SEARCHED")
    except (ValueError, KeyError, TypeError) as exc:
        item["issues"].append({"component": "interpretation", "error": str(exc)})
    if item["issues"]:
        # Do not expose a seemingly verified full body with damaged lineage/raw.
        item.update(body=None, body_hash=None, body_status="UNVERIFIED")
    item["limitations"].append("SAVED_CONTENT_ONLY_NO_FETCH_NO_SEMANTIC_ACCEPTANCE")
    return item


def _comparison(
    connection: sqlite3.Connection,
    store: ArtifactStore,
    snapshots: list[sqlite3.Row],
) -> dict[str, Any]:
    old, new = [_material(connection, store, row) for row in snapshots]
    components: dict[str, Any] = {}
    for component in ("raw", "normalized"):
        try:
            left, _ = _artifact(connection, store, old[f"{component}_hash"])
            right, _ = _artifact(connection, store, new[f"{component}_hash"])
            components[component] = {"status": "NO_CHANGE" if left == right else "CHANGED"}
        except (ValueError, OSError) as exc:
            components[component] = {"status": "UNAVAILABLE", "error": str(exc)}
    keys = (
        "title",
        "content_role",
        "published_at",
        "published_temporal",
        "event_time",
        "data_period",
        "fields",
        "candidate_links",
    )
    metadata = {
        key: {"old": old.get(key, UNKNOWN), "new": new.get(key, UNKNOWN)}
        for key in keys
        if old.get(key, UNKNOWN) != new.get(key, UNKNOWN)
    }
    body: dict[str, Any] = {"status": "UNAVAILABLE", "unified_diff": None}
    complete = isinstance(old["body"], str) and isinstance(new["body"], str)
    if complete:
        left_lines = old["body"].splitlines(keepends=True)
        right_lines = new["body"].splitlines(keepends=True)
        delta = list(
            difflib.unified_diff(
                left_lines,
                right_lines,
                fromfile=old["snapshot_id"],
                tofile=new["snapshot_id"],
            )
        )
        rendered = "".join(
            line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"
            for line in delta
        )
        changes = [
            {"operation": tag, "old_lines": left_lines[i:j], "new_lines": right_lines[k:end]}
            for tag, i, j, k, end in difflib.SequenceMatcher(
                None,
                left_lines,
                right_lines,
                autojunk=False,
            ).get_opcodes()
            if tag != "equal"
        ]
        body = {
            "status": "NO_CHANGE" if old["body"] == new["body"] else "CHANGED",
            "unified_diff": rendered,
            "changes": changes,
            "old_ends_with_lf": old["body"].endswith("\n"),
            "new_ends_with_lf": new["body"].endswith("\n"),
            "summary": {
                "removed_lines": sum(len(c["old_lines"]) for c in changes),
                "added_lines": sum(len(c["new_lines"]) for c in changes),
            },
        }
    components["body"] = body
    return {
        "operation": "diff",
        "status": "COMPLETE_SAVED_TEXT_COMPARISON" if complete else "PARTIAL",
        "complete": complete,
        "direction": "explicit arguments OLD -> NEW; not chronological inference",
        "old": old,
        "new": new,
        "components": components,
        "metadata_changes": metadata,
        "issues": [
            {"snapshot_id": item["snapshot_id"], **issue}
            for item in (old, new)
            for issue in item["issues"]
        ],
        "scope": "Saved bytes/text only; no fetch, semantic claim, or filesystem atomicity. "
        "Raw changes alone do not establish packaging-only changes.",
    }


def browse_material(
    workspace: Path | None,
    operation: str,
    *,
    snapshot_id: str | None = None,
    new_snapshot_id: str | None = None,
    source_id: str | None = None,
    query: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """List/show/search one transaction's saved materials; no writes or recovery.

    Invalid workspace/IDs raise ValueError/OSError/SQLite errors. Candidate
    damage is returned as PARTIAL with all scoped issues, including off-page
    candidates. A complete search means only the explicitly saved text scope.
    """
    if operation not in {"list", "show", "search", "diff"} or not 1 <= limit <= 200 or offset < 0:
        raise ValueError("INVALID_MATERIAL_ARGUMENTS")
    if operation == "search" and (query is None or not query.strip()):
        raise ValueError("EMPTY_QUERY")
    if workspace is None:
        raise ValueError("EXPLICIT_EXISTING_WORKSPACE_REQUIRED")
    workspace = workspace.resolve()
    if not workspace.is_dir():
        raise ValueError("WORKSPACE_NOT_FOUND")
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
    # Existing sidecars may require recovery. Never perform it as a browser.
    if any(Path(str(db) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
        raise ValueError("BLOCKED_DATABASE_SIDECAR")
    connection = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, isolation_level=None)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("BEGIN")
        if connection.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
            raise ValueError("BLOCKED_WAL_OR_UNSUPPORTED_JOURNAL")
        revisions = connection.execute("SELECT version_num FROM alembic_version").fetchall()
        if len(revisions) != 1 or revisions[0][0] != get_head_revision():
            raise ValueError("UNSUPPORTED_SCHEMA")
        if (
            connection.execute(
                "SELECT workspace_id FROM workspace_meta WHERE workspace_id=?",
                (config.workspace_id,),
            ).fetchone()
            is None
        ):
            raise ValueError("WORKSPACE_ID_MISMATCH")
        if (
            source_id is not None
            and connection.execute(
                "SELECT source_id FROM sources WHERE source_id=?", (source_id,)
            ).fetchone()
            is None
        ):
            raise ValueError("UNKNOWN_SOURCE")
        if operation == "diff":
            pair = []
            for identifier in (snapshot_id, new_snapshot_id):
                row = connection.execute(
                    "SELECT * FROM source_snapshots WHERE snapshot_id=?",
                    (identifier,),
                ).fetchone()
                if row is None:
                    raise ValueError("UNKNOWN_SNAPSHOT")
                pair.append(row)
            if pair[0]["source_id"] != pair[1]["source_id"]:
                raise ValueError("CROSS_SOURCE_COMPARISON_REJECTED")
            return _comparison(connection, ArtifactStore(workspace, readonly=True), pair)
        if operation == "show":
            snapshots = connection.execute(
                "SELECT * FROM source_snapshots WHERE snapshot_id=?", (snapshot_id,)
            ).fetchall()
            if not snapshots:
                raise ValueError("UNKNOWN_SNAPSHOT")
        else:
            snapshots = connection.execute(
                "SELECT * FROM source_snapshots" + (" WHERE source_id=?" if source_id else ""),
                (source_id,) if source_id else (),
            ).fetchall()
        store = ArtifactStore(workspace, readonly=True)
        materials = [_material(connection, store, row) for row in snapshots]
        materials.sort(key=lambda item: item["snapshot_id"])
        materials.sort(
            key=lambda item: (
                item["acquired_at_utc"] != UNKNOWN,
                _time(item["acquired_at"]) or datetime.min.replace(tzinfo=UTC),
            ),
            reverse=True,
        )
        issues = [
            {"snapshot_id": item["snapshot_id"], **issue}
            for item in materials
            for issue in item["issues"]
        ]
        limitations = [
            {"snapshot_id": item["snapshot_id"], "limitations": item["limitations"]}
            for item in materials
        ]
        candidates = len(materials)
        if operation == "search":
            assert query is not None
            matches = []
            for item in materials:
                where = [
                    field
                    for field in ("title", "body")
                    if item[field] not in {None, UNKNOWN}
                    and query.casefold() in item[field].casefold()
                ]
                if where:
                    item["matched_fields"] = where
                    # Prefix is deterministic, without incorrect casefold-to-original indexes.
                    item["snippet"] = (item["body"] if "body" in where else item["title"])[:240]
                    matches.append(item)
            materials = matches
        total = len(materials)
        page = materials if operation == "show" else materials[offset : offset + limit]
        return {
            "status": "PARTIAL" if issues else "COMPLETE_SAVED_CONTENT_SCOPE",
            "complete": not issues,
            "operation": operation,
            "query": query,
            "match_rule": "literal str.casefold substring; no Unicode normalization",
            "source_id": source_id,
            "scanned": candidates,
            "total": total,
            "offset": offset,
            "limit": limit,
            "returned": len(page),
            "has_more": offset + len(page) < total,
            "items": page,
            "issues": issues,
            "scope_limitations": limitations,
        }
    finally:
        if connection.in_transaction:
            connection.rollback()
        connection.close()
