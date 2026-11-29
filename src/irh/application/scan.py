"""Inbox scan use case and coverage metrics reporting."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from irh.application.ingest import ingest_manifest
from irh.application.workspace import load_workspace_config
from irh.contracts.manifest import SourceManifest, SourceManifestItem
from irh.domain.common import IdFactory
from irh.infrastructure.persistence.database import create_sqlite_engine, get_session_factory
from irh.infrastructure.persistence.models import RunModel, RunRecordModel
from irh.ports.clock import Clock, SystemClock


class ScanCoverage(BaseModel):
    """Metrics and coverage report for an inbox scan."""

    model_config = ConfigDict(extra="forbid")

    scan_id: str
    inbox_path: str
    as_of: str
    enumerated_count: int
    successful_count: int
    failed_count: int
    unsupported_count: int
    observations_created: int
    items: list[dict[str, Any]] = Field(default_factory=list)


EXTENSION_MAP = {
    ".txt": "txt",
    ".md": "md",
    ".html": "html",
    ".htm": "html",
    ".pdf": "pdf",
    ".csv": "csv",
    ".rss": "feed",
    ".atom": "feed",
    ".xml": "feed",
}


def scan_inbox(
    workspace_path: Path,
    inbox_dir: Path | None = None,
    as_of: str | None = None,
    clock: Clock | None = None,
) -> ScanCoverage:
    """Scan inbox directory, generate manifest, ingest files, and record coverage."""
    if clock is None:
        clock = SystemClock()

    effective_inbox = (inbox_dir or (workspace_path / "inbox")).resolve()
    effective_as_of = as_of or clock.now_iso()
    ws_config = load_workspace_config(workspace_path)

    if not effective_inbox.is_dir():
        raise FileNotFoundError(f"Inbox directory '{effective_inbox}' does not exist.")

    files = [f for f in effective_inbox.iterdir() if f.is_file() and not f.name.startswith(".")]

    manifest_items: list[SourceManifestItem] = []
    unsupported_count = 0
    items_report: list[dict[str, Any]] = []

    for f in sorted(files):
        ext = f.suffix.lower()
        if ext in EXTENSION_MAP:
            stype = EXTENSION_MAP[ext]
            rel_path = f.name
            manifest_items.append(
                SourceManifestItem(
                    path=rel_path,
                    source_type=stype,
                    publisher="inbox_scan",
                    canonical_locator=f"file://{rel_path}",
                    identity_key=f"scan:{rel_path}",
                    published_at=effective_as_of,
                    provenance="local_inbox",
                    synthetic=(ws_config.mode.value == "fixture"),
                )
            )
        else:
            unsupported_count += 1
            items_report.append(
                {
                    "file": f.name,
                    "status": "unsupported",
                    "error": f"Unsupported file extension '{ext}'",
                }
            )

    scan_id = IdFactory.make_id(ws_config.mode, seed=f"scan-{effective_as_of}-{len(files)}")

    # Ingest the generated manifest if files found
    observations_created = 0
    successful_count = 0
    failed_count = 0

    if manifest_items:
        temp_manifest = SourceManifest(
            manifest_id=scan_id,
            sources=manifest_items,
        )
        manifest_file = effective_inbox / f".manifest_{scan_id}.json"
        try:
            manifest_file.write_text(temp_manifest.model_dump_json(indent=2), encoding="utf-8")
            ingest_res = ingest_manifest(workspace_path, manifest_file, clock=clock)
            successful_count = ingest_res.successful_sources
            failed_count = ingest_res.failed_sources
            observations_created = ingest_res.total_observations

            for itm in ingest_res.items:
                items_report.append(itm.model_dump())
        finally:
            if manifest_file.exists():
                manifest_file.unlink(missing_ok=True)

    coverage = ScanCoverage(
        scan_id=scan_id,
        inbox_path=str(effective_inbox),
        as_of=effective_as_of,
        enumerated_count=len(files),
        successful_count=successful_count,
        failed_count=failed_count,
        unsupported_count=unsupported_count,
        observations_created=observations_created,
        items=items_report,
    )

    # Persist scan coverage into run_records
    engine = create_sqlite_engine(workspace_path / "state.sqlite3")
    session_factory = get_session_factory(engine)
    with session_factory() as session:
        if not session.get(RunModel, scan_id):
            run = RunModel(
                run_id=scan_id,
                kind="scan",
                topic_id=ws_config.topic_id,
                lifecycle="COMPLETED",
                stage="scan",
                checkpoint_version=0,
            )
            session.add(run)
            session.flush()

        rec_id = IdFactory.make_id(ws_config.mode, seed=f"rec-{scan_id}")
        run_record = RunRecordModel(
            record_id=rec_id,
            run_id=scan_id,  # standalone scan record
            record_kind="scan_coverage",
            stage="scan",
            attempt_no=1,
            input_digest=scan_id,
            artifact_hash=None,
            payload_json=json.dumps(coverage.model_dump(), sort_keys=True),
            created_at=clock.now_iso(),
        )
        session.add(run_record)
        session.commit()
    engine.dispose()

    return coverage
