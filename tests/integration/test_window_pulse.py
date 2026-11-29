"""Window Pulse public-interface tests; isolated workspaces, no source HTTP."""

from __future__ import annotations

import hashlib
import json
import os
import socket
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from irh.application.reporting import ReportService, ReportServiceError
from irh.application.saved_content_ingest import ingest_saved_content
from irh.application.workspace import init_workspace
from irh.domain.common import WorkspaceMode
from irh.ports.clock import SimulatedClock

ROOT = Path(__file__).resolve().parents[2]
TOPIC = "semiconductors-chips-memory"


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def rejected(*args, **kwargs):
        raise AssertionError("window reporting must not access network")

    monkeypatch.setattr(socket.socket, "connect", rejected)
    monkeypatch.setattr(socket, "create_connection", rejected)


@pytest.fixture
def ws(tmp_path):
    path = tmp_path / "ws"
    init_workspace(path, mode=WorkspaceMode.FIXTURE)
    return path


def ingest(ws, tmp_path, at, *, updated=False, url="https://example.invalid/article"):
    body = (ROOT / "tests/fixtures/saved_content_ingestion/article.html").read_bytes()
    if updated:
        body = body.replace(b"20 percent", b"25 percent")
    path = tmp_path / "saved.html"
    path.write_bytes(body)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "schema": "irh.saved-content-ingestion.v1",
                "manifest_id": "window-fixture",
                "documents": [
                    {
                        "document_id": "article",
                        "path": path.name,
                        "identity_key": url,
                        "publisher": "Fixture",
                        "url": url,
                        "content_type": "text/html",
                        "document_role": "article",
                        "captured_at": at,
                        "expected_raw_sha256": hashlib.sha256(body).hexdigest(),
                        "synthetic": True,
                    }
                ],
            }
        )
    )
    return ingest_saved_content(ws, manifest, clock=SimulatedClock(at))["items"][0]


def build(ws, window="2026-10-03", **kwargs):
    service = ReportService(ws, clock=SimulatedClock("2026-10-05T00:00:00+00:00"))
    try:
        return service.build_pulse_report(window, incremental=True, **kwargs)
    finally:
        service.close()


def protected(ws):
    with sqlite3.connect(ws / "state.sqlite3") as db:
        names = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        return {
            n: db.execute('SELECT * FROM "' + n + '"').fetchall()
            for n in names
            if n not in {"report_builds", "artifacts"}
        }


def test_adjacent_revision_idempotency_timezone_and_no_state_mutation(ws, tmp_path):
    old = ingest(ws, tmp_path, "2026-10-02T23:59:59+00:00")
    same = ingest(ws, tmp_path, "2026-10-03T00:00:00+00:00")
    new = ingest(ws, tmp_path, "2026-10-03T00:00:00+00:00", updated=True)
    assert same["snapshot_id"] == old["snapshot_id"]
    before = protected(ws)
    day2 = build(ws, "2026-10-02")
    day3 = build(ws)
    assert [m["snapshot_id"] for m in day2.window_summary["materials"]] == [old["snapshot_id"]]
    assert [m["snapshot_id"] for m in day3.window_summary["materials"]] == [new["snapshot_id"]]
    assert day3.window_summary["materials"][0]["disposition"] == "revised"
    assert (
        day3.window_summary["materials"][0]["published_temporal"]["normalized_value"]
        == "2026-10-01"
    )
    assert day3.window_summary["confirmed_changes"] == []
    assert len(day3.window_summary["research_todos"]) == 1
    assert protected(ws) == before
    assert build(ws).reused_existing
    force = build(ws, force=True)
    assert force.build_id != day3.build_id and Path(day3.artifact_path).exists()
    assert force.artifact_hash != day3.artifact_hash
    local = build(ws, "2026-10-03", timezone="Asia/Singapore")
    assert local.window_summary["header"]["window_start"] == "2026-10-02T16:00:00+00:00"
    assert len(local.window_summary["materials"]) == 2


def test_same_instant_versions_have_unknown_order(ws, tmp_path):
    first = ingest(ws, tmp_path, "2026-10-03T01:00:00+00:00")
    second = ingest(ws, tmp_path, "2026-10-03T01:00:00+00:00", updated=True)
    rows = build(ws).window_summary["materials"]
    assert len(rows) == 2
    assert all(m["disposition"] == "same_time_versions_order_unknown" for m in rows)
    assert all(set(m["same_time_version_group"]) == {first["snapshot_id"], second["snapshot_id"]} for m in rows)


def test_cutoff_future_observation_unknown_and_safe_source(ws, tmp_path):
    one = ingest(ws, tmp_path, "2026-10-03T01:00:00+00:00")
    future = ingest(ws, tmp_path, "2026-10-03T04:00:00+00:00", updated=True)
    with sqlite3.connect(ws / "state.sqlite3") as db:
        db.execute(
            "UPDATE observations SET created_at='2026-10-03T05:00:00+00:00' WHERE snapshot_id=?",
            (one["snapshot_id"],),
        )
        db.execute(
            "UPDATE source_snapshots SET acquired_at='UNKNOWN' WHERE snapshot_id=?",
            (future["snapshot_id"],),
        )
        db.execute(
            "UPDATE sources SET publisher=?",
            ("<script>x</script> [bad](javascript:alert(1)) | `escape`",),
        )
    result = build(ws, knowledge_cutoff="2026-10-03T02:00:00+00:00")
    view = result.window_summary
    assert [m["snapshot_id"] for m in view["materials"]] == [one["snapshot_id"]]
    assert view["materials"][0]["observation_ids"] == []
    assert view["research_todos"] == [] and view["unknown_time_materials"] == []
    rendered = Path(result.artifact_path).read_text()
    assert "<script>" not in rendered and "[bad](javascript:" not in rendered
    assert "&#91;bad&#93;" in rendered
    with sqlite3.connect(ws / "state.sqlite3") as db:
        db.execute(
            "UPDATE source_snapshots SET available_at=NULL WHERE snapshot_id=?",
            (one["snapshot_id"],),
        )
    unknown = build(ws, knowledge_cutoff="2026-10-03T02:00:00+00:00")
    assert not unknown.window_summary["materials"]
    assert [m["snapshot_id"] for m in unknown.window_summary["unknown_time_materials"]] == [
        one["snapshot_id"]
    ]


@pytest.mark.parametrize(
    "options",
    [
        {"window": "legacy-week"},
        {"window": "2026-10-03/2026-10-03"},
        {"timezone": "Not/AZone"},
        {"knowledge_cutoff": "2026-10-03T02:00:00"},
        {"knowledge_cutoff": "2027-01-01T00:00:00+00:00"},
        {"schedule_id": "foreign"},
    ],
)
def test_invalid_contract_rejected(ws, options):
    with pytest.raises(ReportServiceError):
        build(ws, **options)


def seed_collection(ws, *, schedule="sch-1", topic=TOPIC):
    with sqlite3.connect(ws / "state.sqlite3") as db:
        db.execute(
            "INSERT INTO automation_schedules VALUES (?,?,?,?,?,?,?,?,?)",
            (schedule, topic, "daily", "UTC", "none", 0, "shadow", "active", 1),
        )
        db.execute("""INSERT OR IGNORE INTO source_definitions
            (source_id,source_type,seed_url,allowed_hosts,timezone,schedule,robots_policy,
             max_response_bytes,redirect_policy,retention_policy,policy_version)
             VALUES ('src-1','html','https://example.invalid/article','["example.invalid"]','UTC','daily',
             'fail_closed',10000,'same_host','metadata_hash_only','v1')""")


def attempt(
    ws,
    ident,
    at,
    result,
    http,
    *,
    schedule="sch-1",
    url="https://example.invalid/article",
    artifact=None,
):
    with sqlite3.connect(ws / "state.sqlite3") as db:
        db.execute(
            """INSERT INTO scheduled_windows
            (window_id,schedule_id,scheduled_for_utc,trigger_source,status,coverage,idempotency_key,policy_version)
            VALUES (?,?,?,'schedule','planned','{}',?,'v1')""",
            (ident, schedule, at, ident),
        )
        db.execute(
            """INSERT INTO fetch_tasks (task_id,source_id,window_id,url,canonical_url,state)
            VALUES (?,'src-1',?,?,?,'queued')""",
            ("task-" + ident, ident, url, url),
        )
        db.execute(
            """INSERT INTO fetch_attempts
            (attempt_id,task_id,attempt_no,started_at,finished_at,result_class,http_summary,artifact_hash,permission_or_cost_status,error_code)
            VALUES (?,?,1,?,?,?,?,?,'allowed',?)""",
            (
                "attempt-" + ident,
                "task-" + ident,
                at,
                at,
                result,
                json.dumps(http),
                artifact,
                "http_404" if result == "failed" else None,
            ),
        )


def test_metadata_200_304_continuity_scope_and_error(ws):
    seed_collection(ws)
    seed_collection(ws, schedule="foreign", topic="another-topic")
    digest = hashlib.sha256(b"not-retained-body").hexdigest()
    attempt(
        ws,
        "old",
        "2026-10-02T01:00:00+00:00",
        "success",
        {
            "status_code": 200,
            "response_sha256": digest,
            "retention_policy": "metadata_hash_only",
            "etag": "abc",
        },
    )
    attempt(
        ws,
        "same",
        "2026-10-03T01:00:00+00:00",
        "no_change",
        {"status_code": 304, "retention_policy": "metadata_hash_only", "etag": "abc"},
    )
    attempt(
        ws,
        "isolated",
        "2026-10-03T02:00:00+00:00",
        "no_change",
        {"status_code": 304, "retention_policy": "metadata_hash_only"},
        url="https://example.invalid/other",
    )
    attempt(ws, "failed", "2026-10-03T03:00:00+00:00", "failed", {"status_code": 404})
    attempt(ws, "other", "2026-10-03T03:00:00+00:00", "success", {}, schedule="foreign")
    view = build(ws, schedule_id="sch-1").window_summary
    assert view["collection_summary"]["valid_no_change"] == 1
    assert view["collection_summary"]["failed"] == 1 and view["collection_summary"]["unknown"] == 1
    rows = {r["window_id"]: r for r in view["collection_results"]}
    assert rows["same"]["predecessor_attempt_id"] == "attempt-old"
    assert rows["same"]["response_sha256"] == digest and not rows["same"]["body_archived"]
    assert rows["failed"]["error_code"] == "http_404"
    assert "old" not in rows and "other" not in rows
    before = build(ws, "2026-10-02", schedule_id="sch-1").window_summary
    assert before["collection_summary"]["success"] == 1
    assert before["coverage"]["category"] != "RESEARCHED_NO_CHANGE"
    cutoff = build(
        ws, schedule_id="sch-1", knowledge_cutoff="2026-10-03T02:30:00+00:00"
    ).window_summary
    assert cutoff["collection_summary"]["failed"] == 0
    assert not build(ws, topic_id="another-topic").window_summary["materials"]


def test_all_failed_partial_empty_and_cli(ws, tmp_path):
    assert build(ws).window_summary["coverage"]["category"] == "NO_NEW_MATERIALS"
    seed_collection(ws)
    attempt(ws, "failed", "2026-10-03T01:00:00+00:00", "failed", {"status_code": 404})
    assert build(ws).window_summary["coverage"]["category"] == "UNVERIFIED_MATERIALS"
    attempt(
        ws,
        "partial",
        "2026-10-03T02:00:00+00:00",
        "success",
        {"status_code": 200, "response_sha256": "broken", "retention_policy": "metadata_hash_only"},
    )
    result = build(ws, knowledge_cutoff="2026-10-03T04:00:00+00:00")
    assert result.window_summary["collection_summary"]["partial"] == 1
    env = dict(os.environ, PYTHONPATH=str(ROOT / "src"), PYTHONDONTWRITEBYTECODE="1")
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "irh",
            "--workspace",
            str(ws),
            "report",
            "build",
            "--incremental",
            "--window",
            "2026-10-03",
            "--knowledge-cutoff",
            "2026-10-03T04:00:00+00:00",
            "--json",
        ],
        env=env,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr
    payload = json.loads(completed.stdout)
    assert payload["window_summary"] == result.window_summary
    print("CLI_RAW=" + completed.stdout)
    assert Path(payload["artifact_path"]).read_bytes()
    # Cache corruption is an error, never repaired by overwriting historical bytes.
    Path(payload["artifact_path"]).write_text("corrupted")
    with pytest.raises(ReportServiceError, match="hash mismatch"):
        build(ws, knowledge_cutoff="2026-10-03T04:00:00+00:00")


def test_commit_cutoff_citations_retraction_background_and_correction(ws):
    from irh.application.state_authority import StateAuthority
    from irh.contracts.canonical import (
        CanonicalLink,
        CanonicalRevision,
        ClaimPayload,
        ClaimType,
        EvidencePayload,
        LinkRelation,
        ObjectKind,
        ThesisPayload,
    )
    from irh.contracts.diff import CreateRevisionOp, StateDiff

    clock = SimulatedClock("2026-10-02T10:00:00+00:00")
    auth = StateAuthority(ws, clock=clock)
    ev = CanonicalRevision(
        object_id="ev-window",
        revision=1,
        kind=ObjectKind.EVIDENCE,
        topic_id=TOPIC,
        payload=EvidencePayload(
            snapshot_id="snp-fixture",
            locator="saved/doc#paragraph-2",
            extracted_text="Fixture only",
        ).model_dump(),
    )
    claim = CanonicalRevision(
        object_id="claim-window",
        revision=1,
        kind=ObjectKind.CLAIM,
        topic_id=TOPIC,
        payload=ClaimPayload(
            claim_type=ClaimType.FACT, subject="Fixture", statement="Fixture claim"
        ).model_dump(),
    )
    thesis = CanonicalRevision(
        object_id="thesis-window",
        revision=1,
        kind=ObjectKind.THESIS,
        topic_id=TOPIC,
        payload=ThesisPayload(
            statement="Fixture background", hypothesis="Fixture hypothesis"
        ).model_dump(),
    )
    claim_link = CanonicalLink(
        owner_id=claim.object_id,
        owner_revision=1,
        target_id=ev.object_id,
        target_revision=1,
        relation=LinkRelation.SUPPORTS,
        rationale="Fixture evidence",
    )
    thesis_link = CanonicalLink(
        owner_id=thesis.object_id,
        owner_revision=1,
        target_id=claim.object_id,
        target_revision=1,
        relation=LinkRelation.SUPPORTS,
        rationale="Fixture support",
    )
    counter_claim = CanonicalRevision(
        object_id="claim-counter", revision=1, kind=ObjectKind.CLAIM, topic_id=TOPIC,
        payload=ClaimPayload(claim_type=ClaimType.FACT, subject="Fixture",
                             statement="Counter-only section locator check").model_dump(),
    )
    counter_link = CanonicalLink(
        owner_id=counter_claim.object_id, owner_revision=1, target_id=thesis.object_id,
        target_revision=1, relation=LinkRelation.CONTRADICTS, rationale="Fixture counter-link",
    )
    outcome = auth.submit_diff(
        StateDiff(
            diff_id="diff-window",
            topic_id=TOPIC,
            base_state_version=0,
            policy_version="mvp-0.1-offline",
            idempotency_key="diff-window",
            simulated=True,
            operations=[
                CreateRevisionOp(revision=ev),
                CreateRevisionOp(revision=claim, links=[claim_link]),
                CreateRevisionOp(revision=thesis, links=[thesis_link]),
                CreateRevisionOp(revision=counter_claim, links=[counter_link]),
            ],
        ),
        run_id="run-window",
    )
    assert outcome.disposition.value == "committed"
    day2 = build(ws, "2026-10-02")
    before = Path(day2.artifact_path).read_bytes()
    counter_section = before.decode().split("## 5.")[1].split("## 6.")[0]
    assert "Counter-only section locator check" in counter_section
    links = day2.window_summary["confirmed_changes"]
    assert (
        "saved/doc#paragraph-2"
        in next(c for c in links if c["object_id"] == "claim-window")[
            "supporting_evidence_locators"
        ][0]
    )
    clock.set_time("2026-10-03T12:00:00+00:00")
    auth.submit_diff(
        auth.compute_retraction_closure(
            target_object_id="claim-window", reason="Fixture correction"
        ),
        run_id="run-correction",
    )
    auth.close()
    cutoff = build(ws, knowledge_cutoff="2026-10-03T11:00:00+00:00").window_summary
    assert cutoff["header"]["state_version"] == 1 and cutoff["confirmed_changes"] == []
    assert cutoff["active_theses"][0]["thesis_id"] == "thesis-window"
    final = build(ws).window_summary
    kinds = {c["change_kind"] for c in final["confirmed_changes"]}
    assert {"RETRACTED", "NEEDS_REVIEW"} <= kinds
    assert not final["active_theses"]
    assert build(ws, run_id="run-window").window_summary["confirmed_changes"] == []
    service = ReportService(ws)
    try:
        _, notice = service.view_report(day2.build_id)
        assert notice and notice.retracted_objects
        assert Path(day2.artifact_path).read_bytes() == before
    finally:
        service.close()
