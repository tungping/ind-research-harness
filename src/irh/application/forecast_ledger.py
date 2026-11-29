"""Append-only Forecast Ledger operations over canonical State Authority."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from sqlalchemy import select

from irh.application.state_authority import (
    IdempotencyKeyConflictError,
    StateAuthority,
    StateAuthorityError,
)
from irh.application.workspace import load_workspace_config
from irh.contracts.canonical import (
    CanonicalLink,
    CanonicalRevision,
    ClaimPayload,
    ClaimType,
    LinkRelation,
    ObjectKind,
    ValidityStatus,
)
from irh.contracts.diff import (
    CommitDisposition,
    CommitOutcome,
    CreateRevisionOp,
    StateDiff,
    SupersedeOp,
)
from irh.contracts.forecast import (
    ForecastAdjudication,
    ForecastEventKind,
    ForecastLedgerData,
    ForecastOutcomeLabel,
    ForecastRecordRequest,
    ForecastScoreability,
    ForecastStatus,
)
from irh.domain.common import IdFactory
from irh.infrastructure.persistence.database import create_sqlite_engine, get_session_factory
from irh.infrastructure.persistence.models import (
    CommitOutcomeModel,
    PolicyVersionModel,
    RunModel,
    RunRecordModel,
    WorkspaceMetaModel,
)
from irh.ports.clock import Clock, SystemClock


class ForecastLedgerError(ValueError):
    """Raised when a Forecast Ledger request violates its frozen contract."""


@dataclass(frozen=True)
class ForecastMutationResult:
    """Result of recording or revising a forecast under canonical State Authority."""

    forecast_id: str
    outcome: CommitOutcome


class ForecastLedger:
    """Record scoreable forecasts as append-only canonical Claim revisions."""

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

    def record(self, request: ForecastRecordRequest) -> ForecastMutationResult:
        """Record a new scoreable forecast with source, Run, and Policy bindings."""

        forecast_id = request.forecast_id or IdFactory.make_id(
            self.config.mode, seed=f"forecast:{request.idempotency_key}"
        )
        request_hash = self._request_hash("record", request)
        replay = self._existing_event(forecast_id, request.idempotency_key, request_hash)
        if replay is not None:
            return ForecastMutationResult(forecast_id, replay)

        now = self.clock.now()
        self._validate_timing(request, now)
        self._validate_run_and_policy(request)
        current = {revision.object_id: revision for revision in self.authority.get_current_state()}
        self._validate_basis(request, current)
        if forecast_id in current:
            raise ForecastLedgerError(f"Forecast ID '{forecast_id}' already exists.")

        data = ForecastLedgerData(
            terms=request.terms,
            research_run_id=request.research_run_id,
            policy_id=request.policy_id,
            policy_version=request.policy_version,
            status=ForecastStatus.OPEN,
            event_kind=ForecastEventKind.RECORDED,
            event_at=now,
            idempotency_key=request.idempotency_key,
            request_sha256=request_hash,
        )
        payload = {
            **ClaimPayload(
                claim_type=ClaimType.FORECAST,
                subject=request.subject,
                statement=request.statement,
                applicable_scope=request.applicable_scope,
            ).model_dump(),
            "forecast_ledger": data.model_dump(mode="json"),
        }
        revision = CanonicalRevision(
            object_id=forecast_id,
            revision=1,
            kind=ObjectKind.CLAIM,
            topic_id=self.config.topic_id,
            validity=ValidityStatus.ACTIVE,
            payload=payload,
            search_text=f"{request.subject} {request.statement} {request.terms.variable}",
        )
        links = [
            CanonicalLink(
                owner_id=forecast_id,
                owner_revision=1,
                target_id=basis.object_id,
                target_revision=basis.revision,
                relation=LinkRelation.SUPPORTS,
                rationale=basis.rationale,
            )
            for basis in request.basis
        ]
        diff = StateDiff(
            diff_id=IdFactory.make_id(
                self.config.mode, seed=f"forecast-record-diff:{request.idempotency_key}"
            ),
            topic_id=self.config.topic_id,
            base_state_version=self.authority.get_current_state_version(),
            policy_version=request.policy_id,
            idempotency_key=request.idempotency_key,
            operations=[CreateRevisionOp(revision=revision, links=links)],
            reason=f"Record scoreable forecast {forecast_id}.",
        )
        outcome = self.authority.submit_diff(diff, run_id=request.research_run_id)
        return ForecastMutationResult(forecast_id, outcome)

    def revise(
        self,
        forecast_id: str,
        request: ForecastRecordRequest,
        *,
        reason: str,
    ) -> ForecastMutationResult:
        """Supersede an open forecast with a new immutable Forecast Claim."""

        normalized_reason = reason.strip()
        if not normalized_reason:
            raise ForecastLedgerError("A forecast revision requires a nonblank reason.")
        new_forecast_id = request.forecast_id or IdFactory.make_id(
            self.config.mode,
            seed=f"forecast-revision:{forecast_id}:{request.idempotency_key}",
        )
        if new_forecast_id == forecast_id:
            raise ForecastLedgerError("A revised forecast must use a new forecast ID.")
        request_hash = self._request_hash(
            "revise",
            request,
            {"supersedes_forecast_id": forecast_id, "reason": normalized_reason},
        )
        replay = self._existing_event(
            new_forecast_id,
            request.idempotency_key,
            request_hash,
        )
        if replay is not None:
            return ForecastMutationResult(new_forecast_id, replay)

        now = self.clock.now()
        self._validate_timing(request, now)
        self._validate_run_and_policy(request)
        current = {revision.object_id: revision for revision in self.authority.get_current_state()}
        self._validate_basis(request, current)
        original = current.get(forecast_id)
        if original is None or original.kind != ObjectKind.CLAIM:
            raise ForecastLedgerError(f"Active forecast '{forecast_id}' was not found.")
        original_data_raw = original.payload.get("forecast_ledger")
        if not isinstance(original_data_raw, dict):
            raise ForecastLedgerError(f"Object '{forecast_id}' is not a scoreable forecast.")
        original_data = ForecastLedgerData.model_validate(original_data_raw)
        if (
            original.validity != ValidityStatus.ACTIVE
            or original_data.status != ForecastStatus.OPEN
        ):
            raise ForecastLedgerError("Only an open forecast may be revised.")
        if original_data.terms.horizon_end <= now:
            raise ForecastLedgerError("A forecast cannot be revised after its horizon ends.")
        if new_forecast_id in current:
            raise ForecastLedgerError(f"Forecast ID '{new_forecast_id}' already exists.")

        data = ForecastLedgerData(
            terms=request.terms,
            research_run_id=request.research_run_id,
            policy_id=request.policy_id,
            policy_version=request.policy_version,
            status=ForecastStatus.OPEN,
            event_kind=ForecastEventKind.REVISED,
            event_at=now,
            event_reason=normalized_reason,
            supersedes_forecast_id=forecast_id,
            idempotency_key=request.idempotency_key,
            request_sha256=request_hash,
        )
        payload = {
            **ClaimPayload(
                claim_type=ClaimType.FORECAST,
                subject=request.subject,
                statement=request.statement,
                applicable_scope=request.applicable_scope,
            ).model_dump(),
            "forecast_ledger": data.model_dump(mode="json"),
        }
        revision = CanonicalRevision(
            object_id=new_forecast_id,
            revision=1,
            kind=ObjectKind.CLAIM,
            topic_id=self.config.topic_id,
            validity=ValidityStatus.ACTIVE,
            payload=payload,
            search_text=f"{request.subject} {request.statement} {request.terms.variable}",
        )
        links = [
            CanonicalLink(
                owner_id=new_forecast_id,
                owner_revision=1,
                target_id=basis.object_id,
                target_revision=basis.revision,
                relation=LinkRelation.SUPPORTS,
                rationale=basis.rationale,
            )
            for basis in request.basis
        ]
        diff = StateDiff(
            diff_id=IdFactory.make_id(
                self.config.mode,
                seed=f"forecast-revise-diff:{forecast_id}:{request.idempotency_key}",
            ),
            topic_id=self.config.topic_id,
            base_state_version=self.authority.get_current_state_version(),
            policy_version=request.policy_id,
            idempotency_key=request.idempotency_key,
            operations=[
                SupersedeOp(
                    object_id=forecast_id,
                    old_revision=original.revision,
                    new_object_id=new_forecast_id,
                    reason=normalized_reason,
                ),
                CreateRevisionOp(revision=revision, links=links),
            ],
            reason=f"Revise forecast {forecast_id} as {new_forecast_id}.",
        )
        outcome = self.authority.submit_diff(diff, run_id=request.research_run_id)
        return ForecastMutationResult(new_forecast_id, outcome)

    def mark_due(
        self,
        forecast_id: str,
        *,
        idempotency_key: str,
        reason: str,
    ) -> CommitOutcome:
        """Append a due event after the forecast horizon, without resolving it."""

        normalized_reason = self._require_reason(reason)
        request_hash = self._lifecycle_hash(
            "mark_due", forecast_id, idempotency_key, normalized_reason
        )
        return self._append_lifecycle_event(
            forecast_id,
            idempotency_key=idempotency_key,
            request_sha256=request_hash,
            event_kind=ForecastEventKind.MARKED_DUE,
            status=ForecastStatus.DUE,
            reason=normalized_reason,
        )

    def void(
        self,
        forecast_id: str,
        *,
        idempotency_key: str,
        reason: str,
    ) -> CommitOutcome:
        """Retract the current forecast while preserving a terminal history event."""

        normalized_reason = self._require_reason(reason)
        request_hash = self._lifecycle_hash("void", forecast_id, idempotency_key, normalized_reason)
        return self._append_lifecycle_event(
            forecast_id,
            idempotency_key=idempotency_key,
            request_sha256=request_hash,
            event_kind=ForecastEventKind.VOIDED,
            status=ForecastStatus.VOIDED,
            reason=normalized_reason,
            validity=ValidityStatus.RETRACTED,
        )

    def mark_unresolved(
        self,
        forecast_id: str,
        *,
        idempotency_key: str,
        reason: str,
    ) -> CommitOutcome:
        """Keep an active forecast explicitly unresolved after a failed void attempt."""

        normalized_reason = self._require_reason(reason)
        request_hash = self._lifecycle_hash(
            "mark_unresolved", forecast_id, idempotency_key, normalized_reason
        )
        return self._append_lifecycle_event(
            forecast_id,
            idempotency_key=idempotency_key,
            request_sha256=request_hash,
            event_kind=ForecastEventKind.MARKED_UNRESOLVED,
            status=ForecastStatus.UNRESOLVED,
            reason=normalized_reason,
        )

    def list_forecasts(self) -> list[CanonicalRevision]:
        """Return current, non-retracted scoreable Forecast Ledger entries."""

        return [
            revision
            for revision in self.authority.get_current_state()
            if revision.kind == ObjectKind.CLAIM
            and revision.validity == ValidityStatus.ACTIVE
            and revision.forecast_scoreability == ForecastScoreability.SCOREABLE
        ]

    def unresolved(self) -> list[CanonicalRevision]:
        """Return due forecasts that do not yet have a resolved outcome label."""

        latest_labels: dict[str, ForecastAdjudication] = {}
        with self.session_factory() as session:
            rows = session.scalars(
                select(RunRecordModel).where(RunRecordModel.record_kind == "forecast_outcome_label")
            ).all()
            for row in rows:
                record = ForecastAdjudication.model_validate_json(row.payload_json)
                current = latest_labels.get(record.forecast_id)
                if current is None or record.label_version > current.label_version:
                    latest_labels[record.forecast_id] = record
        resolved = {
            ForecastOutcomeLabel.HIT,
            ForecastOutcomeLabel.MISS,
            ForecastOutcomeLabel.MIXED,
        }
        return [
            revision
            for revision in self.list_forecasts()
            if (
                revision.payload["forecast_ledger"]["status"]
                in {ForecastStatus.DUE.value, ForecastStatus.UNRESOLVED.value}
                or latest_labels.get(revision.object_id, None) is not None
                and latest_labels[revision.object_id].label == ForecastOutcomeLabel.UNRESOLVED
            )
            and (
                revision.object_id not in latest_labels
                or latest_labels[revision.object_id].label not in resolved
            )
        ]

    def get_history(self, forecast_id: str) -> list[CanonicalRevision]:
        """Return immutable revisions and lifecycle events for a forecast."""

        history = self.authority.get_object_history(forecast_id)
        if not any(
            revision.forecast_scoreability == ForecastScoreability.SCOREABLE for revision in history
        ):
            raise ForecastLedgerError(f"Forecast '{forecast_id}' was not found.")
        return history

    def get_basis_links(self, forecast_id: str) -> list[CanonicalLink]:
        """Return the basis links attached to the current forecast revision."""

        current = next(
            (revision for revision in self.list_forecasts() if revision.object_id == forecast_id),
            None,
        )
        if current is None:
            raise ForecastLedgerError(f"Active forecast '{forecast_id}' was not found.")
        return self.authority.get_links_for_revision(forecast_id, current.revision)

    def _append_lifecycle_event(
        self,
        forecast_id: str,
        *,
        idempotency_key: str,
        request_sha256: str,
        event_kind: ForecastEventKind,
        status: ForecastStatus,
        reason: str,
        validity: ValidityStatus = ValidityStatus.ACTIVE,
    ) -> CommitOutcome:
        replay = self._existing_event(forecast_id, idempotency_key, request_sha256)
        if replay is not None:
            return replay
        if not idempotency_key.strip():
            raise ForecastLedgerError("An idempotency key is required for every ledger event.")

        current = {revision.object_id: revision for revision in self.authority.get_current_state()}
        original = current.get(forecast_id)
        if original is None or original.kind != ObjectKind.CLAIM:
            raise ForecastLedgerError(f"Active forecast '{forecast_id}' was not found.")
        if original.validity != ValidityStatus.ACTIVE:
            raise ForecastLedgerError(f"Forecast '{forecast_id}' is no longer active.")
        raw_data = original.payload.get("forecast_ledger")
        if not isinstance(raw_data, dict):
            raise ForecastLedgerError(f"Object '{forecast_id}' is not a scoreable forecast.")
        prior_data = ForecastLedgerData.model_validate(raw_data)
        if prior_data.status != ForecastStatus.OPEN and event_kind == ForecastEventKind.MARKED_DUE:
            raise ForecastLedgerError("Only an open forecast can be marked due.")
        if (
            event_kind == ForecastEventKind.MARKED_DUE
            and self.clock.now() < prior_data.terms.horizon_end
        ):
            raise ForecastLedgerError("The forecast horizon has not ended.")

        now = self.clock.now()
        data = ForecastLedgerData(
            terms=prior_data.terms,
            research_run_id=prior_data.research_run_id,
            policy_id=prior_data.policy_id,
            policy_version=prior_data.policy_version,
            status=status,
            event_kind=event_kind,
            event_at=now,
            event_reason=reason,
            idempotency_key=idempotency_key,
            request_sha256=request_sha256,
        )
        payload = dict(original.payload)
        payload["forecast_ledger"] = data.model_dump(mode="json")
        next_revision = original.revision + 1
        revision = CanonicalRevision(
            object_id=forecast_id,
            revision=next_revision,
            kind=ObjectKind.CLAIM,
            topic_id=original.topic_id,
            validity=validity,
            confidence=original.confidence,
            retraction_reason=reason if validity == ValidityStatus.RETRACTED else None,
            payload=payload,
            search_text=original.search_text,
        )
        links = [
            CanonicalLink(
                owner_id=link.owner_id,
                owner_revision=next_revision,
                target_id=link.target_id,
                target_revision=link.target_revision,
                relation=link.relation,
                rationale=link.rationale,
                qa_record_id=link.qa_record_id,
            )
            for link in self.authority.get_links_for_revision(forecast_id, original.revision)
        ]
        diff = StateDiff(
            diff_id=IdFactory.make_id(
                self.config.mode,
                seed=f"forecast-{event_kind.value}-diff:{forecast_id}:{idempotency_key}",
            ),
            topic_id=self.config.topic_id,
            base_state_version=self.authority.get_current_state_version(),
            policy_version=prior_data.policy_id,
            idempotency_key=idempotency_key,
            operations=[CreateRevisionOp(revision=revision, links=links)],
            reason=f"Forecast event {event_kind.value} for {forecast_id}: {reason}",
        )
        return self.authority.submit_diff(diff, run_id=prior_data.research_run_id)

    @staticmethod
    def _require_reason(reason: str) -> str:
        normalized = reason.strip()
        if not normalized:
            raise ForecastLedgerError("A nonblank reason is required for a lifecycle event.")
        return normalized

    @staticmethod
    def _lifecycle_hash(
        operation: str,
        forecast_id: str,
        idempotency_key: str,
        reason: str,
    ) -> str:
        content = {
            "operation": operation,
            "forecast_id": forecast_id,
            "idempotency_key": idempotency_key,
            "reason": reason,
        }
        canonical = json.dumps(content, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def _validate_timing(self, request: ForecastRecordRequest, now: datetime) -> None:
        if now.utcoffset() is None:
            raise ForecastLedgerError("The ledger clock must return a timezone-aware timestamp.")
        if request.terms.as_of_cutoff > now:
            raise ForecastLedgerError("as_of_cutoff cannot be later than the ledger record time.")
        if request.terms.horizon_end <= now:
            raise ForecastLedgerError(
                "A scoreable forecast must be recorded before its horizon ends."
            )

    def _validate_run_and_policy(self, request: ForecastRecordRequest) -> None:
        active_policy_path = self.workspace_path / "config" / "policy.toml"
        try:
            active_policy_content = active_policy_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ForecastLedgerError(
                "The active policy file is unavailable; refusing to guess its version."
            ) from exc
        active_policy_hash = hashlib.sha256(active_policy_content.encode("utf-8")).hexdigest()

        with self.session_factory() as session:
            workspace = session.get(WorkspaceMetaModel, self.config.workspace_id)
            if workspace is None:
                raise ForecastLedgerError("Workspace policy metadata is missing.")
            if request.policy_id != workspace.active_policy_id:
                raise ForecastLedgerError("Forecast policy_id must be the workspace active policy.")
            policy_versions = session.scalars(
                select(PolicyVersionModel).where(
                    PolicyVersionModel.policy_id == workspace.active_policy_id
                )
            ).all()
            matching_active = [
                version
                for version in policy_versions
                if version.canonical_hash == active_policy_hash
            ]
            if len(matching_active) != 1:
                raise ForecastLedgerError(
                    "The active policy file must match exactly one registered PolicyVersion; "
                    "refusing to guess the active version."
                )
            active_version = matching_active[0]
            stored_payload_hash = hashlib.sha256(
                active_version.payload_json.encode("utf-8")
            ).hexdigest()
            if stored_payload_hash != active_version.canonical_hash:
                raise ForecastLedgerError(
                    "The registered active PolicyVersion payload does not match its canonical hash."
                )
            if request.policy_version != active_version.version:
                raise ForecastLedgerError(
                    "Forecast policy_version must match active PolicyVersion "
                    f"'{active_version.policy_id}@{active_version.version}'."
                )
            run = session.get(RunModel, request.research_run_id)
            if run is None:
                raise ForecastLedgerError(
                    f"Research Run '{request.research_run_id}' was not found."
                )
            if run.kind.lower() != "research" or run.topic_id != self.config.topic_id:
                raise ForecastLedgerError(
                    "Forecasts must bind to a research Run for the workspace topic."
                )

    def _validate_basis(
        self,
        request: ForecastRecordRequest,
        current: dict[str, CanonicalRevision],
    ) -> None:
        for basis in request.basis:
            target = current.get(basis.object_id)
            if target is None or target.validity != ValidityStatus.ACTIVE:
                raise ForecastLedgerError(f"Forecast basis '{basis.object_id}' is not active.")
            if target.revision != basis.revision:
                raise ForecastLedgerError(
                    f"Forecast basis '{basis.object_id}' revision {basis.revision} is stale; "
                    f"current revision is {target.revision}."
                )
            if target.topic_id != self.config.topic_id:
                raise ForecastLedgerError(
                    f"Forecast basis '{basis.object_id}' belongs to another research topic."
                )
            if target.kind not in {ObjectKind.CLAIM, ObjectKind.EVIDENCE}:
                raise ForecastLedgerError(
                    "Forecast basis must reference a canonical Claim or Evidence revision."
                )

    def _request_hash(
        self,
        operation: str,
        request: ForecastRecordRequest,
        context: dict[str, str] | None = None,
    ) -> str:
        content = {
            "operation": operation,
            "request": request.model_dump(mode="json"),
            "context": context or {},
        }
        canonical = json.dumps(content, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def _existing_event(
        self,
        forecast_id: str,
        idempotency_key: str,
        request_sha256: str,
    ) -> CommitOutcome | None:
        history = self.authority.get_object_history(forecast_id)
        for revision in history:
            ledger_data = revision.payload.get("forecast_ledger")
            if not isinstance(ledger_data, dict):
                continue
            if ledger_data.get("idempotency_key") != idempotency_key:
                continue
            if ledger_data.get("request_sha256") != request_sha256:
                raise IdempotencyKeyConflictError(
                    f"Idempotency key '{idempotency_key}' was previously used for a different forecast request."
                )
            with self.session_factory() as session:
                outcome = session.get(CommitOutcomeModel, idempotency_key)
                if outcome is None:
                    raise StateAuthorityError(
                        f"Forecast event '{idempotency_key}' has no commit outcome."
                    )
                return CommitOutcome(
                    idempotency_key=outcome.idempotency_key,
                    diff_hash=outcome.diff_hash,
                    disposition=CommitDisposition(outcome.disposition),
                    commit_id=outcome.commit_id,
                    resulting_state_version=outcome.resulting_state_version,
                    reason=outcome.reason,
                )
        return None
