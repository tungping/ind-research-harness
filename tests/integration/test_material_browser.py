"""Public CLI material browsing on new synthetic workspaces; full zero-write facts."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any, cast

import pytest

from irh.application import material_browser
from irh.application.workspace import init_workspace
from irh.domain.common import WorkspaceMode
from irh.infrastructure.artifacts.store import ArtifactStore

ROOT = Path(__file__).resolve().parents[2]


def tree(path: Path) -> dict[str, Any]:
    result: dict[str, Any] = {"exists": path.exists()}
    if path.exists():
        for p in sorted(path.rglob("*")):
            name = str(p.relative_to(path))
            result[name] = (
                ("symlink", os.readlink(p))
                if p.is_symlink()
                else (
                    ("directory",)
                    if p.is_dir()
                    else ("file", hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_size)
                )
            )
    return result


def tables(workspace: Path) -> dict[str, Any]:
    db = workspace / "state.sqlite3"
    if not db.is_file() or db.read_bytes()[:16] != b"SQLite format 3\x00":
        return {}
    with sqlite3.connect(db.as_uri() + "?mode=ro", uri=True) as conn:
        names = [
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
        ]
        return {
            name: sorted(conn.execute('SELECT * FROM "' + name + '"').fetchall(), key=repr)
            for name in names
        }


def cli(
    workspace: Path | None, *args: str, global_json: bool = True
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    for key in ("PYTHONPATH", "PYTHONHOME", "IRH_WORKSPACE"):
        env.pop(key, None)
    launcher = (
        "import sys,runpy;import pytest_socket;pytest_socket.disable_socket();"
        f"sys.path.insert(0,{str(ROOT / 'src')!r});runpy.run_module('irh',run_name='__main__')"
    )
    command = [sys.executable, "-B", "-c", launcher]
    if workspace is not None:
        command += ["--workspace", str(workspace)]
    if global_json:
        command += ["--json"]
    command += list(args)
    result = subprocess.run(command, env=env, cwd=ROOT, capture_output=True, text=True, timeout=30)
    print(
        "E1_PUBLIC "
        + json.dumps(
            {
                "command": command,
                "cwd": str(ROOT),
                "exit": result.returncode,
                "stdout": result.stdout,
                "stderr": result.stderr,
            },
            ensure_ascii=False,
        )
    )
    return result


def read(workspace: Path, *args: str, exit_code: int = 0, global_json: bool = True) -> Any:
    before = tree(workspace)
    # For WAL rejection avoid even the test's ro table reader creating sidecars.
    db = workspace / "state.sqlite3"
    safe = (
        db.is_file()
        and db.read_bytes()[18:20] == b"\x01\x01"
        and not any(Path(str(db) + suffix).exists() for suffix in ("-wal", "-shm", "-journal"))
    )
    rows_before = tables(workspace) if safe else {}
    result = cli(workspace, "material", *args, global_json=global_json)
    after = tree(workspace)
    rows_after = tables(workspace) if safe else {}
    print(
        "E1_ZERO_WRITE "
        + json.dumps(
            {
                "before": before,
                "after": after,
                "tables_before": rows_before,
                "tables_after": rows_after,
            },
            ensure_ascii=False,
        )
    )
    assert after == before
    assert rows_after == rows_before
    assert result.returncode == exit_code
    return json.loads(result.stdout) if global_json or "--json" in args else result.stdout


@pytest.fixture
def saved(tmp_path: Path) -> tuple[Path, list[dict[str, Any]]]:
    workspace = tmp_path / "synthetic"
    init_workspace(workspace, mode=WorkspaceMode.FIXTURE)
    documents = []
    entries = [
        (
            "one",
            "a",
            "title needle Straße 中文 %_.* Café",
            "body needle Straße 中文 %_.* Café",
            "2026-10-01",
            "article",
        ),
        ("two", "a", "title-only", "needle body-only", "2026-10", "article"),
        ("three", "b", "needle listing", "", "2026", "listing"),
        ("four", "b", "empty", "", "", "article"),
        ("five", "b", "older needle", "other text", "2026", "article"),
    ]
    for name, source, title, body, date, role in entries:
        raw = (
            f'<html><head><meta property="article:published_time" content="{date}"></head>'
            f"<body><article><h1>{title}</h1><p>{body}</p></article></body></html>"
        ).encode()
        (tmp_path / f"{name}.html").write_bytes(raw)
        documents.append(
            {
                "document_id": name,
                "path": f"{name}.html",
                "identity_key": source,
                "publisher": f"Synthetic {source}",
                "url": f"https://example.invalid/{source}",
                "content_type": "text/html",
                "document_role": role,
                "captured_at": "2026-10-03T09:00:00+08:00",
                "synthetic": True,
                "expected_raw_sha256": hashlib.sha256(raw).hexdigest(),
            }
        )
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "schema": "irh.saved-content-ingestion.v1",
                "manifest_id": "e1-synthetic",
                "documents": documents,
            }
        )
    )
    result = cli(workspace, "ingest", "--saved-content", "--manifest", str(manifest))
    assert result.returncode == 0
    items = json.loads(result.stdout)["items"]
    print(
        "E1_FIXTURE " + json.dumps({"manifest": json.loads(manifest.read_text()), "items": items})
    )
    return workspace, items


def mutate(workspace: Path, statement: str, values: tuple[Any, ...] = ()) -> None:
    with sqlite3.connect(workspace / "state.sqlite3") as conn:
        conn.execute(statement, values)


def test_public_list_order_filter_pagination_and_text(
    saved: tuple[Path, list[dict[str, Any]]],
) -> None:
    workspace, items = saved
    times = [
        "0001-01-01T00:00:00+00:00",
        "2026-10-03T02:00:00+00:00",
        "2026-10-03T04:00:00+02:00",
        "not-a-time",
        "2026-10-03T01:00:00",
    ]
    for item, acquired in zip(items, times, strict=True):
        mutate(
            workspace,
            "UPDATE source_snapshots SET acquired_at=? WHERE snapshot_id=?",
            (acquired, item["snapshot_id"]),
        )
    with sqlite3.connect(workspace / "state.sqlite3") as conn:
        old = conn.execute(
            "SELECT * FROM observations WHERE snapshot_id=?", (items[0]["snapshot_id"],)
        ).fetchone()
        assert old
        conn.execute(
            "INSERT INTO observations VALUES (?,?,?,?,?,?,?)",
            (
                "extra-observation",
                old[1],
                "extra-section",
                old[3],
                old[4],
                old[5],
                "extra-identity",
            ),
        )
    result = read(workspace, "list", "--limit", "2")
    expected = sorted([items[1]["snapshot_id"], items[2]["snapshot_id"]])
    assert [i["snapshot_id"] for i in result["items"]] == expected
    assert result["total"] == 5 and result["has_more"] and result["scanned"] == 5
    full = read(workspace, "list", "--json", global_json=False)
    assert len(full["items"]) == 5
    assert [i["snapshot_id"] for i in full["items"][-2:]] == sorted(
        [items[3]["snapshot_id"], items[4]["snapshot_id"]]
    )
    assert all(i["acquired_at"] == "UNKNOWN" for i in full["items"][-2:])
    assert (
        len(
            next(i for i in full["items"] if i["snapshot_id"] == items[0]["snapshot_id"])[
                "observations"
            ]
        )
        == 2
    )
    assert read(workspace, "list", "--offset", "9")["items"] == []
    filtered = read(workspace, "list", "--source", items[0]["source_id"])
    assert filtered["total"] == 2
    assert "saved materials" in read(workspace, "list", global_json=False)


def test_show_saved_temporal_and_no_body(saved: tuple[Path, list[dict[str, Any]]]) -> None:
    workspace, items = saved
    for item, precision in zip(items, ["day", "month", "unknown", "unknown", "year"], strict=True):
        shown = read(workspace, "show", item["snapshot_id"])
        row = shown["items"][0]
        assert shown["complete"], shown["issues"]
        assert row["published_temporal"]["precision"] == precision
        assert row["event_time"] == "UNKNOWN" and row["data_period"] == "UNKNOWN"
        assert row["source_id"] == item["source_id"] and row["raw_hash"] == item["raw_hash"]
        if item["body_hash"]:
            body = ArtifactStore(workspace, readonly=True).retrieve(item["body_hash"]).decode()
            assert (
                row["body"] == body
                and row["body_hash"] == hashlib.sha256(body.encode()).hexdigest()
            )
        else:
            assert row["body"] is None and row["body_status"] == "DECLARED_NO_BODY"
    assert "No verified saved body" in read(
        workspace, "show", items[3]["snapshot_id"], global_json=False
    )


@pytest.mark.parametrize(
    "query,count,where",
    [
        ("title-only", 1, ["title"]),
        ("body-only", 1, ["body"]),
        ("STRASSE", 1, ["title", "body"]),
        ("中文", 1, ["title", "body"]),
        ("%_.*", 1, ["title", "body"]),
        ("nonexistent", 0, []),
        ("Cafe\u0301", 0, []),
    ],
)
def test_literal_search(
    saved: tuple[Path, list[dict[str, Any]]], query: str, count: int, where: list[str]
) -> None:
    workspace, _ = saved
    result = read(workspace, "search", query)
    assert result["complete"] and result["query"] == query and result["total"] == count
    if count:
        assert result["items"][0]["matched_fields"] == where


def test_search_scan_before_page_and_scope(saved: tuple[Path, list[dict[str, Any]]]) -> None:
    workspace, items = saved
    whole = read(workspace, "search", "needle")
    assert whole["total"] == 4
    page = read(workspace, "search", "needle", "--offset", "2", "--limit", "1")
    assert page["items"][0]["snapshot_id"] == whole["items"][2]["snapshot_id"]
    assert page["scanned"] == 5 and page["has_more"]
    filtered = read(workspace, "search", "body-only", "--source", items[2]["source_id"])
    assert filtered["total"] == 0 and filtered["complete"]
    for query in ("", "   "):
        assert read(workspace, "search", query, exit_code=20)["error"] == "EMPTY_QUERY"
    spaced = read(workspace, "search", " needle ")
    assert spaced["query"] == " needle " and spaced["total"] == 1


@pytest.mark.parametrize(
    "damage",
    [
        "raw-missing",
        "body-missing",
        "corrupt",
        "provenance",
        "observation",
        "utf8",
        "hash",
        "path",
        "symlink",
        "oversize",
        "source",
        "metadata",
    ],
)
def test_damage_never_complete_no_hit(
    saved: tuple[Path, list[dict[str, Any]]], damage: str, tmp_path: Path
) -> None:
    workspace, items = saved
    bad = items[0]
    digest = bad["raw_hash"] if damage == "raw-missing" else bad["normalized_hash"]
    path = workspace / f"artifacts/sha256/{digest[:2]}/{digest}"
    if damage in {"raw-missing", "body-missing"}:
        path.unlink()
    elif damage == "corrupt":
        path.write_bytes(b"corrupt bytes")
    elif damage == "oversize":
        with path.open("wb") as stream:
            stream.truncate(20 * 1024 * 1024 + 1)
    elif damage == "symlink":
        external = tmp_path / "outside"
        external.write_bytes(path.read_bytes())
        path.unlink()
        path.symlink_to(external)
    elif damage in {"path", "metadata"}:
        column, value = (
            ("relative_path", "../../outside") if damage == "path" else ("byte_size", 999)
        )
        mutate(workspace, f"UPDATE artifacts SET {column}=? WHERE sha256=?", (value, digest))
    elif damage == "hash":
        mutate(
            workspace,
            "UPDATE source_snapshots SET normalized_hash=? WHERE snapshot_id=?",
            ("../../outside", bad["snapshot_id"]),
        )
    elif damage == "source":
        mutate(
            workspace,
            "UPDATE source_snapshots SET source_id='missing-source' WHERE snapshot_id=?",
            (bad["snapshot_id"],),
        )
    elif damage == "observation":
        mutate(
            workspace,
            "UPDATE observations SET text_hash=? WHERE snapshot_id=?",
            ("0" * 64, bad["snapshot_id"]),
        )
    elif damage == "utf8":
        artifact = ArtifactStore(workspace).store(b"\xff", media_type="text/plain", synthetic=True)
        with sqlite3.connect(workspace / "state.sqlite3") as conn:
            conn.execute(
                "INSERT INTO artifacts (sha256,byte_size,relative_path,media_type,synthetic,created_at) "
                "VALUES (?,?,?,?,?,?)",
                tuple(artifact.model_dump().values()),
            )
            conn.execute(
                "UPDATE source_snapshots SET normalized_hash=?,provenance='legacy' WHERE snapshot_id=?",
                (artifact.sha256, bad["snapshot_id"]),
            )
    else:
        with sqlite3.connect(workspace / "state.sqlite3") as conn:
            p = json.loads(
                conn.execute(
                    "SELECT provenance FROM source_snapshots WHERE snapshot_id=?",
                    (bad["snapshot_id"],),
                ).fetchone()[0]
            )
            p["fields"]["body"]["value"] = "fake fallback body"
            conn.execute(
                "UPDATE source_snapshots SET provenance=? WHERE snapshot_id=?",
                (json.dumps(p), bad["snapshot_id"]),
            )
    for query in ("needle", "absent-everywhere"):
        result = read(workspace, "search", query, "--limit", "1")
        assert not result["complete"] and result["status"] == "PARTIAL" and result["issues"]
        assert any(i["snapshot_id"] == bad["snapshot_id"] for i in result["issues"])
        expected = {
            "raw-missing": "MISSING_ARTIFACT_FILE",
            "body-missing": "MISSING_ARTIFACT_FILE",
            "corrupt": "ARTIFACT_BYTES_MISMATCH",
            "provenance": "BODY_PROVENANCE_MISMATCH",
            "observation": "BODY_OBSERVATION_MISMATCH",
            "utf8": "utf-8",
            "hash": "INVALID_ARTIFACT_HASH",
            "path": "INVALID_CAS_PATH",
            "symlink": "SYMLINK_CAS_PATH",
            "oversize": "ARTIFACT_OVER_20_MIB",
            "source": "MISSING_SOURCE",
            "metadata": "ARTIFACT_BYTES_MISMATCH",
        }[damage]
        assert any(expected in i["error"] for i in result["issues"]), result["issues"]
    shown = read(workspace, "show", bad["snapshot_id"])
    assert shown["status"] == "PARTIAL" and shown["items"][0]["body"] is None
    assert "body" not in shown["items"][0].get("fields", {})


def test_legacy_unknown_text_and_metadata(saved: tuple[Path, list[dict[str, Any]]]) -> None:
    workspace, items = saved
    for item in (items[0], items[2]):
        mutate(
            workspace,
            "UPDATE source_snapshots SET provenance='historical local manifest' WHERE snapshot_id=?",
            (item["snapshot_id"],),
        )
        row = read(workspace, "show", item["snapshot_id"])["items"][0]
        assert row["content_role"] == "UNKNOWN" and row["title"] == "UNKNOWN"
        assert row["body_status"] == (
            "VERIFIED_SAVED_TEXT_UNKNOWN_ROLE"
            if item["body_hash"]
            else "UNSUPPORTED_OR_METADATA_ONLY"
        )


@pytest.mark.parametrize("invalid", ["workspace", "config", "database", "header", "schema", "wal"])
def test_invalid_workspace_readonly(tmp_path: Path, invalid: str) -> None:
    workspace = tmp_path / "synthetic"
    if invalid != "workspace":
        init_workspace(workspace, mode=WorkspaceMode.FIXTURE)
        if invalid in {"config", "database"}:
            (workspace / ("workspace.toml" if invalid == "config" else "state.sqlite3")).unlink()
        elif invalid == "header":
            (workspace / "state.sqlite3").write_bytes(b"bad")
        elif invalid == "schema":
            mutate(workspace, "UPDATE alembic_version SET version_num='wrong'")
        elif invalid == "wal":
            with sqlite3.connect(workspace / "state.sqlite3") as conn:
                conn.execute("PRAGMA journal_mode=WAL")
    read(workspace, "list", exit_code=20)


def test_empty_and_unknown_ids(tmp_path: Path) -> None:
    workspace = tmp_path / "synthetic"
    init_workspace(workspace, mode=WorkspaceMode.FIXTURE)
    assert read(workspace, "list")["total"] == 0
    assert read(workspace, "search", "x")["complete"]
    read(workspace, "list", "--source", "../unknown", exit_code=20)
    read(workspace, "show", "../unknown", exit_code=20)
    read(workspace, "list", "--limit", "201", exit_code=2, global_json=False)
    read(workspace, "list", "--offset", "-1", exit_code=2, global_json=False)
    result = cli(None, "material", "list")
    assert result.returncode == 20 and "EXPLICIT_EXISTING_WORKSPACE" in result.stdout


def test_one_read_transaction_and_wal_no_connect(
    saved: tuple[Path, list[dict[str, Any]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace, _ = saved
    real_connect = sqlite3.connect
    traces: list[str] = []
    connections: list[str] = []

    def traced(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        connections.append(args[0])
        conn = real_connect(*args, **kwargs)
        conn.set_trace_callback(traces.append)
        return cast(sqlite3.Connection, conn)

    monkeypatch.setattr(sqlite3, "connect", traced)
    before = tree(workspace)
    result = material_browser.browse_material(workspace, "search", query="needle")
    assert result["complete"] and tree(workspace) == before
    assert len(connections) == 1 and connections[0].endswith("?mode=ro")
    assert traces[0] == "BEGIN" and traces[-1] == "ROLLBACK"
    assert all(sql.split()[0] in {"BEGIN", "SELECT", "PRAGMA", "ROLLBACK"} for sql in traces)
    print("E1_SQL_TRACE " + json.dumps(traces))
    with real_connect(workspace / "state.sqlite3") as conn:
        conn.execute("PRAGMA journal_mode=WAL")
    connections.clear()
    with pytest.raises(ValueError, match="BLOCKED_WAL"):
        material_browser.browse_material(workspace, "list")
    assert connections == []
