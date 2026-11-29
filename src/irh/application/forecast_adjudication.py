"""Append-only outcome adjudication for scoreable Forecast Ledger entries."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path, PurePosixPath

from sqlalchemy import select
from sqlalchemy.orm import Session

from irh.application.state_authority import StateAuthority
from irh.application.workspace import load_workspace_config
from irh.contracts.canonical import ObjectKind, ValidityStatus
from irh.contracts.forecast import (
    ForecastAdjudication,
    ForecastAdjudicationRequest,
    ForecastDisagreementStatus,
    ForecastEvidenceAvailability,
    ForecastLedgerData,
    ForecastOutcomeLabel,
    ForecastResolutionEvidence,
    ForecastScoreability,
)
from irh.domain.common import IdFactory
from irh.infrastructure.artifacts.store import ArtifactStore
from irh.infrastructure.persistence.database import create_sqlite_engine, get_session_factory
from irh.infrastructure.persistence.lock import workspace_lock
from irh.infrastructure.persistence.models import (
    ArtifactModel,
    ObservationModel,
    RunModel,
    RunRecordModel,
    SourceSnapshotModel,
)
from irh.ports.clock import Clock, SystemClock

_ADJUDICATION_RECORD_KIND = "forecast_outcome_label"


class ForecastAdjudicationError(ValueError):
    """Raised when an outcome label violates its frozen forecast contract."""


class ForecastAdjudicator:
    """Store versioned labels separately from canonical research State."""

    def __init__(self, workspace_path: Path, clock: Clock | None = None) -> None:
        self.workspace_path = workspace_path
        self.clock = clock or SystemClock()
        self.config = load_workspace_config(workspace_path)
        self.authority = StateAuthority(workspace_path, clock=self.clock)
        self.engine = create_sqlite_engine(workspace_path / "state.sqlite3")
        self.session_factory = get_session_factory(self.engine)

    def close(self) -> None:
        self.authority.close()
        self.engine.dispose()

    def adjudicate(self, request: ForecastAdjudicationRequest) -> ForecastAdjudication:
        """Append a label version after checking the frozen terms and retained evidence."""

        request_sha256 = self._request_sha256(request)
        label_id = IdFactory.make_id(
            self.config.mode,
            seed=f"forecast-label:{request.forecast_id}:{request.idempotency_key}",
        )
        with workspace_lock(self.workspace_path):
            with self.session_factory() as lookup_session:
                existing = lookup_session.get(RunRecordModel, label_id)
                if existing is not None:
                    if (
                        existing.record_kind != _ADJUDICATION_RECORD_KIND
                        or existing.input_digest != request_sha256
                    ):
                        raise ForecastAdjudicationError(
                            "Idempotency key was already used for a different request."
                        )
                    return ForecastAdjudication.model_validate_json(existing.payload_json)

            current = {
                revision.object_id: revision for revision in self.authority.get_current_state()
            }.get(request.forecast_id)
            if current is None or current.kind != ObjectKind.CLAIM:
                raise ForecastAdjudicationError(
                    f"Forecast '{request.forecast_id}' is not in current canonical State."
                )
            if current.validity != ValidityStatus.ACTIVE:
                raise ForecastAdjudicationError(f"Forecast '{request.forecast_id}' is not active.")
            if current.forecast_scoreability != ForecastScoreability.SCOREABLE:
                raise ForecastAdjudicationError(
                    "Only scoreable Forecast Ledger entries can be adjudicated."
                )

            raw_ledger = current.payload.get("forecast_ledger")
            if not isinstance(raw_ledger, dict):
                raise ForecastAdjudicationError("Forecast Ledger data is missing.")
            ledger_data = ForecastLedgerData.model_validate(raw_ledger)
            now = self.clock.now()
            self._validate_due_state(request, ledger_data, now)

            with self.session_factory() as session:
                session.connection(execution_options={"irh_immediate_transaction": True})
                existing = session.get(RunRecordModel, label_id)
                if existing is not None:
                    if (
                        existing.record_kind != _ADJUDICATION_RECORD_KIND
                        or existing.input_digest != request_sha256
                    ):
                        raise ForecastAdjudicationError(
                            "Idempotency key was already used for a different request."
                        )
                    return ForecastAdjudication.model_validate_json(existing.payload_json)

                prior = max(
                    (
                        item
                        for item in self._all_records(session)
                        if item.forecast_id == request.forecast_id
                    ),
                    key=lambda item: item.label_version,
                    default=None,
                )
                if prior is None:
                    if request.expected_previous_version is not None:
                        raise ForecastAdjudicationError(
                            "The expected previous label version does not exist."
                        )
                    version = 1
                    supersedes_version = None
                else:
                    if request.expected_previous_version != prior.label_version:
                        raise ForecastAdjudicationError(
                            "Relabel must name the current expected_previous_version."
                        )
                    version = prior.label_version + 1
                    supersedes_version = prior.label_version

                evidence = self._resolve_evidence(request, ledger_data, now, session)
                self._validate_label_evidence(request, ledger_data, evidence)
                rule_hash = hashlib.sha256(
                    ledger_data.terms.resolution_rule.encode("utf-8")
                ).hexdigest()
                record = ForecastAdjudication(
                    label_id=label_id,
                    forecast_id=request.forecast_id,
                    forecast_revision=current.revision,
                    label_version=version,
                    label=request.label,
                    resolution_rule_version=f"sha256:{rule_hash}",
                    resolution_rule_sha256=rule_hash,
                    adjudicator_id=request.adjudicator_id,
                    rationale=request.rationale,
                    unresolved_reason=request.unresolved_reason,
                    evidence=evidence,
                    adjudicated_at=now,
                    disagreement_status=request.disagreement_status,
                    disagreements=request.disagreements,
                    supersedes_label_version=supersedes_version,
                    relabel_reason=request.relabel_reason,
                    affected_comparison_ids=request.affected_comparison_ids,
                    idempotency_key=request.idempotency_key,
                    request_sha256=request_sha256,
                )
                session.add(
                    RunModel(
                        run_id=record.label_id,
                        kind="forecast_adjudication",
                        topic_id=current.topic_id,
                        lifecycle="completed",
                        stage="adjudication",
                        wait_reason=None,
                        completeness=None,
                        resolution=record.label.value,
                        commit_disposition=None,
                        checkpoint_version=record.label_version,
                    )
                )
                session.add(
                    RunRecordModel(
                        record_id=record.label_id,
                        run_id=record.label_id,
                        record_kind=_ADJUDICATION_RECORD_KIND,
                        stage="adjudication",
                        attempt_no=record.label_version,
                        input_digest=record.request_sha256,
                        artifact_hash=None,
                        payload_json=record.model_dump_json(),
                        created_at=record.adjudicated_at.isoformat(),
                    )
                )
                session.commit()
                return record

    def history(self, forecast_id: str) -> list[ForecastAdjudication]:
        """Return every immutable label version for one forecast."""

        with self.session_factory() as session:
            records = self._all_records(session)
        return sorted(
            (record for record in records if record.forecast_id == forecast_id),
            key=lambda record: record.label_version,
        )

    def latest_labels(self) -> list[ForecastAdjudication]:
        """Return the latest label for each active, scoreable forecast."""

        active_forecast_ids = {
            revision.object_id
            for revision in self.authority.get_current_state()
            if revision.kind == ObjectKind.CLAIM
            and revision.validity == ValidityStatus.ACTIVE
            and revision.forecast_scoreability == ForecastScoreability.SCOREABLE
        }
        with self.session_factory() as session:
            records = self._all_records(session)
        latest: dict[str, ForecastAdjudication] = {}
        for record in records:
            if record.forecast_id in active_forecast_ids and (
                record.forecast_id not in latest
                or record.label_version > latest[record.forecast_id].label_version
            ):
                latest[record.forecast_id] = record
        return [latest[forecast_id] for forecast_id in sorted(latest)]

    def resolved_denominator(self) -> list[ForecastAdjudication]:
        """Return current HIT/MISS/MIXED labels; NOT_DUE and UNRESOLVED are excluded."""

        resolved = {
            ForecastOutcomeLabel.HIT,
            ForecastOutcomeLabel.MISS,
            ForecastOutcomeLabel.MIXED,
        }
        return [record for record in self.latest_labels() if record.label in resolved]

    @staticmethod
    def _request_sha256(request: ForecastAdjudicationRequest) -> str:
        content = json.dumps(
            request.model_dump(mode="json"),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(content.encode("utf-8")).hexdigest()

    @staticmethod
    def _all_records(session: Session) -> list[ForecastAdjudication]:
        rows = session.scalars(
            select(RunRecordModel).where(RunRecordModel.record_kind == _ADJUDICATION_RECORD_KIND)
        ).all()
        return [ForecastAdjudication.model_validate_json(row.payload_json) for row in rows]

    @staticmethod
    def _validate_due_state(
        request: ForecastAdjudicationRequest,
        ledger_data: ForecastLedgerData,
        now: datetime,
    ) -> None:
        if now.utcoffset() is None:
            raise ForecastAdjudicationError("Adjudication clock must be timezone-aware.")
        not_due = now < ledger_data.terms.horizon_end
        if not_due and request.label != ForecastOutcomeLabel.NOT_DUE:
            raise ForecastAdjudicationError(
                "Only NOT_DUE can be recorded before the forecast horizon ends."
            )
        if not not_due and request.label == ForecastOutcomeLabel.NOT_DUE:
            raise ForecastAdjudicationError(
                "A forecast cannot be labeled NOT_DUE after its horizon ends."
            )

    def _resolve_evidence(
        self,
        request: ForecastAdjudicationRequest,
        ledger_data: ForecastLedgerData,
        now: datetime,
        session: Session,
    ) -> list[ForecastResolutionEvidence]:
        allowed_source_ids = set(ledger_data.terms.resolution_source_ids)
        basis_ids = {
            link.target_id
            for rev in self.authority.get_object_history(request.forecast_id)
            for link in self.authority.get_links_for_revision(request.forecast_id, rev.revision)
        }
        evidence: list[ForecastResolutionEvidence] = []
        artifact_store: ArtifactStore | None = None
        for ref in request.evidence_refs:
            if allowed_source_ids and ref.source_id not in allowed_source_ids:
                raise ForecastAdjudicationError(
                    f"Evidence source '{ref.source_id}' is not registered on the forecast."
                )
            snapshot = session.get(SourceSnapshotModel, ref.snapshot_id)
            observation = session.get(ObservationModel, ref.observation_id)
            if snapshot is None or observation is None:
                raise ForecastAdjudicationError(
                    "Evidence snapshot or observation is not retained in this workspace."
                )
            if snapshot.source_id != ref.source_id or observation.snapshot_id != ref.snapshot_id:
                raise ForecastAdjudicationError(
                    "Evidence source, snapshot, and observation references do not match."
                )
            if artifact_store is None:
                if not (self.workspace_path / "artifacts" / "sha256").is_dir():
                    raise ForecastAdjudicationError(
                        "Evidence artifact storage is missing from this workspace."
                    )
                artifact_store = ArtifactStore(self.workspace_path)
            raw_artifact = self._require_retained_artifact(
                session, artifact_store, snapshot.raw_hash
            )
            normalized_artifact = self._require_retained_artifact(
                session, artifact_store, snapshot.normalized_hash
            )
            published_at = self._parse_timestamp(snapshot.published_at, "published_at")
            retrieved_at = self._parse_timestamp(snapshot.acquired_at, "retrieved_at")
            if retrieved_at < published_at:
                raise ForecastAdjudicationError(
                    "Retained evidence was acquired before its publication timestamp."
                )
            if retrieved_at > now:
                raise ForecastAdjudicationError(
                    "Evidence cannot be used before its recorded retrieval time."
                )
            if not allowed_source_ids:
                if (
                    published_at < ledger_data.terms.horizon_start
                    or retrieved_at <= ledger_data.terms.as_of_cutoff
                    or ref.source_id in basis_ids
                    or ref.snapshot_id in basis_ids
                ):
                    raise ForecastAdjudicationError(
                        "Unbound pre-outcome resolution source requires post-cutoff outcome "
                        "evidence published at or after horizon_start."
                    )
            evidence.append(
                ForecastResolutionEvidence(
                    source_id=ref.source_id,
                    snapshot_id=ref.snapshot_id,
                    observation_id=ref.observation_id,
                    locator=observation.locator,
                    observation_text_sha256=observation.text_hash,
                    raw_artifact_sha256=raw_artifact.sha256,
                    raw_artifact_byte_size=raw_artifact.byte_size,
                    normalized_artifact_sha256=normalized_artifact.sha256,
                    normalized_artifact_byte_size=normalized_artifact.byte_size,
                    published_at=published_at,
                    retrieved_at=retrieved_at,
                    availability=ref.availability,
                    availability_reason=ref.availability_reason,
                    synthetic=snapshot.synthetic,
                )
            )
        return evidence

    def _require_retained_artifact(
        self,
        session: Session,
        artifact_store: ArtifactStore,
        expected_sha256: str,
    ) -> ArtifactModel:
        if len(expected_sha256) != 64 or any(
            character not in "0123456789abcdef" for character in expected_sha256
        ):
            raise ForecastAdjudicationError("Evidence artifact hash is invalid.")
        artifact = session.get(ArtifactModel, expected_sha256)
        if artifact is None:
            raise ForecastAdjudicationError(
                "Evidence snapshot artifact metadata is missing from retained storage."
            )
        expected_path = f"artifacts/sha256/{expected_sha256[:2]}/{expected_sha256}"
        relative_path = PurePosixPath(artifact.relative_path)
        if (
            relative_path.is_absolute()
            or ".." in relative_path.parts
            or str(relative_path) != expected_path
        ):
            raise ForecastAdjudicationError(
                "Evidence artifact path is not a safe workspace-relative ArtifactStore path."
            )
        workspace_root = self.workspace_path.resolve()
        try:
            artifact_path = (workspace_root / Path(*relative_path.parts)).resolve(strict=True)
        except OSError as exc:
            raise ForecastAdjudicationError(
                "Evidence artifact bytes are missing from retained storage."
            ) from exc
        if not artifact_path.is_relative_to(workspace_root) or not artifact_path.is_file():
            raise ForecastAdjudicationError(
                "Evidence artifact path escapes the workspace or is not a file."
            )
        try:
            content = artifact_store.retrieve(expected_sha256)
        except (OSError, ValueError) as exc:
            raise ForecastAdjudicationError(
                "Evidence artifact bytes are missing or fail SHA-256 verification."
            ) from exc
        if len(content) != artifact.byte_size:
            raise ForecastAdjudicationError(
                "Evidence artifact byte size does not match retained metadata."
            )
        if hashlib.sha256(content).hexdigest() != expected_sha256:
            raise ForecastAdjudicationError(
                "Evidence artifact bytes do not match the snapshot SHA-256."
            )
        return artifact

    @staticmethod
    def _validate_label_evidence(
        request: ForecastAdjudicationRequest,
        ledger_data: ForecastLedgerData,
        evidence: list[ForecastResolutionEvidence],
    ) -> None:
        if request.label not in {
            ForecastOutcomeLabel.HIT,
            ForecastOutcomeLabel.MISS,
            ForecastOutcomeLabel.MIXED,
        }:
            return
        if request.disagreement_status == ForecastDisagreementStatus.UNRESOLVED:
            raise ForecastAdjudicationError(
                "An unresolved disagreement cannot produce a resolved outcome label."
            )
        if not evidence:
            raise ForecastAdjudicationError(
                "Resolved outcome labels require retained registered evidence."
            )
        if (
            not ledger_data.terms.resolution_source_ids
            and not ledger_data.terms.resolution_source.strip()
        ):
            raise ForecastAdjudicationError("The forecast has no fixed resolution source IDs.")
        if any(item.availability != ForecastEvidenceAvailability.AVAILABLE for item in evidence):
            raise ForecastAdjudicationError(
                "Resolved outcome labels cannot use withdrawn or unavailable evidence."
            )

    @staticmethod
    def _parse_timestamp(value: str, field_name: str) -> datetime:
        try:
            timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ForecastAdjudicationError(
                f"Retained evidence {field_name} is not an ISO timestamp."
            ) from exc
        if timestamp.utcoffset() is None:
            raise ForecastAdjudicationError(
                f"Retained evidence {field_name} must be timezone-aware."
            )
        return timestamp
