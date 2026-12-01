"""Append-only attribution records stored in the existing per-Run record ledger."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from irh.application.workspace import load_workspace_config
from irh.contracts.failure_attribution import (
    FailureArtifactEvidence,
    FailureAttributionRecord,
    FailureAttributionRequest,
    FailureAttributionRunView,
    FailureAttributionSummary,
    FailureCategory,
    FailureCause,
    FailureCauseCategory,
    FailureEventKind,
)
from irh.domain.common import IdFactory, WorkspaceMode
from irh.infrastructure.artifacts.store import ArtifactStore
from irh.infrastructure.persistence.database import create_sqlite_engine, get_session_factory
from irh.infrastructure.persistence.models import (
    ArtifactModel,
    AutomationIncidentModel,
    ContractModel,
    PolicyVersionModel,
    RunModel,
    RunRecordModel,
    WorkspaceMetaModel,
)
from irh.ports.clock import Clock, SystemClock

FAILURE_TAXONOMY_VERSION = "wp3-v1"
FAILURE_RECORD_KIND = "failure_attribution"
_FAILURE_SIGNAL_RECORD_KINDS = frozenset(
    {
        "retrieval_failure",
        "retrieval_recovery",
        "contract_validation_failure",
        "executor_failure",
        "qa_report",
        "state_conflict",
        "policy_gate_rejected",
    }
)

_SUPPORTED_EVIDENCE_RECORD_KINDS: dict[FailureCauseCategory, frozenset[str]] = {
    FailureCauseCategory.RETRIEVAL: frozenset({"retrieval_failure", "retrieval_recovery"}),
    FailureCauseCategory.CONTRACT: frozenset({"contract_validation_failure"}),
    FailureCauseCategory.EXECUTOR: frozenset({"executor_failure"}),
    FailureCauseCategory.QA: frozenset({"qa_report"}),
    FailureCauseCategory.STATE: frozenset({"state_conflict"}),
    FailureCauseCategory.POLICY: frozenset({"policy_gate_rejected"}),
}


def _parse_utc_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC)


def _retrieval_recovery_matches_failure(
    failure_id: str, failure_payload: dict[str, object], recovery_payload: dict[str, object]
) -> bool:
    source_id = failure_payload.get("source_id")
    failure_finished_at = _parse_utc_timestamp(failure_payload.get("finished_at"))
    recovery_started_at = _parse_utc_timestamp(recovery_payload.get("started_at"))
    return (
        recovery_payload.get("recovered_from_record_id") == failure_id
        and isinstance(source_id, str)
        and bool(source_id.strip())
        and recovery_payload.get("source_id") == source_id
        and failure_finished_at is not None
        and recovery_started_at is not None
        and failure_finished_at <= recovery_started_at
    )


class FailureAttributionError(ValueError):
    """Raised when an attribution is not supported by the selected Run evidence."""


def append_failure_signal(
    session: Session,
    *,
    run_id: str,
    record_kind: str,
    stage: str,
    payload: dict[str, object],
    mode: WorkspaceMode,
    created_at: str,
) -> str:
    """Append one typed WP3 signal to the existing RunRecord ledger."""

    if record_kind not in _FAILURE_SIGNAL_RECORD_KINDS:
        raise FailureAttributionError(f"Unsupported failure evidence kind '{record_kind}'.")
    if session.get(RunModel, run_id) is None:
        raise FailureAttributionError(f"Research Run '{run_id}' was not found.")
    payload_json = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    input_digest = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
    attempt_no = (
        session.query(func.count(RunRecordModel.record_id))
        .filter(
            RunRecordModel.run_id == run_id,
            RunRecordModel.record_kind == record_kind,
        )
        .scalar()
        or 0
    ) + 1
    record_id = IdFactory.make_id(
        mode,
        seed=f"failure-signal:{run_id}:{record_kind}:{attempt_no}",
    )
    session.add(
        RunRecordModel(
            record_id=record_id,
            run_id=run_id,
            record_kind=record_kind,
            stage=stage,
            attempt_no=attempt_no,
            input_digest=input_digest,
            artifact_hash=None,
            payload_json=payload_json,
            created_at=created_at,
        )
    )
    return record_id


def record_policy_gate_rejection(
    workspace_path: Path,
    *,
    run_id: str,
    rule_id: str,
    reason: str,
    stage: str = "VERIFY",
    clock: Clock | None = None,
    extra_payload: dict[str, Any] | None = None,
) -> str | None:
    """Append a policy_gate_rejected signal bound to the active PolicyVersionModel for WP3 attribution."""
    policy_path = workspace_path / "config" / "policy.toml"
    try:
        active_policy_hash = hashlib.sha256(policy_path.read_bytes()).hexdigest()
    except OSError:
        return None

    ws_config = load_workspace_config(workspace_path)
    clk = clock or SystemClock()
    engine = create_sqlite_engine(workspace_path / "state.sqlite3")
    session_factory = get_session_factory(engine)
    try:
        with session_factory() as session:
            workspace = session.get(WorkspaceMetaModel, ws_config.workspace_id)
            if workspace is None or session.get(RunModel, run_id) is None:
                return None
            policy_versions = session.scalars(
                select(PolicyVersionModel).where(
                    PolicyVersionModel.policy_id == workspace.active_policy_id
                )
            ).all()
            matching_versions = [
                version
                for version in policy_versions
                if version.canonical_hash == active_policy_hash
                and hashlib.sha256(version.payload_json.encode("utf-8")).hexdigest()
                == version.canonical_hash
            ]
            if len(matching_versions) != 1:
                return None
            active_version = matching_versions[0]
            payload: dict[str, object] = {
                "decision": "rejected",
                "policy_id": workspace.active_policy_id,
                "policy_version": active_version.version,
                "rule_id": rule_id,
                "reason": reason,
            }
            if extra_payload:
                for key, val in extra_payload.items():
                    if key not in payload:
                        payload[key] = val
            record_id = append_failure_signal(
                session,
                run_id=run_id,
                record_kind="policy_gate_rejected",
                stage=stage,
                payload=payload,
                mode=ws_config.mode,
                created_at=clk.now_iso(),
            )
            session.commit()
            return record_id
    finally:
        engine.dispose()


class FailureAttributionLedger:
    """Persist and query versioned failure assessments in the existing RunRecord table."""

    def __init__(self, workspace_path: Path, clock: Clock | None = None) -> None:
        self.workspace_path = workspace_path
        self.clock = clock or SystemClock()
        self.config = load_workspace_config(workspace_path)
        self.engine = create_sqlite_engine(workspace_path / "state.sqlite3")
        self.session_factory = get_session_factory(self.engine)

    def close(self) -> None:
        self.engine.dispose()

    def record(self, request: FailureAttributionRequest) -> FailureAttributionRecord:
        """Append one evidence-linked assessment or a superseding classification."""

        request_hash = self._request_hash(request)
        with self.session_factory() as session:
            try:
                session.connection(execution_options={"irh_immediate_transaction": True})
                run = session.get(RunModel, request.run_id)
                if run is None:
                    raise FailureAttributionError(f"Research Run '{request.run_id}' was not found.")
                self._validate_context(session, request)
                evidence_artifacts = self._validate_causes(session, request)
                self._validate_incidents(session, request.incident_ids)

                all_records = self._records_for_failure(session, request.failure_id)
                if any(record.run_id != request.run_id for record in all_records):
                    raise FailureAttributionError(
                        f"Failure ID '{request.failure_id}' is already bound to another Run."
                    )
                current = max(all_records, key=lambda record: record.revision, default=None)
                if current is not None and current.request_sha256 == request_hash:
                    session.rollback()
                    return current
                if current is not None and request.classification_change_reason is None:
                    raise FailureAttributionError(
                        "Changing a failure classification requires classification_change_reason."
                    )

                revision = current.revision + 1 if current else 1
                record = FailureAttributionRecord(
                    **request.model_dump(mode="python"),
                    record_id=IdFactory.make_id(
                        self.config.mode,
                        seed=f"failure-attribution:{request.failure_id}:revision:{revision}",
                    ),
                    taxonomy_version=FAILURE_TAXONOMY_VERSION,
                    revision=revision,
                    supersedes_record_id=current.record_id if current else None,
                    recorded_at=self.clock.now(),
                    request_sha256=request_hash,
                    evidence_artifacts=evidence_artifacts,
                )
                primary_artifact = next((item.artifact_sha256 for item in evidence_artifacts), None)
                session.add(
                    RunRecordModel(
                        record_id=record.record_id,
                        run_id=request.run_id,
                        record_kind=FAILURE_RECORD_KIND,
                        stage="ATTRIBUTION",
                        attempt_no=revision,
                        input_digest=request_hash,
                        artifact_hash=primary_artifact,
                        payload_json=record.model_dump_json(),
                        created_at=self.clock.now_iso(),
                    )
                )
                session.commit()
                return record
            except (IntegrityError, OperationalError) as exc:
                session.rollback()
                raise FailureAttributionError(
                    f"Failure attribution could not be persisted: {exc.orig}"
                ) from exc
            except Exception:
                session.rollback()
                raise

    def read_run(
        self,
        run_id: str,
        *,
        category: FailureCategory | None = None,
        include_history: bool = False,
    ) -> FailureAttributionRunView:
        """Read current classifications, optional revision history, and fixed-denominator counts."""

        with self.session_factory() as session:
            run = session.get(RunModel, run_id)
            if run is None:
                raise FailureAttributionError(f"Research Run '{run_id}' was not found.")
            history = self._records_for_run(session, run_id)

        current_by_failure: dict[str, FailureAttributionRecord] = {}
        for record in history:
            existing = current_by_failure.get(record.failure_id)
            if existing is None or record.revision > existing.revision:
                current_by_failure[record.failure_id] = record
        current = sorted(
            current_by_failure.values(), key=lambda item: (item.occurred_at, item.failure_id)
        )
        summary = self._summary(current, history)
        if category is not None:
            current = [record for record in current if self._has_category(record, category)]
            history = [record for record in history if self._has_category(record, category)]
        else:
            history = sorted(history, key=lambda item: (item.failure_id, item.revision))
        return FailureAttributionRunView(
            run_id=run_id,
            run_lifecycle=run.lifecycle,
            run_resolution=run.resolution,
            records=current,
            history=history if include_history else [],
            summary=summary,
        )

    def _validate_context(self, session: Session, request: FailureAttributionRequest) -> None:
        if request.contract_id is not None and request.contract_version is not None:
            contract = session.get(ContractModel, (request.contract_id, request.contract_version))
            if contract is None or contract.run_id != request.run_id:
                raise FailureAttributionError(
                    "The referenced Contract version does not belong to the Research Run."
                )
            if request.policy_id is not None and contract.policy_id != request.policy_id:
                raise FailureAttributionError(
                    "The referenced Contract and Policy IDs do not match."
                )
        if request.policy_id is not None and request.policy_version is not None:
            if session.get(PolicyVersionModel, (request.policy_id, request.policy_version)) is None:
                raise FailureAttributionError("The referenced PolicyVersion was not found.")

    def _validate_incidents(self, session: Session, incident_ids: list[str]) -> None:
        for incident_id in incident_ids:
            if session.get(AutomationIncidentModel, incident_id) is None:
                raise FailureAttributionError(f"Automation incident '{incident_id}' was not found.")

    def _validate_causes(
        self, session: Session, request: FailureAttributionRequest
    ) -> list[FailureArtifactEvidence]:
        causes = [cause for cause in [request.primary_cause, *request.contributing_causes] if cause]
        artifact_evidence: dict[tuple[str, str], FailureArtifactEvidence] = {}
        artifact_store: ArtifactStore | None = None
        for cause in causes:
            supported_kinds = _SUPPORTED_EVIDENCE_RECORD_KINDS[cause.category]
            cause_records: list[RunRecordModel] = []
            for record_id in cause.evidence_record_ids:
                evidence = session.get(RunRecordModel, record_id)
                if evidence is None or evidence.run_id != request.run_id:
                    raise FailureAttributionError(
                        f"Evidence RunRecord '{record_id}' does not belong to Run '{request.run_id}'."
                    )
                if evidence.record_kind not in supported_kinds:
                    expected = ", ".join(sorted(supported_kinds))
                    raise FailureAttributionError(
                        f"Evidence RunRecord '{record_id}' has kind '{evidence.record_kind}', "
                        f"not evidence for category '{cause.category.value}' (expected {expected})."
                    )
                cause_records.append(evidence)
                self._validate_structured_evidence(cause, evidence, request)
                if evidence.artifact_hash is None:
                    continue
                artifact = session.get(ArtifactModel, evidence.artifact_hash)
                if artifact is None:
                    raise FailureAttributionError(
                        f"Evidence Artifact '{evidence.artifact_hash}' has no retained metadata."
                    )
                expected_path = f"artifacts/sha256/{artifact.sha256[:2]}/{artifact.sha256}"
                if artifact.relative_path != expected_path:
                    raise FailureAttributionError(
                        f"Evidence Artifact '{artifact.sha256}' has a non-canonical path."
                    )
                if artifact_store is None:
                    artifact_store = ArtifactStore(self.workspace_path)
                try:
                    data = artifact_store.retrieve(artifact.sha256)
                except (OSError, ValueError) as exc:
                    raise FailureAttributionError(
                        f"Evidence Artifact '{artifact.sha256}' is not intact: {exc}"
                    ) from exc
                if len(data) != artifact.byte_size:
                    raise FailureAttributionError(
                        f"Evidence Artifact '{artifact.sha256}' byte size does not match metadata."
                    )
                key = (record_id, artifact.sha256)
                artifact_evidence[key] = FailureArtifactEvidence(
                    evidence_record_id=record_id,
                    artifact_sha256=artifact.sha256,
                    relative_path=artifact.relative_path,
                    byte_size=artifact.byte_size,
                )
            if cause.category is FailureCauseCategory.RETRIEVAL:
                recovery_records = [
                    item for item in cause_records if item.record_kind == "retrieval_recovery"
                ]
                failure_records = {
                    item.record_id
                    for item in cause_records
                    if item.record_kind == "retrieval_failure"
                }
                if recovery_records and request.event_kind is not FailureEventKind.PARTIAL_SUCCESS:
                    raise FailureAttributionError(
                        "Retrieval recovery evidence requires event_kind partial_success."
                    )
                if (
                    request.event_kind is FailureEventKind.PARTIAL_SUCCESS
                    and cause_records
                    and (not recovery_records or not failure_records)
                ):
                    raise FailureAttributionError(
                        "A partially recovered retrieval must include its failed attempt and recovery."
                    )
                for recovery in recovery_records:
                    recovery_payload = json.loads(recovery.payload_json)
                    failed_id = recovery_payload.get("recovered_from_record_id")
                    failed_record = session.get(RunRecordModel, failed_id)
                    if (
                        failed_id not in failure_records
                        or failed_record is None
                        or failed_record.run_id != request.run_id
                        or failed_record.record_kind != "retrieval_failure"
                    ):
                        raise FailureAttributionError(
                            "Retrieval recovery evidence must include its failed attempt."
                        )
                    failed_payload = json.loads(failed_record.payload_json)
                    if not _retrieval_recovery_matches_failure(
                        failed_record.record_id, failed_payload, recovery_payload
                    ):
                        raise FailureAttributionError(
                            "Retrieval recovery must match the failed attempt's source and occur after it."
                        )
                run_recoveries = session.scalars(
                    select(RunRecordModel).where(
                        RunRecordModel.run_id == request.run_id,
                        RunRecordModel.record_kind == "retrieval_recovery",
                    )
                ).all()
                cited_record_ids = {item.record_id for item in cause_records}
                failures_by_id = {
                    item.record_id: json.loads(item.payload_json)
                    for item in cause_records
                    if item.record_kind == "retrieval_failure"
                }
                for failure_id, failure_payload in failures_by_id.items():
                    for recovery in run_recoveries:
                        try:
                            recovery_payload = json.loads(recovery.payload_json)
                        except json.JSONDecodeError:
                            continue
                        if (
                            not isinstance(recovery_payload, dict)
                            or recovery_payload.get("recovered_from_record_id") != failure_id
                        ):
                            continue
                        self._validate_structured_evidence(cause, recovery, request)
                        if not _retrieval_recovery_matches_failure(
                            failure_id, failure_payload, recovery_payload
                        ):
                            raise FailureAttributionError(
                                "Recorded retrieval recovery does not match its failed attempt's source or time order."
                            )
                        if (
                            recovery.record_id not in cited_record_ids
                            or request.event_kind is not FailureEventKind.PARTIAL_SUCCESS
                        ):
                            raise FailureAttributionError(
                                f"Retrieval failure '{failure_id}' has a recorded recovery; "
                                "include its recovery evidence and classify it as partial_success."
                            )
        return sorted(
            artifact_evidence.values(),
            key=lambda item: (item.evidence_record_id, item.artifact_sha256),
        )

    @staticmethod
    def _validate_structured_evidence(
        cause: FailureCause, evidence: RunRecordModel, request: FailureAttributionRequest
    ) -> None:
        try:
            payload = json.loads(evidence.payload_json)
        except json.JSONDecodeError as exc:
            raise FailureAttributionError(
                f"Evidence RunRecord '{evidence.record_id}' is not valid JSON."
            ) from exc
        if not isinstance(payload, dict):
            raise FailureAttributionError(
                f"Evidence RunRecord '{evidence.record_id}' is not a structured object."
            )
        if cause.category is FailureCauseCategory.RETRIEVAL:
            source_id = payload.get("source_id")
            started_at = _parse_utc_timestamp(payload.get("started_at"))
            finished_at = _parse_utc_timestamp(payload.get("finished_at"))
            valid_failure = (
                evidence.record_kind == "retrieval_failure"
                and payload.get("outcome") == "failed"
                and payload.get("result_class") in {"retryable", "failed", "rejected"}
                and isinstance(payload.get("attempt_id"), str)
                and bool(payload["attempt_id"].strip())
                and type(payload.get("attempt_no")) is int
                and payload["attempt_no"] >= 1
                and isinstance(source_id, str)
                and bool(source_id.strip())
                and isinstance(payload.get("error_code"), str)
                and bool(payload["error_code"].strip())
                and started_at is not None
                and finished_at is not None
                and started_at <= finished_at
            )
            if evidence.record_kind == "retrieval_failure" and not valid_failure:
                raise FailureAttributionError(
                    f"Evidence RunRecord '{evidence.record_id}' does not describe a retrieval failure."
                )
            valid_recovery = (
                evidence.record_kind == "retrieval_recovery"
                and payload.get("outcome") == "recovered"
                and payload.get("result_class") in {"success", "no_change"}
                and isinstance(payload.get("attempt_id"), str)
                and bool(payload["attempt_id"].strip())
                and type(payload.get("attempt_no")) is int
                and payload["attempt_no"] >= 1
                and isinstance(source_id, str)
                and bool(source_id.strip())
                and isinstance(payload.get("recovered_from_record_id"), str)
                and bool(payload["recovered_from_record_id"].strip())
                and started_at is not None
                and finished_at is not None
                and started_at <= finished_at
            )
            if evidence.record_kind == "retrieval_recovery" and not valid_recovery:
                raise FailureAttributionError(
                    f"Evidence RunRecord '{evidence.record_id}' does not describe retrieval recovery."
                )
        elif cause.category is FailureCauseCategory.CONTRACT:
            issues = payload.get("issues")
            valid_issues = isinstance(issues, list) and any(
                isinstance(issue, dict)
                and isinstance(issue.get("field"), str)
                and bool(issue["field"].strip())
                and isinstance(issue.get("code"), str)
                and bool(issue["code"].strip())
                and isinstance(issue.get("message"), str)
                and bool(issue["message"].strip())
                for issue in issues
            )
            if not (
                payload.get("outcome") == "failed"
                and payload.get("validation") == "research_contract"
                and request.contract_id is not None
                and payload.get("contract_id") == request.contract_id
                and payload.get("contract_version") == request.contract_version
                and valid_issues
            ):
                raise FailureAttributionError(
                    f"Evidence RunRecord '{evidence.record_id}' does not describe a failed Contract validation."
                )
        elif cause.category is FailureCauseCategory.EXECUTOR:
            if not (
                payload.get("outcome") == "failed"
                and isinstance(payload.get("exception_type"), str)
                and bool(payload["exception_type"].strip())
                and isinstance(payload.get("error"), str)
                and bool(payload["error"].strip())
            ):
                raise FailureAttributionError(
                    f"Evidence RunRecord '{evidence.record_id}' does not describe an executor failure."
                )
        elif cause.category is FailureCauseCategory.QA:
            verdict = payload.get("overall_verdict", payload.get("verdict"))
            checks = payload.get("checks")
            has_failure_check = isinstance(checks, list) and any(
                isinstance(check, dict)
                and check.get("verdict") == "FAIL"
                and isinstance(check.get("rule_id"), str)
                and bool(check["rule_id"].strip())
                and isinstance(check.get("reason"), str)
                and bool(check["reason"].strip())
                for check in checks
            )
            if verdict not in {"FAIL", "REJECTED"} or not has_failure_check:
                raise FailureAttributionError(
                    f"QA evidence RunRecord '{evidence.record_id}' does not contain a rejecting verdict."
                )
        elif cause.category is FailureCauseCategory.STATE:
            expected_version = payload.get("expected_state_version")
            actual_version = payload.get("actual_state_version")
            if not (
                payload.get("outcome") == "conflict"
                and payload.get("reason_code")
                in {"base_state_version_mismatch", "state_version_cas_failed"}
                and type(expected_version) is int
                and type(actual_version) is int
                and expected_version != actual_version
            ):
                raise FailureAttributionError(
                    f"Evidence RunRecord '{evidence.record_id}' does not describe a State conflict."
                )
        elif cause.category is FailureCauseCategory.POLICY:
            if not (
                payload.get("decision") == "rejected"
                and isinstance(payload.get("policy_id"), str)
                and payload.get("policy_id") == request.policy_id
                and isinstance(payload.get("policy_version"), str)
                and payload.get("policy_version") == request.policy_version
                and isinstance(payload.get("rule_id"), str)
                and bool(payload["rule_id"].strip())
                and isinstance(payload.get("reason"), str)
                and bool(payload["reason"].strip())
            ):
                raise FailureAttributionError(
                    f"Evidence RunRecord '{evidence.record_id}' does not describe a Policy rejection."
                )

    def _records_for_failure(
        self, session: Session, failure_id: str
    ) -> list[FailureAttributionRecord]:
        rows = session.execute(
            select(RunRecordModel).where(RunRecordModel.record_kind == FAILURE_RECORD_KIND)
        ).scalars()
        return [
            record
            for row in rows
            if (record := self._record_from_row(row)).failure_id == failure_id
        ]

    def _records_for_run(self, session: Session, run_id: str) -> list[FailureAttributionRecord]:
        rows = session.execute(
            select(RunRecordModel).where(
                RunRecordModel.run_id == run_id,
                RunRecordModel.record_kind == FAILURE_RECORD_KIND,
            )
        ).scalars()
        return [self._record_from_row(row) for row in rows]

    @staticmethod
    def _record_from_row(row: RunRecordModel) -> FailureAttributionRecord:
        try:
            record = FailureAttributionRecord.model_validate_json(row.payload_json)
        except Exception as exc:
            raise FailureAttributionError(
                f"Stored failure attribution '{row.record_id}' is invalid: {exc}"
            ) from exc
        if record.record_id != row.record_id or record.run_id != row.run_id:
            raise FailureAttributionError(
                f"Stored failure attribution '{row.record_id}' has mismatched RunRecord identity."
            )
        return record

    @staticmethod
    def _request_hash(request: FailureAttributionRequest) -> str:
        payload = request.model_dump(mode="json", exclude={"classification_change_reason"})
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @staticmethod
    def _has_category(record: FailureAttributionRecord, category: FailureCategory) -> bool:
        if category is FailureCategory.UNATTRIBUTED:
            return record.primary_cause is None
        causes = [cause for cause in [record.primary_cause, *record.contributing_causes] if cause]
        return any(cause.category.value == category.value for cause in causes)

    @staticmethod
    def _summary(
        current_records: Iterable[FailureAttributionRecord],
        history: list[FailureAttributionRecord],
    ) -> FailureAttributionSummary:
        current = list(current_records)
        primary_counts = Counter(
            record.primary_cause.category.value
            if record.primary_cause is not None
            else FailureCategory.UNATTRIBUTED.value
            for record in current
        )
        contributing_counts = Counter(
            cause.category.value for record in current for cause in record.contributing_causes
        )
        taxonomy_counts = Counter(record.taxonomy_version for record in current)
        denominator = len(current)
        unattributed_count = primary_counts[FailureCategory.UNATTRIBUTED.value]
        return FailureAttributionSummary(
            denominator=denominator,
            classified_count=denominator - unattributed_count,
            unattributed_count=unattributed_count,
            primary_category_counts={
                category.value: primary_counts[category.value] for category in FailureCategory
            },
            contributing_category_counts={
                category.value: contributing_counts[category.value] for category in FailureCategory
            },
            taxonomy_version_counts=dict(sorted(taxonomy_counts.items())),
            revision_count=len(history),
        )
