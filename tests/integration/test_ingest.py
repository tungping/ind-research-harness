"""Integration tests for source manifest ingestion."""

import json
from pathlib import Path

from irh.application.ingest import ingest_manifest
from irh.application.workspace import init_workspace
from irh.domain.common import WorkspaceMode
from irh.infrastructure.persistence.database import create_sqlite_engine, get_session_factory
from irh.infrastructure.persistence.models import (
    ArtifactModel,
    ObservationModel,
    SourceModel,
    SourceSnapshotModel,
)


def test_ingest_manifest_end_to_end(temp_dir: Path) -> None:
    ws_path = temp_dir / "ingest_ws"
    init_workspace(ws_path, mode=WorkspaceMode.OFFLINE)

    # Prepare files in a data dir
    data_dir = temp_dir / "data"
    data_dir.mkdir()

    txt_file = data_dir / "announcement.txt"
    txt_file.write_text(
        "ComputeCo-A announces new chiplet architecture with HBM3e.", encoding="utf-8"
    )

    csv_file = data_dir / "financials.csv"
    csv_file.write_text(
        "segment,revenue_m,margin\nDatacenter,1200,65.2\nClient,450,42.0\n", encoding="utf-8"
    )

    manifest_data = {
        "manifest_id": "manifest-001",
        "sources": [
            {
                "path": "announcement.txt",
                "source_type": "txt",
                "publisher": "ComputeCo-A IR",
                "canonical_locator": "https://example.com/ir/announcement",
                "identity_key": "computeco:announcement:2026-q2",
                "published_at": "2026-08-15",
                "synthetic": True,
            },
            {
                "path": "financials.csv",
                "source_type": "csv",
                "publisher": "ComputeCo-A IR",
                "canonical_locator": "https://example.com/ir/financials",
                "identity_key": "computeco:financials:2026-q2",
                "published_at": "2026-08-15",
                "synthetic": True,
            },
        ],
    }

    manifest_file = data_dir / "source-manifest.json"
    manifest_file.write_text(json.dumps(manifest_data), encoding="utf-8")

    # Ingest
    res = ingest_manifest(ws_path, manifest_file)
    assert res.total_sources == 2
    assert res.successful_sources == 2
    assert res.failed_sources == 0
    assert res.total_observations >= 3

    # Verify database records
    engine = create_sqlite_engine(ws_path / "state.sqlite3")
    session_factory = get_session_factory(engine)
    with session_factory() as session:
        sources = session.query(SourceModel).all()
        assert len(sources) == 2

        snapshots = session.query(SourceSnapshotModel).all()
        assert len(snapshots) == 2

        observations = session.query(ObservationModel).all()
        assert len(observations) == res.total_observations

        artifacts = session.query(ArtifactModel).all()
        # Plain text raw == norm dedupes to 1, CSV produces raw + norm -> 3 total
        assert len(artifacts) >= 3
    engine.dispose()

    # Re-ingesting the exact same manifest must be idempotent for observations
    res2 = ingest_manifest(ws_path, manifest_file)
    assert res2.successful_sources == 2
    assert res2.total_observations == res.total_observations


def test_ingest_manifest_rejects_hash_mismatch(temp_dir: Path) -> None:
    ws_path = temp_dir / "hash_ws"
    init_workspace(ws_path, mode=WorkspaceMode.OFFLINE)

    data_dir = temp_dir / "data_hash"
    data_dir.mkdir()
    f = data_dir / "file.txt"
    f.write_text("Hello world", encoding="utf-8")

    manifest_data = {
        "manifest_id": "m-hash",
        "sources": [
            {
                "path": "file.txt",
                "source_type": "txt",
                "publisher": "Test",
                "canonical_locator": "loc",
                "identity_key": "test:file",
                "published_at": "2026-09-01",
                "expected_hash": "f" * 64,  # Incorrect hash
            }
        ],
    }
    m_file = data_dir / "manifest.json"
    m_file.write_text(json.dumps(manifest_data))

    res = ingest_manifest(ws_path, m_file)
    assert res.successful_sources == 0
    assert res.failed_sources == 1
    assert "Expected hash" in (res.items[0].error or "")
