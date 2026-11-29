"""Explicit saved revision pairs through public CLI, with zero-write facts."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, cast

import pytest

from irh.application import material_browser
from irh.infrastructure.artifacts.store import ArtifactStore
from tests.integration.test_material_browser import cli, mutate, read, tree
from tests.integration.test_material_browser import saved as saved


def set_body(workspace: Path, item: dict[str, Any], text: str, *, legacy: bool = False) -> None:
    artifact = ArtifactStore(workspace).store(
        text.encode(), media_type="text/plain", synthetic=True
    )
    with sqlite3.connect(workspace / "state.sqlite3") as conn:
        conn.execute(
            "INSERT OR IGNORE INTO artifacts "
            "(sha256,byte_size,relative_path,media_type,synthetic,created_at) VALUES (?,?,?,?,?,?)",
            tuple(artifact.model_dump().values()),
        )
        provenance = json.loads(
            conn.execute(
                "SELECT provenance FROM source_snapshots WHERE snapshot_id=?",
                (item["snapshot_id"],),
            ).fetchone()[0]
        )
        provenance["fields"]["body"]["value"] = text
        conn.execute(
            "UPDATE source_snapshots SET normalized_hash=?,provenance=? WHERE snapshot_id=?",
            (artifact.sha256, "legacy" if legacy else json.dumps(provenance), item["snapshot_id"]),
        )
        conn.execute(
            "UPDATE observations SET text_hash=?,identity_key=? WHERE snapshot_id=?",
            (
                artifact.sha256,
                f"{item['snapshot_id']}:saved-content/body:{artifact.sha256}",
                item["snapshot_id"],
            ),
        )


@pytest.mark.parametrize(
    "old,new",
    [
        ("中文\nold\ndelete\n", "中文\nnew\nadded\n"),
        ("Straße\n", "STRASSE\n"),
        ("a ", "a"),
        ("尾", "尾\n"),
        ("Café", "Cafe\u0301"),
        ("x\r\n", "x\n"),
    ],
)
def test_exact_text_direction_and_endings(
    saved: tuple[Path, list[dict[str, Any]]], old: str, new: str
) -> None:
    workspace, items = saved
    set_body(workspace, items[0], old)
    set_body(workspace, items[1], new)
    left, right = (i["snapshot_id"] for i in items[:2])
    result = read(workspace, "diff", left, right)
    body = result["components"]["body"]
    assert result["status"] == "COMPLETE_SAVED_TEXT_COMPARISON"
    assert body["status"] == "CHANGED"
    assert result["old"]["body"] == old and result["new"]["body"] == new
    assert body["old_ends_with_lf"] == old.endswith("\n")
    assert body["new_ends_with_lf"] == new.endswith("\n")
    assert any(c["operation"] != "equal" for c in body["changes"])
    reverse = read(workspace, "diff", right, left, "--json", global_json=False)
    assert reverse["old"]["body"] == new and reverse["new"]["body"] == old
    text = read(workspace, "diff", left, right, global_json=False)
    assert "body: CHANGED" in text
    if not old.endswith("\n") or not new.endswith("\n"):
        assert "\\ No newline at end of file" in text
    same = read(workspace, "diff", left, left)
    assert same["components"]["body"]["status"] == "NO_CHANGE"
    assert same["components"]["body"]["changes"] == []


def test_raw_and_metadata_do_not_imply_body_change(
    saved: tuple[Path, list[dict[str, Any]]],
) -> None:
    workspace, items = saved
    set_body(workspace, items[0], "same saved body")
    set_body(workspace, items[1], "same saved body")
    mutate(
        workspace,
        "UPDATE source_snapshots SET acquired_at='invalid',event_time='2026',data_period='2025' WHERE snapshot_id=?",
        (items[1]["snapshot_id"],),
    )
    result = read(workspace, "diff", items[0]["snapshot_id"], items[1]["snapshot_id"])
    assert result["components"]["raw"]["status"] == "CHANGED"
    assert result["components"]["normalized"]["status"] == "NO_CHANGE"
    assert result["components"]["body"]["status"] == "NO_CHANGE"
    assert (
        "title" in result["metadata_changes"] and "published_temporal" in result["metadata_changes"]
    )
    assert result["old"]["published_temporal"]["precision"] == "day"
    assert result["new"]["published_temporal"]["precision"] == "month"
    assert result["new"]["acquired_at"] == "UNKNOWN"
    assert result["new"]["event_time"] == "2026" and result["new"]["data_period"] == "2025"
    assert result["old"]["event_time"] == "UNKNOWN"
    assert result["new"]["observations"] and "packaging-only" in result["scope"]


@pytest.mark.parametrize("index", [2, 3])
def test_no_body_same_id_is_partial(saved: tuple[Path, list[dict[str, Any]]], index: int) -> None:
    workspace, items = saved
    identifier = items[index]["snapshot_id"]
    result = read(workspace, "diff", identifier, identifier)
    assert result["status"] == "PARTIAL" and not result["complete"]
    assert result["components"]["body"] == {"status": "UNAVAILABLE", "unified_diff": None}
    assert result["old"]["body_status"] == "DECLARED_NO_BODY"
    pair = read(workspace, "diff", items[2]["snapshot_id"], items[3]["snapshot_id"])
    assert "content_role" in pair["metadata_changes"] and pair["status"] == "PARTIAL"


def test_legacy_and_unsupported(saved: tuple[Path, list[dict[str, Any]]]) -> None:
    workspace, items = saved
    set_body(workspace, items[0], "legacy", legacy=True)
    set_body(workspace, items[1], "legacy\n", legacy=True)
    result = read(workspace, "diff", items[0]["snapshot_id"], items[1]["snapshot_id"])
    assert result["complete"] and result["old"]["content_role"] == "UNKNOWN"
    assert result["old"]["body_status"] == "VERIFIED_SAVED_TEXT_UNKNOWN_ROLE"
    assert "LEGACY_INTERPRETATION_UNKNOWN_NOT_OFFICIAL_FULL_TEXT" in result["old"]["limitations"]
    mutate(
        workspace,
        "UPDATE source_snapshots SET provenance='legacy' WHERE snapshot_id=?",
        (items[2]["snapshot_id"],),
    )
    result = read(workspace, "diff", items[2]["snapshot_id"], items[2]["snapshot_id"])
    assert result["status"] == "PARTIAL"
    assert result["old"]["body_status"] == "UNSUPPORTED_OR_METADATA_ONLY"


@pytest.mark.parametrize(
    "damage",
    [
        "raw-missing",
        "normalized-missing",
        "raw-corrupt",
        "normalized-corrupt",
        "path",
        "observation",
        "binding",
    ],
)
def test_damage_preserves_both_endpoints(
    saved: tuple[Path, list[dict[str, Any]]], damage: str
) -> None:
    workspace, items = saved
    bad = items[0]
    component = "raw" if damage.startswith("raw-") else "normalized"
    digest = bad[f"{component}_hash"]
    path = workspace / f"artifacts/sha256/{digest[:2]}/{digest}"
    if damage.endswith("missing"):
        path.unlink()
    elif damage.endswith("corrupt"):
        path.write_bytes(b"corrupt")
    elif damage == "path":
        mutate(
            workspace, "UPDATE artifacts SET relative_path='../../escape' WHERE sha256=?", (digest,)
        )
    elif damage == "observation":
        mutate(
            workspace,
            "UPDATE observations SET identity_key='bad' WHERE snapshot_id=?",
            (bad["snapshot_id"],),
        )
    else:
        with sqlite3.connect(workspace / "state.sqlite3") as conn:
            provenance = json.loads(
                conn.execute(
                    "SELECT provenance FROM source_snapshots WHERE snapshot_id=?",
                    (bad["snapshot_id"],),
                ).fetchone()[0]
            )
        provenance["provenance"]["raw_sha256"] = "0" * 64
        mutate(
            workspace,
            "UPDATE source_snapshots SET provenance=? WHERE snapshot_id=?",
            (json.dumps(provenance), bad["snapshot_id"]),
        )
    expected = {
        "raw-missing": "MISSING_ARTIFACT_FILE",
        "normalized-missing": "MISSING_ARTIFACT_FILE",
        "raw-corrupt": "ARTIFACT_BYTES_MISMATCH",
        "normalized-corrupt": "ARTIFACT_BYTES_MISMATCH",
        "path": "INVALID_CAS_PATH",
        "observation": "BODY_OBSERVATION_MISMATCH",
        "binding": "PROVENANCE_BINDING_MISMATCH",
    }[damage]
    for right in (items[1]["snapshot_id"], bad["snapshot_id"]):
        result = read(workspace, "diff", bad["snapshot_id"], right)
        assert (
            result["status"] == "PARTIAL"
            and result["components"]["body"]["status"] == "UNAVAILABLE"
        )
        assert (
            result["old"]["snapshot_id"] == bad["snapshot_id"]
            and result["new"]["snapshot_id"] == right
        )
        assert any(expected in issue["error"] for issue in result["issues"])
        if damage not in {"observation", "binding"}:
            assert result["components"][component]["status"] == "UNAVAILABLE"


def test_rejections_do_not_initialize(
    saved: tuple[Path, list[dict[str, Any]]], tmp_path: Path
) -> None:
    workspace, items = saved
    left = items[0]["snapshot_id"]
    assert (
        "CROSS_SOURCE"
        in read(workspace, "diff", left, items[2]["snapshot_id"], exit_code=20)["error"]
    )
    for old, new in (("missing", left), (left, "missing")):
        assert read(workspace, "diff", old, new, exit_code=20)["error"] == "UNKNOWN_SNAPSHOT"
    read(tmp_path / "absent", "diff", left, left, exit_code=20)
    assert cli(None, "material", "diff", left, left).returncode == 20
    assert cli(workspace, "material", "diff", left).returncode == 2


@pytest.mark.parametrize("sidecar", ["wal-mode", "-wal", "-shm", "-journal"])
def test_single_transaction_and_preconnect_rejection(
    saved: tuple[Path, list[dict[str, Any]]], monkeypatch: pytest.MonkeyPatch, sidecar: str
) -> None:
    workspace, items = saved
    connect = sqlite3.connect
    traces: list[str] = []
    connections: list[str] = []

    def traced(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        connections.append(args[0])
        connection = connect(*args, **kwargs)
        connection.set_trace_callback(traces.append)
        return cast(sqlite3.Connection, connection)

    monkeypatch.setattr(sqlite3, "connect", traced)
    before = tree(workspace)
    result = material_browser.browse_material(
        workspace,
        "diff",
        snapshot_id=items[0]["snapshot_id"],
        new_snapshot_id=items[1]["snapshot_id"],
    )
    assert result["complete"] and tree(workspace) == before
    assert len(connections) == 1 and connections[0].endswith("?mode=ro")
    assert traces.count("BEGIN") == 1 and traces[-1] == "ROLLBACK"
    assert sum("SELECT * FROM source_snapshots WHERE snapshot_id=" in sql for sql in traces) == 2
    assert all(sql.split()[0] in {"BEGIN", "SELECT", "PRAGMA", "ROLLBACK"} for sql in traces)
    print("E2_SQL_TRACE " + json.dumps({"connections": connections, "traces": traces}))
    if sidecar == "wal-mode":
        with connect(workspace / "state.sqlite3") as connection:
            connection.execute("PRAGMA journal_mode=WAL")
    else:
        Path(str(workspace / "state.sqlite3") + sidecar).write_bytes(
            b"synthetic unsupported sidecar"
        )
    connections.clear()
    before = tree(workspace)
    with pytest.raises(ValueError, match="BLOCKED_"):
        material_browser.browse_material(
            workspace,
            "diff",
            snapshot_id=items[0]["snapshot_id"],
            new_snapshot_id=items[1]["snapshot_id"],
        )
    assert not connections and tree(workspace) == before
    read(workspace, "diff", items[0]["snapshot_id"], items[1]["snapshot_id"], exit_code=20)
