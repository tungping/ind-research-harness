"""Atomic local acquisition into existing artifacts/source/snapshot/observation tables."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

from sqlalchemy import select

from irh.application.workspace import load_workspace_config
from irh.contracts.saved_content import SavedContentManifest
from irh.domain.common import IdFactory, TemporalPrecision, TemporalValue
from irh.infrastructure.artifacts.store import ArtifactStore
from irh.infrastructure.extractors.saved_content import parse_document
from irh.infrastructure.persistence.database import create_sqlite_engine, get_session_factory
from irh.infrastructure.persistence.lock import workspace_lock
from irh.infrastructure.persistence.models import (
    ArtifactModel,
    ObservationModel,
    SourceModel,
    SourceSnapshotModel,
)
from irh.ports.clock import Clock, SystemClock


def _media_type(value: str) -> str:
    return value.lower().split(";", 1)[0].strip()


def published_temporal(raw: str) -> TemporalValue:
    """Keep original date text/precision; unparseable is UNKNOWN, not acquisition time."""
    precision = TemporalPrecision.UNKNOWN
    normalized = "UNKNOWN"
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
            normalized = datetime.strptime(raw, "%Y-%m-%d").date().isoformat()
            precision = TemporalPrecision.DAY
        elif re.fullmatch(r"\d{4}-\d{2}", raw):
            datetime.strptime(raw, "%Y-%m")
            normalized, precision = raw, TemporalPrecision.MONTH
        elif re.fullmatch(r"\d{4}", raw):
            datetime.strptime(raw, "%Y")
            normalized, precision = raw, TemporalPrecision.YEAR
        elif "T" in raw:
            instant = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if instant.tzinfo is not None:
                normalized = instant.astimezone(UTC).isoformat()
                precision = TemporalPrecision.INSTANT
        else:
            for pattern in ("%B %d, %Y", "%b %d, %Y", "%B %d %Y", "%b %d %Y"):
                try:
                    normalized = datetime.strptime(raw, pattern).date().isoformat()
                    precision = TemporalPrecision.DAY
                    break
                except ValueError:
                    continue
    except ValueError:
        pass
    return TemporalValue(
        raw_text=raw,
        normalized_value=normalized,
        precision=precision,
        timezone="UTC" if precision == TemporalPrecision.INSTANT else None,
        basis="saved_document.published_date",
    )


def _ingest_saved_content(
    workspace: Path, manifest_path: Path, clock: Clock | None = None
) -> dict[str, Any]:
    """Validate the whole batch, archive bytes, stage material; never dispatch research."""
    clock = clock or SystemClock()
    manifest = SavedContentManifest.model_validate(json.loads(manifest_path.read_text()))
    root = manifest_path.parent.resolve()
    prepared = []
    for item in manifest.documents:
        path = (root / item.path).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            raise ValueError(f"invalid saved input path: {item.path}")
        if path.stat().st_size > 20 * 1024 * 1024:
            raise ValueError(f"saved input exceeds 20MiB: {item.path}")
        raw = path.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        if item.expected_raw_sha256 and digest != item.expected_raw_sha256:
            raise ValueError(f"raw SHA256 mismatch: {item.document_id}")
        metadata = item.model_dump()
        media = _media_type(item.content_type)
        if media not in {
            "text/html",
            "application/xhtml+xml",
            "application/xml",
            "text/xml",
            "application/rss+xml",
            "application/atom+xml",
        }:
            raise ValueError(f"unsupported saved media type: {item.document_id}")
        metadata["source_id"] = item.identity_key
        # Feed entries/descriptions are candidates, even if mislabeled article.
        if media in {"application/xml", "text/xml", "application/rss+xml", "application/atom+xml"}:
            try:
                tag = ElementTree.fromstring(raw).tag.rsplit("}", 1)[-1].lower()
            except ElementTree.ParseError as exc:
                raise ValueError(f"malformed XML: {item.document_id}") from exc
            if tag in {"rss", "feed", "rdf"}:
                metadata["document_role"] = "listing"
        parsed = parse_document(raw, metadata, Path(item.path))
        if parsed["status"] in {"PARSE_FAILED", "UNSUPPORTED"}:
            raise ValueError(f"{parsed['status']}: {item.document_id}")
        canonical = parsed["fields"]["canonical_url"]["value"]
        if canonical != "UNKNOWN" and canonical.rstrip("/") != item.url.rstrip("/"):
            raise ValueError(f"canonical URL conflict: {item.document_id}")
        date = published_temporal(parsed["fields"]["published_date"]["value"])
        if date.precision == TemporalPrecision.UNKNOWN and date.raw_text != "UNKNOWN":
            parsed["limitations"].append("UNPARSEABLE_PUBLISHED_DATE")
        parsed["published_temporal"] = date.model_dump(mode="json")
        prepared.append((item, raw, parsed))

    with workspace_lock(workspace):
        config = load_workspace_config(workspace)
        store = ArtifactStore(workspace)
        engine = create_sqlite_engine(workspace / "state.sqlite3")
        factory = get_session_factory(engine)
        created: set[str] = set()
        results = []
        try:
            with factory() as session:
                # All identity conflicts checked before any file/table writes.
                identities: dict[str, tuple[str, str, str]] = {}
                locators: dict[tuple[str, str], str] = {}
                for item, _, parsed in prepared:
                    media = _media_type(item.content_type)
                    kind = (
                        "html"
                        if media in {"text/html", "application/xhtml+xml"}
                        else "feed"
                        if parsed["document_role"] == "listing"
                        else "xml"
                    )
                    binding = (item.publisher, item.url, kind)
                    locator = (item.publisher, item.url)
                    if locator in locators and locators[locator] != item.identity_key:
                        raise ValueError(
                            f"same publisher/URL has different identity: {item.identity_key}"
                        )
                    locators[locator] = item.identity_key
                    existing = session.scalar(
                        select(SourceModel).where(SourceModel.identity_key == item.identity_key)
                    )
                    same_locator = session.scalar(
                        select(SourceModel).where(
                            SourceModel.publisher == item.publisher,
                            SourceModel.canonical_locator == item.url,
                        )
                    )
                    if same_locator and same_locator.identity_key != item.identity_key:
                        raise ValueError(
                            f"same publisher/URL has different identity: {item.identity_key}"
                        )
                    if (
                        item.identity_key in identities and identities[item.identity_key] != binding
                    ) or (
                        existing
                        and (existing.publisher, existing.canonical_locator, existing.source_type)
                        != binding
                    ):
                        raise ValueError(f"source identity conflict: {item.identity_key}")
                    identities[item.identity_key] = binding

                def archive(data: bytes, media: str, synthetic: bool) -> str:
                    digest = hashlib.sha256(data).hexdigest()
                    if store.exists(digest):
                        store.retrieve(digest)  # Check full hash, not just equal length.
                    record, fresh = store.store_with_created(
                        data, media_type=media, synthetic=synthetic, clock=clock
                    )
                    if fresh:
                        created.add(record.sha256)
                    if not session.get(ArtifactModel, record.sha256):
                        session.add(ArtifactModel(**record.model_dump()))
                        session.flush()
                    return digest

                for item, raw, parsed in prepared:
                    source_id = IdFactory.make_id(config.mode, seed=f"src-{item.identity_key}")
                    source = session.scalar(
                        select(SourceModel).where(SourceModel.identity_key == item.identity_key)
                    )
                    previous = False
                    if source:
                        source_id = source.source_id
                        previous = (
                            session.scalar(
                                select(SourceSnapshotModel.snapshot_id)
                                .where(SourceSnapshotModel.source_id == source_id)
                                .limit(1)
                            )
                            is not None
                        )
                    else:
                        session.add(
                            SourceModel(
                                source_id=source_id,
                                identity_key=item.identity_key,
                                publisher=item.publisher,
                                canonical_locator=item.url,
                                source_type=identities[item.identity_key][2],
                            )
                        )
                        session.flush()
                    raw_hash = archive(raw, item.content_type, item.synthetic)
                    body = parsed["fields"]["body"]["value"]
                    has_body = parsed["document_role"] == "article" and body != "UNKNOWN"
                    normalized = (
                        body.encode()
                        if has_body
                        else json.dumps(
                            {
                                key: parsed[key]
                                for key in (
                                    "fields",
                                    "document_role",
                                    "candidate_links",
                                    "published_temporal",
                                    "limitations",
                                )
                            },
                            sort_keys=True,
                            ensure_ascii=False,
                        ).encode()
                    )
                    normalized_hash = archive(
                        normalized, "text/plain" if has_body else "application/json", item.synthetic
                    )
                    snapshot_id = IdFactory.make_id(
                        config.mode, seed=f"saved-snapshot:{source_id}:{raw_hash}"
                    )
                    snapshot = session.get(SourceSnapshotModel, snapshot_id)
                    disposition = "reused" if snapshot else "updated" if previous else "fresh"
                    if snapshot:
                        provenance = json.loads(snapshot.provenance)
                        if (
                            provenance["document_role"] != parsed["document_role"]
                            or snapshot.normalized_hash != normalized_hash
                            or provenance["fields"] != parsed["fields"]
                        ):
                            raise ValueError(
                                f"same raw bytes have incompatible interpretation: {item.document_id}"
                            )
                        parsed = provenance
                    else:
                        snapshot = SourceSnapshotModel(
                            snapshot_id=snapshot_id,
                            source_id=source_id,
                            raw_hash=raw_hash,
                            normalized_hash=normalized_hash,
                            published_at=parsed["published_temporal"]["normalized_value"],
                            event_time=None,
                            data_period=None,
                            acquired_at=item.captured_at,
                            available_at=clock.now_iso(),
                            provenance=json.dumps(parsed, sort_keys=True, ensure_ascii=False),
                            synthetic=item.synthetic,
                        )
                        session.add(snapshot)
                        session.flush()
                    observations = list(
                        session.scalars(
                            select(ObservationModel).where(
                                ObservationModel.snapshot_id == snapshot_id
                            )
                        )
                    )
                    if has_body and not observations:
                        identity = f"{snapshot_id}:saved-content/body:{normalized_hash}"
                        observation = ObservationModel(
                            observation_id=IdFactory.make_id(config.mode, seed=f"obs-{identity}"),
                            snapshot_id=snapshot_id,
                            locator="saved-content/body",
                            text_hash=normalized_hash,
                            candidate_event_key=None,
                            created_at=clock.now_iso(),
                            identity_key=identity,
                        )
                        session.add(observation)
                        observations = [observation]
                        session.flush()
                    results.append(
                        {
                            "document_id": item.document_id,
                            "path": item.path,
                            "status": "partial" if parsed["limitations"] else disposition,
                            "disposition": disposition,
                            "source_id": source_id,
                            "snapshot_id": snapshot_id,
                            "observation_ids": [o.observation_id for o in observations],
                            "raw_hash": raw_hash,
                            "normalized_hash": normalized_hash,
                            "body_hash": normalized_hash if has_body else None,
                            "acquired_at": snapshot.acquired_at,
                            "available_at": snapshot.available_at,
                            "published_temporal": parsed["published_temporal"],
                            "fields": parsed["fields"],
                            "document_role": parsed["document_role"],
                            "candidate_links": parsed["candidate_links"],
                            "limitations": parsed["limitations"],
                            "research_started": False,
                        }
                    )
                session.commit()
        except Exception:
            # Only unregistered CAS files created by this failed atomic attempt.
            with factory() as session:
                for digest in created:
                    if session.get(ArtifactModel, digest) is None:
                        artifact_path = store.get_path(digest)
                        if artifact_path:
                            artifact_path.unlink()
            raise
        finally:
            engine.dispose()
    return {
        "manifest_id": manifest.manifest_id,
        "status": "acquired",
        "items": results,
        "network_fetch_performed": False,
        "research_started": False,
        "independent_confirmation": "NOT_ESTABLISHED_BY_INGESTION",
    }


class SavedContentRejected(ValueError):
    """Atomic rejection with per-input aborted results, not half-group success."""

    def __init__(self, message: str, items: list[dict[str, Any]]) -> None:
        super().__init__(message)
        self.result = {
            "status": "rejected",
            "message": message,
            "atomic_batch": True,
            "new_items_persisted": False,
            "items": items,
        }


def ingest_saved_content(
    workspace: Path, manifest_path: Path, clock: Clock | None = None
) -> dict[str, Any]:
    """Public application interface used by CLI and tests; no research dispatch."""
    data: Any = None
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        return _ingest_saved_content(workspace, manifest_path, clock)
    except (ValueError, OSError) as exc:
        documents = data.get("documents", []) if isinstance(data, dict) else []
        items = (
            [
                {
                    "document_id": doc.get("document_id"),
                    "path": doc.get("path"),
                    "status": "rejected",
                    "reason": "ATOMIC_BATCH_ABORTED",
                    "error": str(exc),
                }
                for doc in documents
                if isinstance(doc, dict)
            ]
            if isinstance(documents, list)
            else []
        )
        raise SavedContentRejected(str(exc), items) from exc
