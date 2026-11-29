"""Ingest use case: manifest validation, multi-format extraction and observation registration."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from irh.application.workspace import load_workspace_config
from irh.contracts.manifest import SourceManifest, SourceManifestItem
from irh.domain.common import IdFactory
from irh.infrastructure.artifacts.store import ArtifactStore
from irh.infrastructure.extractors import ExtractionError, extract_document
from irh.infrastructure.persistence.database import create_sqlite_engine, get_session_factory
from irh.infrastructure.persistence.lock import workspace_lock
from irh.infrastructure.persistence.models import (
    ArtifactModel,
    ObservationModel,
    SourceModel,
    SourceSnapshotModel,
)
from irh.ports.clock import Clock, SystemClock


class IngestItemResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str
    status: str  # "ok" or "failed"
    source_id: str | None = None
    snapshot_id: str | None = None
    observation_count: int = 0
    error: str | None = None


class IngestResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    manifest_id: str
    total_sources: int
    successful_sources: int
    failed_sources: int
    total_observations: int
    items: list[IngestItemResult] = Field(default_factory=list)


def ingest_manifest(
    workspace_path: Path,
    manifest_path: Path,
    clock: Clock | None = None,
) -> IngestResult:
    """Ingest a batch of local source files described by a SourceManifest."""
    if clock is None:
        clock = SystemClock()

    if not manifest_path.is_file():
        raise FileNotFoundError(f"Manifest file '{manifest_path}' does not exist.")

    manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest = SourceManifest.model_validate(manifest_data)
    manifest_root = manifest_path.parent.resolve()

    with workspace_lock(workspace_path):
        ws_config = load_workspace_config(workspace_path)
        store = ArtifactStore(workspace_path)
        engine = create_sqlite_engine(workspace_path / "state.sqlite3")
        session_factory = get_session_factory(engine)

        item_results: list[IngestItemResult] = []
        total_observations = 0

        with session_factory() as session:
            for item in manifest.sources:
                res = _process_manifest_item(
                    session=session,
                    store=store,
                    manifest_root=manifest_root,
                    item=item,
                    mode=ws_config.mode,
                    clock=clock,
                )
                item_results.append(res)
                if res.status == "ok":
                    total_observations += res.observation_count

            session.commit()
        engine.dispose()

    successful = sum(1 for r in item_results if r.status == "ok")
    failed = sum(1 for r in item_results if r.status != "ok")

    return IngestResult(
        manifest_id=manifest.manifest_id,
        total_sources=len(manifest.sources),
        successful_sources=successful,
        failed_sources=failed,
        total_observations=total_observations,
        items=item_results,
    )


def _process_manifest_item(
    session: Any,
    store: ArtifactStore,
    manifest_root: Path,
    item: SourceManifestItem,
    mode: Any,
    clock: Clock,
) -> IngestItemResult:
    """Process a single manifest item safely."""
    target_file = (manifest_root / item.path).resolve()

    # Path traversal and existence checks
    try:
        target_file.relative_to(manifest_root)
    except ValueError:
        return IngestItemResult(
            path=item.path,
            status="failed",
            error=f"Source file '{item.path}' resolves outside allowed directory root '{manifest_root}'",
        )

    if not target_file.is_file():
        return IngestItemResult(
            path=item.path,
            status="failed",
            error=f"Source file '{target_file}' not found",
        )

    # Size check (20 MiB limit)
    size = target_file.stat().st_size
    if size > 20 * 1024 * 1024:
        return IngestItemResult(
            path=item.path,
            status="failed",
            error=f"Source file exceeds 20 MiB limit (found {size} bytes)",
        )

    raw_bytes = target_file.read_bytes()

    # Hash verification if expected_hash declared
    if item.expected_hash:
        actual_hash = hashlib.sha256(raw_bytes).hexdigest()
        if actual_hash != item.expected_hash:
            return IngestItemResult(
                path=item.path,
                status="failed",
                error=f"Expected hash {item.expected_hash} does not match actual {actual_hash}",
            )

    # Store raw artifact
    try:
        raw_rec = store.store(
            raw_bytes, media_type="application/octet-stream", synthetic=item.synthetic, clock=clock
        )
    except Exception as exc:
        return IngestItemResult(
            path=item.path,
            status="failed",
            error=f"Failed to store raw artifact: {exc}",
        )

    # Register raw artifact in DB if not present
    if not session.get(ArtifactModel, raw_rec.sha256):
        session.add(
            ArtifactModel(
                sha256=raw_rec.sha256,
                relative_path=raw_rec.relative_path,
                byte_size=raw_rec.byte_size,
                media_type=raw_rec.media_type,
                synthetic=raw_rec.synthetic,
                created_at=raw_rec.created_at,
            )
        )
        session.flush()

    # Extract text
    try:
        extracted = extract_document(raw_bytes, source_type=item.source_type)
    except ExtractionError as exc:
        return IngestItemResult(
            path=item.path,
            status="failed",
            error=f"Extraction failed: {exc}",
        )

    norm_bytes = extracted.normalized_text.encode("utf-8")
    norm_rec = store.store(
        norm_bytes, media_type=extracted.media_type, synthetic=item.synthetic, clock=clock
    )

    if norm_rec.sha256 != raw_rec.sha256 and not session.get(ArtifactModel, norm_rec.sha256):
        session.add(
            ArtifactModel(
                sha256=norm_rec.sha256,
                relative_path=norm_rec.relative_path,
                byte_size=norm_rec.byte_size,
                media_type=norm_rec.media_type,
                synthetic=norm_rec.synthetic,
                created_at=norm_rec.created_at,
            )
        )
        session.flush()

    # Source persistence (deduplicated by identity_key)
    source = (
        session.execute(select(SourceModel).where(SourceModel.identity_key == item.identity_key))
        .scalars()
        .first()
    )

    if not source:
        source_id = IdFactory.make_id(mode, seed=f"src-{item.identity_key}")
        source = SourceModel(
            source_id=source_id,
            canonical_locator=item.canonical_locator,
            publisher=item.publisher,
            source_type=item.source_type,
            identity_key=item.identity_key,
        )
        session.add(source)
        session.flush()
    else:
        source_id = source.source_id

    # Snapshot persistence
    published_val = (
        item.published_at.normalized_value
        if hasattr(item.published_at, "normalized_value")
        else str(item.published_at)
    )
    event_val = (
        item.event_time.normalized_value
        if item.event_time and hasattr(item.event_time, "normalized_value")
        else None
    )

    snapshot_seed = f"snap-{source_id}-{raw_rec.sha256}-{published_val}"
    snapshot_id = IdFactory.make_id(mode, seed=snapshot_seed)

    existing_snap = session.get(SourceSnapshotModel, snapshot_id)
    if not existing_snap:
        snap = SourceSnapshotModel(
            snapshot_id=snapshot_id,
            source_id=source_id,
            raw_hash=raw_rec.sha256,
            normalized_hash=norm_rec.sha256,
            published_at=published_val,
            event_time=event_val,
            data_period=item.data_period,
            acquired_at=clock.now_iso(),
            available_at=published_val,
            provenance=item.provenance,
            synthetic=item.synthetic,
        )
        session.add(snap)
        session.flush()

        # Observations for each extracted section
        obs_count = 0
        for locator, section_text in extracted.sections:
            text_hash = hashlib.sha256(section_text.encode("utf-8")).hexdigest()
            obs_ident = f"{snapshot_id}:{locator}:{text_hash}"
            obs_id = IdFactory.make_id(mode, seed=f"obs-{obs_ident}")

            obs = ObservationModel(
                observation_id=obs_id,
                snapshot_id=snapshot_id,
                locator=locator,
                text_hash=text_hash,
                candidate_event_key=None,
                created_at=clock.now_iso(),
                identity_key=obs_ident,
            )
            session.add(obs)
            obs_count += 1
        session.flush()
    else:
        # Re-imported existing snapshot
        stmt = select(ObservationModel).where(ObservationModel.snapshot_id == snapshot_id)
        obs_count = len(session.execute(stmt).scalars().all())

    return IngestItemResult(
        path=item.path,
        status="ok",
        source_id=source_id,
        snapshot_id=snapshot_id,
        observation_count=obs_count,
    )


def query_snapshot_as_of(
    workspace_path: Path,
    locator_or_identity: str,
    as_of_iso: str,
) -> SourceSnapshotModel | None:
    """Query the most recent source snapshot for a canonical locator or identity key available as of a given timestamp."""
    engine = create_sqlite_engine(workspace_path / "state.sqlite3")
    session_factory = get_session_factory(engine)
    with session_factory() as session:
        stmt = (
            select(SourceSnapshotModel)
            .join(SourceModel, SourceSnapshotModel.source_id == SourceModel.source_id)
            .where(
                (SourceModel.canonical_locator == locator_or_identity)
                | (SourceModel.identity_key == locator_or_identity)
            )
            .where(SourceSnapshotModel.available_at <= as_of_iso)
            .order_by(
                SourceSnapshotModel.available_at.desc(),
                SourceSnapshotModel.acquired_at.desc(),
            )
        )
        snap = session.execute(stmt).scalars().first()
        if snap is not None:
            session.expunge(snap)
        engine.dispose()
        return snap
