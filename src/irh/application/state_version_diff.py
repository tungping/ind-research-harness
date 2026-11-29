"""Read-only comparison between two committed Canonical State versions (E3).

Uses a single rollback-journal SQLite read transaction (?mode=ro) without
initializing, recovering, or mutating the workspace. Both endpoints and their
links are reconstructed strictly as of their respective state_version cutoffs.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from irh.application.workspace import load_workspace_config
from irh.contracts.canonical import (
    ConfidenceLevel,
    LinkRelation,
    ObjectKind,
    ValidityStatus,
)
from irh.infrastructure.persistence.database import get_head_revision

VALID_KINDS = frozenset(item.value for item in ObjectKind)
VALID_VALIDITIES = frozenset(item.value for item in ValidityStatus)
VALID_CONFIDENCES = frozenset(item.value for item in ConfidenceLevel)
VALID_RELATIONS = frozenset(item.value for item in LinkRelation)


def _summary_text(payload: dict[str, Any]) -> str:
    for key in ("statement", "extracted_text", "raw_text", "question_text", "hypothesis", "title"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def _commit_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "commit_id": row["commit_id"],
        "state_version": row["state_version"],
        "parent_version": row["parent_version"],
        "proposal_id": row["proposal_id"],
        "run_id": row["run_id"],
        "policy_id": row["policy_id"],
        "committed_at": row["committed_at"],
    }


def _validate_and_load_commits(
    connection: sqlite3.Connection, current_state_version: int
) -> dict[int, dict[str, Any]]:
    rows = connection.execute("SELECT * FROM commits ORDER BY state_version ASC").fetchall()
    if current_state_version == 0:
        if rows:
            raise ValueError("BROKEN_COMMIT_LINEAGE")
        return {}
    if len(rows) != current_state_version:
        raise ValueError("BROKEN_COMMIT_LINEAGE")
    by_version: dict[int, dict[str, Any]] = {}
    seen_ids: set[str] = set()
    for expected_version, row in enumerate(rows, start=1):
        version = row["state_version"]
        parent = row["parent_version"]
        commit_id = row["commit_id"]
        if (
            not isinstance(version, int)
            or version != expected_version
            or not isinstance(parent, int)
            or parent != expected_version - 1
            or not isinstance(commit_id, str)
            or not commit_id.strip()
            or commit_id in seen_ids
            or not isinstance(row["policy_id"], str)
            or not row["policy_id"].strip()
            or not isinstance(row["committed_at"], str)
            or not row["committed_at"].strip()
        ):
            raise ValueError("BROKEN_COMMIT_LINEAGE")
        proposal_id = row["proposal_id"]
        if proposal_id is not None:
            proposal = connection.execute(
                "SELECT base_state_version FROM proposals WHERE proposal_id=?",
                (proposal_id,),
            ).fetchone()
            if proposal is not None and proposal["base_state_version"] != parent:
                raise ValueError("COMMIT_PROPOSAL_LINEAGE_MISMATCH")
        outcomes = connection.execute(
            "SELECT disposition, resulting_state_version FROM commit_outcomes WHERE commit_id=?",
            (commit_id,),
        ).fetchall()
        for outcome in outcomes:
            if (
                outcome["disposition"] != "committed"
                or outcome["resulting_state_version"] != version
            ):
                raise ValueError("COMMIT_OUTCOME_LINEAGE_MISMATCH")
        seen_ids.add(commit_id)
        by_version[version] = _commit_dict(row)
    return by_version


def _load_validated_revisions_and_links(
    connection: sqlite3.Connection,
    commits_by_version: dict[int, dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[tuple[str, int], list[dict[str, Any]]]]:
    commits_by_id = {c["commit_id"]: c for c in commits_by_version.values()}
    rev_rows = connection.execute(
        "SELECT * FROM canonical_revisions ORDER BY object_id ASC, revision ASC"
    ).fetchall()
    revisions: list[dict[str, Any]] = []
    by_key: dict[tuple[str, int], dict[str, Any]] = {}
    by_object: dict[str, list[dict[str, Any]]] = {}

    for row in rev_rows:
        object_id = row["object_id"]
        revision = row["revision"]
        commit_id = row["commit_id"]
        kind = row["kind"]
        validity = row["validity"]
        confidence = row["confidence"]
        if (
            not isinstance(object_id, str)
            or not object_id.strip()
            or not isinstance(revision, int)
            or revision < 1
            or commit_id not in commits_by_id
            or kind not in VALID_KINDS
            or validity not in VALID_VALIDITIES
            or confidence not in VALID_CONFIDENCES
            or not isinstance(row["topic_id"], str)
            or not row["topic_id"].strip()
        ):
            raise ValueError("BROKEN_REVISION_LINEAGE")
        try:
            payload = json.loads(row["payload_json"])
        except Exception as exc:
            raise ValueError("INVALID_REVISION_PAYLOAD_JSON") from exc
        if not isinstance(payload, dict):
            raise ValueError("INVALID_REVISION_PAYLOAD_JSON")

        commit = commits_by_id[commit_id]
        entry = {
            "object_id": object_id,
            "revision": revision,
            "kind": kind,
            "topic_id": row["topic_id"],
            "validity": validity,
            "confidence": confidence,
            "superseded_by": row["superseded_by"],
            "retraction_reason": row["retraction_reason"],
            "payload": payload,
            "search_text": row["search_text"] or "",
            "summary": _summary_text(payload),
            "commit_id": commit_id,
            "state_version": commit["state_version"],
            "parent_version": commit["parent_version"],
            "proposal_id": commit["proposal_id"],
            "run_id": commit["run_id"],
            "policy_id": commit["policy_id"],
            "committed_at": commit["committed_at"],
        }
        revisions.append(entry)
        by_key[(object_id, revision)] = entry
        by_object.setdefault(object_id, []).append(entry)

    for object_id, obj_revs in by_object.items():
        prev_state_version = 0
        for expected_rev, item in enumerate(obj_revs, start=1):
            if item["revision"] != expected_rev or item["state_version"] < prev_state_version:
                raise ValueError(f"BROKEN_REVISION_SEQUENCE:{object_id}")
            prev_state_version = item["state_version"]

    link_rows = connection.execute(
        "SELECT * FROM canonical_links "
        "ORDER BY owner_id ASC, owner_revision ASC, target_id ASC, target_revision ASC, relation ASC"
    ).fetchall()
    links_by_owner: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for row in link_rows:
        owner_key = (row["owner_id"], row["owner_revision"])
        target_key = (row["target_id"], row["target_revision"])
        relation = row["relation"]
        if (
            owner_key not in by_key
            or target_key not in by_key
            or relation not in VALID_RELATIONS
            or row["owner_id"] == row["target_id"]
        ):
            raise ValueError("ORPHAN_OR_INVALID_CANONICAL_LINK")
        owner_rev = by_key[owner_key]
        target_rev = by_key[target_key]
        if target_rev["state_version"] > owner_rev["state_version"]:
            raise ValueError("LINK_TARGET_AFTER_OWNER_COMMIT")
        links_by_owner.setdefault(owner_key, []).append(
            {
                "owner_id": row["owner_id"],
                "owner_revision": row["owner_revision"],
                "target_id": row["target_id"],
                "target_revision": row["target_revision"],
                "relation": relation,
                "rationale": row["rationale"],
                "qa_record_id": row["qa_record_id"],
                "target_kind": target_rev["kind"],
                "target_bound_commit_id": target_rev["commit_id"],
                "target_bound_state_version": target_rev["state_version"],
            }
        )

    return revisions, links_by_owner


def _snapshot_at_version(
    version: int,
    commits_by_version: dict[int, dict[str, Any]],
    revisions: list[dict[str, Any]],
    links_by_owner: dict[tuple[str, int], list[dict[str, Any]]],
) -> dict[str, Any]:
    effective_by_id: dict[str, dict[str, Any]] = {}
    for rev in revisions:
        if rev["state_version"] <= version:
            effective_by_id[rev["object_id"]] = rev

    objects: dict[str, dict[str, Any]] = {}
    active_links: list[dict[str, Any]] = []
    for object_id in sorted(effective_by_id):
        base = dict(effective_by_id[object_id])
        owner_links = links_by_owner.get((object_id, base["revision"]), [])
        resolved_links: list[dict[str, Any]] = []
        for link in owner_links:
            target_eff = effective_by_id.get(link["target_id"])
            if target_eff is None or target_eff["state_version"] > version:
                raise ValueError("LINK_TARGET_MISSING_AT_CUTOFF")
            resolved = {
                **link,
                "target_effective_revision_at_version": target_eff["revision"],
                "target_validity_at_version": target_eff["validity"],
                "target_confidence_at_version": target_eff["confidence"],
            }
            resolved_links.append(resolved)
            active_links.append(resolved)
        base["links"] = resolved_links
        objects[object_id] = base

    accepted_active_ids = [
        oid
        for oid, obj in objects.items()
        if obj["validity"] == ValidityStatus.ACTIVE.value
        and obj["kind"] in {ObjectKind.EVIDENCE.value, ObjectKind.CLAIM.value}
        and obj["confidence"] != ConfidenceLevel.UNKNOWN.value
    ]
    unconfirmed_or_unknown_ids = [
        oid
        for oid, obj in objects.items()
        if obj["validity"] == ValidityStatus.ACTIVE.value
        and (
            obj["kind"] == ObjectKind.THESIS.value
            or obj["confidence"] == ConfidenceLevel.UNKNOWN.value
        )
    ]
    invalidated_or_review_ids = [
        oid for oid, obj in objects.items() if obj["validity"] != ValidityStatus.ACTIVE.value
    ]

    return {
        "state_version": version,
        "commit": commits_by_version.get(version) if version > 0 else None,
        "object_count": len(objects),
        "active_object_count": sum(
            1 for obj in objects.values() if obj["validity"] == ValidityStatus.ACTIVE.value
        ),
        "link_count": len(active_links),
        "objects": objects,
        "links": active_links,
        "epistemic_breakdown": {
            "accepted_active_object_ids": accepted_active_ids,
            "unconfirmed_thesis_or_unknown_confidence_ids": unconfirmed_or_unknown_ids,
            "invalidated_or_needs_review_object_ids": invalidated_or_review_ids,
        },
    }


def _payload_diff(old_payload: dict[str, Any], new_payload: dict[str, Any]) -> dict[str, Any]:
    old_keys = set(old_payload)
    new_keys = set(new_payload)
    added_keys = {k: new_payload[k] for k in sorted(new_keys - old_keys)}
    removed_keys = {k: old_payload[k] for k in sorted(old_keys - new_keys)}
    modified_keys = {
        k: {"from": old_payload[k], "to": new_payload[k]}
        for k in sorted(old_keys & new_keys)
        if old_payload[k] != new_payload[k]
    }
    return {
        "added_keys": added_keys,
        "removed_keys": removed_keys,
        "modified_keys": modified_keys,
    }


def _link_identity(link: dict[str, Any]) -> tuple[str, str, int, str, str, str | None]:
    return (
        link["owner_id"],
        link["target_id"],
        link["target_revision"],
        link["relation"],
        link["rationale"],
        link["qa_record_id"],
    )


def diff_state_versions(
    workspace: Path | None,
    *,
    from_version: int,
    to_version: int,
) -> dict[str, Any]:
    """Compare two Canonical State versions in a single read-only SQLite transaction."""
    if (
        isinstance(from_version, bool)
        or isinstance(to_version, bool)
        or not isinstance(from_version, int)
        or not isinstance(to_version, int)
    ):
        raise ValueError("INVALID_STATE_VERSION_TYPE")
    if from_version < 0 or to_version < 0:
        raise ValueError("NEGATIVE_STATE_VERSION")
    if from_version > to_version:
        raise ValueError("INVALID_VERSION_ORDER")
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
        if not isinstance(current_state_version, int) or current_state_version < 0:
            raise ValueError("INVALID_WORKSPACE_STATE_VERSION")
        if to_version > current_state_version:
            raise ValueError("UNKNOWN_OR_FUTURE_STATE_VERSION")

        commits_by_version = _validate_and_load_commits(connection, current_state_version)
        all_revisions, links_by_owner = _load_validated_revisions_and_links(
            connection, commits_by_version
        )

        from_snapshot = _snapshot_at_version(
            from_version, commits_by_version, all_revisions, links_by_owner
        )
        to_snapshot = _snapshot_at_version(
            to_version, commits_by_version, all_revisions, links_by_owner
        )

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
            old_link_keys = [_link_identity(lnk) for lnk in old_obj["links"]]
            new_link_keys = [_link_identity(lnk) for lnk in new_obj["links"]]
            if old_link_keys != new_link_keys:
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
                or old_lnk["target_confidence_at_version"]
                != new_lnk["target_confidence_at_version"]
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
                        "to_target_effective_revision": new_lnk[
                            "target_effective_revision_at_version"
                        ],
                        "from_target_validity": old_lnk["target_validity_at_version"],
                        "to_target_validity": new_lnk["target_validity_at_version"],
                    }
                )

        has_changes = bool(object_changes or added_links or removed_links or target_state_changes)
        change_status = "CHANGED" if has_changes else "NO_CHANGE"

        return {
            "operation": "state_diff",
            "status": "COMPLETE_STATE_VERSION_COMPARISON",
            "change_status": change_status,
            "workspace_id": config.workspace_id,
            "topic_id": config.topic_id,
            "current_state_version": current_state_version,
            "from_version": from_version,
            "to_version": to_version,
            "direction": "explicit ordered state versions from_version -> to_version",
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
            "added_objects": added_objects,
            "updated_objects": updated_objects,
            "validity_changed_objects": validity_changed_objects,
            "retracted_objects": retracted_objects,
            "superseded_objects": superseded_objects,
            "unchanged_object_ids": unchanged_object_ids,
            "link_changes": {
                "added_links": added_links,
                "removed_links": removed_links,
                "target_state_changes": target_state_changes,
            },
            "scope": (
                "Committed Canonical State revisions and links only (version 0 is empty state). "
                "Uncommitted saved materials/observations are not Canonical State changes. "
                "Item4 public propose/commit v1 creates revision 1 objects; higher revisions "
                "(retract, supersede, revision>1 updates) come from state retract or StateAuthority."
            ),
        }
    finally:
        if connection.in_transaction:
            connection.rollback()
        connection.close()
