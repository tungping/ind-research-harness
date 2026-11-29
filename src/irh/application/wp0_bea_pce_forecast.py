"""Dedicated one-shot execution seam for the prospective WP0 BEA PCE sample.

This module deliberately does not call the provider while the versioned PCE package is
blocked.  Once the package is independently released, ``WP0BEAPCEForecastService`` is
the only public application interface for the PCE attempt.  The implementation reuses
generic Run, executor, artifact, and Forecast Ledger adapters, but it does not route
through the FOMC module or inherit its constants.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

from filelock import FileLock, Timeout
from pydantic import ValidationError
from sqlalchemy import func, select

from irh.application import policy_version
from irh.application.forecast_ledger import ForecastLedger, ForecastMutationResult
from irh.application.planner import ContractPlanner
from irh.application.runner import ControlledRunner
from irh.application.state_authority import StateAuthority
from irh.application.workspace import load_workspace_config
from irh.application.wp0_bea_pce_frozen_contract import (
    verify_frozen_wp0_bea_pce_contracts,
)
from irh.contracts.canonical import (
    CanonicalLink,
    CanonicalRevision,
    EvidencePayload,
    LinkRelation,
    ObjectKind,
    SnapshotPayload,
    SourcePayload,
    ValidityStatus,
)
from irh.contracts.diff import CommitDisposition, CreateRevisionOp, DiffOperation, StateDiff
from irh.contracts.forecast import (
    ForecastBasisReference,
    ForecastDirection,
    ForecastEventKind,
    ForecastLedgerData,
    ForecastRecordRequest,
    ForecastStatus,
    ForecastTerms,
)
from irh.contracts.research import BudgetRequirements, QuestionType, ResearchDepth
from irh.contracts.result import Completeness, ExecutionUsage, ResultPackage
from irh.contracts.v04_wp0_bea_pce_forecast import WP0BEAPCEForecastResponse
from irh.contracts.v04_wp0_bea_pce_preflight import (
    PCEArtifactReference,
    WP0BEAClineCatalogEvidence,
    WP0BEAPCECallAuthorization,
    WP0BEAPCECallTimeReview,
    WP0BEAPCEInputArchiveManifest,
    WP0BEAPCEOneShotReceipt,
)
from irh.domain.common import IdFactory, TemporalPrecision, TemporalValue
from irh.infrastructure.artifacts.store import ArtifactStore
from irh.infrastructure.executors.call_ledger import (
    get_real_call_ledger,
    is_real_execution_opted_in,
)
from irh.infrastructure.executors.json_protocol import parse_cline_json_output
from irh.infrastructure.executors.subscribed import (
    SubscribedAgentExecutor,
    SubscribedExecutorError,
)
from irh.infrastructure.persistence.database import create_sqlite_engine, get_session_factory
from irh.infrastructure.persistence.models import (
    ArtifactModel,
    BudgetLedgerModel,
    CanonicalRevisionModel,
    CommitModel,
    CommitOutcomeModel,
    ContractModel,
    ObservationModel,
    ReportBuildModel,
    RunModel,
    RunRecordModel,
    SourceModel,
    SourceSnapshotModel,
)
from irh.ports.clock import Clock, SystemClock

_SAMPLE_ID = "wp0-np-bea-pce-2026-08-mom-01"
_EVENT_GROUP_ID = "us-bea-pce-2026-08-price-index-release"
_QUESTION = (
    "In BEA's first release of Personal Income and Outlays for August 2026, is the "
    "seasonally adjusted PCE price-index percent change from the preceding month greater "
    "than 0.0%?"
)
_CUTOFF = datetime.fromisoformat("2026-09-29T23:59:59+08:00")
_PUBLICATION = datetime.fromisoformat("2026-09-30T20:30:00+08:00")
_COMPLETION_DEADLINE = datetime.fromisoformat("2026-09-30T19:30:00+08:00")
_RESOLUTION_DEADLINE = datetime.fromisoformat("2026-10-01T11:59:59+08:00")
_POLICY_ID = "mvp-0.4-wp0-nonproduction-eval"
_POLICY_VERSION = "1.1"
_PROVIDER = "cline"
_MODEL = "cline-free/deepseek-v4.1-flash"
_EXECUTION_REFERENCE = (
    "docs/verification/contracts/v0.4/MVP-0.4-WP0-nonproduction-bea-pce-execution-v2.json"
)
_PCE_PREFLIGHT_FRESHNESS = timedelta(minutes=5)

_ALLOWED_SOURCES: tuple[tuple[str, str], ...] = (
    ("E1", "https://www.bea.gov/news/2026/personal-income-and-outlays-july-2026"),
    ("E2", "https://www.bls.gov/news.release/archives/ppi_09102026.htm"),
    ("E3", "https://www.bls.gov/news.release/archives/cpi_09112026.htm"),
)
_PUBLISHERS = {
    "E1": "Bureau of Economic Analysis",
    "E2": "U.S. Bureau of Labor Statistics",
    "E3": "U.S. Bureau of Labor Statistics",
}


class WP0BEAPCEForecastBlocked(ValueError):
    """A PCE one-shot precondition failed before a provider process was started."""

    def __init__(self, blocker: str, message: str, *, run_id: str | None = None) -> None:
        super().__init__(message)
        self.blocker = blocker
        self.run_id = run_id


@dataclass(frozen=True)
class _ArchivedInput:
    evidence_id: str
    source_url: str
    raw: bytes
    headers: bytes
    excerpt: bytes
    sha256: str
    retrieved_at: datetime


@dataclass(frozen=True)
class _AttemptEvidenceSeal:
    status: str
    forecast_recorded: bool
    sealed_at: datetime | None


class _FixedClock:
    """Keep all local records for one attempt on the supplied instant."""

    def __init__(self, value: datetime) -> None:
        self.value = value

    def now(self) -> datetime:
        return self.value

    def now_iso(self) -> str:
        return self.value.isoformat()


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _strict_json_object(text: str) -> dict[str, Any]:
    """Parse exactly one JSON object without repairing duplicates or constants."""

    def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate JSON key: {key}")
            result[key] = value
        return result

    def reject_non_json_constant(value: str) -> None:
        raise ValueError(f"invalid JSON constant: {value}")

    parsed = json.loads(
        text,
        parse_float=Decimal,
        parse_int=Decimal,
        parse_constant=reject_non_json_constant,
        object_pairs_hook=unique_object,
    )
    if not isinstance(parsed, dict):
        raise ValueError("model response must be a single JSON object")
    return parsed


def _read_bundle_artifact(
    bundle_root: Path,
    reference: PCEArtifactReference,
    label: str,
) -> bytes:
    relative = Path(reference.path)
    if relative.is_absolute() or ".." in relative.parts or "\\" in reference.path:
        raise ValueError(f"PCE {label} path must stay inside its receipt bundle")
    path = bundle_root / relative
    resolved = path.resolve(strict=True)
    if path.is_symlink() or not resolved.is_relative_to(bundle_root) or not resolved.is_file():
        raise ValueError(f"PCE {label} must be a regular bundle file")
    raw = resolved.read_bytes()
    if _sha256(raw) != reference.sha256:
        raise ValueError(f"PCE {label} SHA-256 does not match its receipt")
    return raw


def _validate_pce_preflight_bindings(
    receipt: WP0BEAPCEOneShotReceipt,
    auth: WP0BEAPCECallAuthorization,
    review: WP0BEAPCECallTimeReview,
    catalog: WP0BEAClineCatalogEvidence,
    *,
    now: datetime,
) -> None:
    """Check every cross-artifact binding and freshness condition before activation/use."""

    receipt_binding_hashes = {
        "execution_contract_sha256": receipt.execution_contract_sha256,
        "evaluation_contract_sha256": receipt.evaluation_contract_sha256,
        "cohort_manifest_sha256": receipt.cohort_manifest_sha256,
        "threshold_evidence_sha256": receipt.threshold_evidence_sha256,
        "pre_result_attestation_sha256": receipt.pre_result_attestation_sha256,
        "candidate_freeze_sha256": receipt.candidate_freeze_sha256,
        "owner_decision_sha256": receipt.owner_decision_sha256,
        "input_archive_manifest_sha256": receipt.input_archive_manifest.sha256,
        "implementation_bundle_sha256": receipt.implementation_bundle_sha256,
        "workspace_identity_sha256": receipt.workspace_identity_sha256,
        "call_time_review_sha256": receipt.call_time_review.sha256,
        "cline_catalog_sha256": receipt.cline_catalog.sha256,
    }
    if any(getattr(auth, field) != expected for field, expected in receipt_binding_hashes.items()):
        raise ValueError("PCE owner call authorization is not bound to every receipt package hash")
    if (
        auth.provider != receipt.provider
        or auth.model_id != receipt.model_id
        or auth.maximum_irh_to_cline_cli_processes != receipt.maximum_irh_to_cline_cli_processes
        or auth.irh_retry_or_fallback != receipt.irh_retry_or_fallback
        or auth.decision != "AUTHORIZE_ONE_PROCESS"
    ):
        raise ValueError("PCE owner call authorization does not bind the receipt call boundary")
    if (
        review.execution_contract_sha256 != receipt.execution_contract_sha256
        or review.evaluation_contract_sha256 != receipt.evaluation_contract_sha256
        or not review.schedule_unchanged
        or not review.outcome_unpublished
    ):
        raise ValueError("PCE call-time review does not prove the required unpublished schedule")
    if catalog.model_id != _MODEL or catalog.listed_as_free is not True:
        raise ValueError("PCE Cline catalog evidence does not bind the exact free model")
    for timestamp, label in (
        (auth.authorized_at, "owner call authorization"),
        (review.reviewed_at, "call-time review"),
        (catalog.retrieved_at, "Cline catalog"),
    ):
        if timestamp > now:
            raise ValueError(f"PCE {label} is dated in the future")
        if now - timestamp > _PCE_PREFLIGHT_FRESHNESS:
            raise ValueError(f"PCE {label} is stale for the one-shot attempt")
        if timestamp > receipt.issued_at:
            raise ValueError(f"PCE {label} was captured after the receipt was issued")
    if receipt.expires_at > auth.expires_at:
        raise ValueError("PCE receipt expiry exceeds the owner authorization expiry")


def _validate_pce_preflight_receipt(
    receipt_path: Path,
    workspace_path: Path,
    *,
    now: datetime,
) -> tuple[WP0BEAPCEOneShotReceipt, str, dict[str, _ArchivedInput], dict[str, Any]]:
    """Validate the PCE receipt and return only hash-verified prompt inputs.

    This is an internal seam of the PCE implementation. It is intentionally separate
    from the FOMC preflight validator because the source set, dates, receipt schema, and
    policy package are different.
    """

    if receipt_path.is_symlink():
        raise ValueError("PCE preflight receipt must not be a symlink")
    try:
        resolved = receipt_path.expanduser().resolve(strict=True)
        receipt_raw = resolved.read_bytes()
        receipt = WP0BEAPCEOneShotReceipt.model_validate_json(receipt_raw)
    except (OSError, ValidationError) as exc:
        raise ValueError(f"PCE preflight receipt is unreadable or invalid: {exc}") from exc

    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("PCE forecast clock must be timezone-aware")
    if now < _CUTOFF or now >= _COMPLETION_DEADLINE:
        raise ValueError("PCE receipt can only be used between cutoff and completion deadline")
    config = load_workspace_config(workspace_path)
    if str(receipt.workspace_id) != config.workspace_id:
        raise ValueError("PCE receipt workspace ID does not match the selected workspace")
    if receipt.provider != _PROVIDER or receipt.model_id != _MODEL:
        raise ValueError("PCE receipt provider/model does not match the frozen candidate")
    if receipt.maximum_irh_to_cline_cli_processes != 1 or receipt.irh_retry_or_fallback:
        raise ValueError("PCE receipt must allow exactly one IRH CLI process and no retry/fallback")
    if receipt.issued_at > now or receipt.expires_at <= now:
        raise ValueError("PCE receipt is outside its validity window")

    repository_root = Path(__file__).resolve().parents[3]
    execution_path = repository_root / _EXECUTION_REFERENCE
    execution_raw = execution_path.read_bytes()
    execution = json.loads(execution_raw)
    binding = execution["evaluation_binding"]
    expected_hashes = {
        "execution_contract_sha256": _sha256(execution_raw),
        "evaluation_contract_sha256": binding["evaluation_contract_sha256"],
        "cohort_manifest_sha256": binding["cohort_manifest_sha256"],
        "threshold_evidence_sha256": binding["threshold_evidence_sha256"],
        "candidate_freeze_sha256": execution["candidate_freeze"]["raw_sha256"],
        "owner_decision_sha256": execution["owner_decision_record"]["raw_sha256"],
        "workspace_identity_sha256": binding["workspace_identity_sha256"],
        "implementation_bundle_sha256": binding["implementation_bundle_sha256"],
    }
    for field, expected in expected_hashes.items():
        if expected is None or getattr(receipt, field) != expected:
            raise ValueError(f"PCE receipt does not bind the current {field} package")
    if receipt.pre_result_attestation_sha256 != binding["pre_result_attestation_sha256"]:
        raise ValueError("PCE receipt does not bind the current pre-result attestation")
    if receipt.policy_id != _POLICY_ID or receipt.policy_version != _POLICY_VERSION:
        raise ValueError("PCE receipt Policy identity is not the frozen 1.1 package")
    if receipt.policy_payload_sha256 != execution["policy"]["payload_sha256"]:
        raise ValueError("PCE receipt Policy payload is not the frozen package")

    bundle_root = resolved.parent.resolve(strict=True)
    manifest_raw = _read_bundle_artifact(
        bundle_root, receipt.input_archive_manifest, "input archive"
    )
    manifest = WP0BEAPCEInputArchiveManifest.model_validate_json(manifest_raw)
    archived: dict[str, _ArchivedInput] = {}
    for item in manifest.items:
        raw = _read_bundle_artifact(bundle_root, item.raw_source, f"{item.evidence_id} raw source")
        headers = _read_bundle_artifact(
            bundle_root, item.response_headers, f"{item.evidence_id} response headers"
        )
        excerpt = _read_bundle_artifact(bundle_root, item.excerpt, f"{item.evidence_id} excerpt")
        if not excerpt.strip():
            raise ValueError(f"PCE {item.evidence_id} excerpt is empty")
        archived[item.evidence_id] = _ArchivedInput(
            evidence_id=item.evidence_id,
            source_url=item.source_url,
            raw=raw,
            headers=headers,
            excerpt=excerpt,
            sha256=item.raw_source.sha256,
            retrieved_at=item.retrieved_at,
        )

    auth = WP0BEAPCECallAuthorization.model_validate_json(
        _read_bundle_artifact(bundle_root, receipt.call_authorization, "call authorization")
    )
    review = WP0BEAPCECallTimeReview.model_validate_json(
        _read_bundle_artifact(bundle_root, receipt.call_time_review, "call-time review")
    )
    _read_bundle_artifact(bundle_root, review.schedule_source, "call-time schedule source")
    _read_bundle_artifact(bundle_root, review.outcome_source, "call-time outcome source")

    catalog = WP0BEAClineCatalogEvidence.model_validate_json(
        _read_bundle_artifact(bundle_root, receipt.cline_catalog, "Cline catalog evidence")
    )
    catalog_raw = _read_bundle_artifact(bundle_root, catalog.artifact, "Cline catalog")
    catalog_json = json.loads(catalog_raw)
    free_items = catalog_json.get("free") if isinstance(catalog_json, dict) else None
    free_ids = [
        item if isinstance(item, str) else item.get("id")
        for item in free_items or []
        if isinstance(item, str) or isinstance(item, dict)
    ]
    if catalog.model_id != _MODEL or catalog.listed_as_free is not True or _MODEL not in free_ids:
        raise ValueError("PCE Cline catalog evidence does not list the exact free model")
    _validate_pce_preflight_bindings(receipt, auth, review, catalog, now=now)

    return receipt, _sha256(receipt_raw), archived, execution


def _validate_pce_activation_marker(
    workspace_path: Path,
    receipt: WP0BEAPCEOneShotReceipt,
    receipt_hash: str,
    *,
    now: datetime,
) -> None:
    """Require the exact one-use marker written by Policy 1.1 activation."""

    marker_directory = workspace_path / "config" / ".wp0-bea-pce-preflight-receipts"
    if marker_directory.is_symlink() or not marker_directory.is_dir():
        raise ValueError("PCE Policy activation marker directory is missing or unsafe")
    marker_path = marker_directory / f"{receipt.receipt_id}.json"
    if marker_path.is_symlink() or not marker_path.is_file():
        raise ValueError("PCE Policy activation did not persist the one-use receipt marker")
    try:
        marker = json.loads(marker_path.read_text(encoding="utf-8"))
        consumed_at = datetime.fromisoformat(marker["consumed_at"])
    except (
        OSError,
        UnicodeDecodeError,
        json.JSONDecodeError,
        KeyError,
        TypeError,
        ValueError,
    ) as exc:
        raise ValueError("PCE Policy activation marker is invalid") from exc
    if set(marker) != {"receipt_id", "receipt_sha256", "policy_payload_sha256", "consumed_at"}:
        raise ValueError("PCE Policy activation marker has unexpected fields")
    if (
        marker["receipt_id"] != str(receipt.receipt_id)
        or marker["receipt_sha256"] != receipt_hash
        or marker["policy_payload_sha256"] != receipt.policy_payload_sha256
    ):
        raise ValueError("PCE Policy activation marker is not bound to the receipt bytes")
    if consumed_at.tzinfo is None or consumed_at.utcoffset() is None:
        raise ValueError("PCE Policy activation marker timestamp must be timezone-aware")
    if consumed_at < receipt.issued_at or consumed_at > now:
        raise ValueError("PCE Policy activation marker timestamp is outside the receipt window")
    if now >= receipt.expires_at or now - consumed_at > _PCE_PREFLIGHT_FRESHNESS:
        raise ValueError("PCE Policy activation marker is outside the one-shot use window")


def _build_pce_forecast_terms(probability: Decimal) -> ForecastTerms:
    """Build pre-outcome terms without mislabeling an input as the future outcome source."""

    return ForecastTerms(
        variable="Whether the first BEA August 2026 seasonally adjusted PCE price-index change is above 0.0%",
        unit="binary event probability",
        direction=ForecastDirection.EVENT_OCCURS,
        probability=probability,
        horizon_start=_PUBLICATION,
        horizon_end=_RESOLUTION_DEADLINE,
        resolution_source="BEA Personal Income and Outlays, August 2026 first release",
        resolution_source_ids=[],
        resolution_rule=(
            "YES only if the first official BEA release reports a seasonally adjusted "
            "PCE price-index month-over-month change strictly above 0.0%; NO for 0.0% "
            "or below; UNRESOLVED for a missing, ambiguous, conflicting, delayed, or "
            "cancelled result."
        ),
        invalidation_conditions=[
            "The scheduled BEA release is cancelled or rescheduled without a versioned amendment.",
            "The first official release has no unambiguous PCE price-index month-over-month value.",
            "No applicable official result is published by the resolution deadline.",
        ],
        as_of_cutoff=_CUTOFF,
    )


def _ensure_pce_before_completion_deadline(now: datetime, *, stage: str) -> None:
    """Fail closed when a stage cannot finish within the frozen completion window."""

    if now.tzinfo is None or now.utcoffset() is None:
        raise WP0BEAPCEForecastBlocked(
            "BLOCKED_CLOCK_INVALID", "The PCE forecast clock must be timezone-aware."
        )
    if now >= _COMPLETION_DEADLINE:
        raise WP0BEAPCEForecastBlocked(
            "BLOCKED_FORECAST_DEADLINE_PASSED",
            f"The frozen PCE completion deadline has passed before {stage}; no prospective "
            "completion may be accepted.",
        )


def _validate_pce_forecast_commit_outcome(
    forecast_result: ForecastMutationResult,
    *,
    expected_forecast_id: str,
) -> None:
    """Require a committed mutation before calling a forecast recorded."""

    if forecast_result.forecast_id != expected_forecast_id:
        raise ValueError(
            "Forecast Ledger returned a different forecast ID than the frozen request."
        )
    outcome = forecast_result.outcome
    if outcome.disposition != CommitDisposition.COMMITTED:
        raise ValueError(
            f"Forecast Ledger did not commit the forecast: {outcome.disposition.value}."
        )
    if not outcome.commit_id:
        raise ValueError("Forecast Ledger committed without a persistent commit ID.")


def _validate_pce_forecast_ledger_lineage(
    workspace_path: Path,
    forecast_result: ForecastMutationResult,
    request: ForecastRecordRequest,
    *,
    run_id: str,
) -> None:
    """Verify the committed revision, commit row, outcome, run, policy, and idempotency."""

    _validate_pce_forecast_commit_outcome(
        forecast_result,
        expected_forecast_id=request.forecast_id or forecast_result.forecast_id,
    )
    outcome = forecast_result.outcome
    engine = create_sqlite_engine(workspace_path / "state.sqlite3")
    try:
        session_factory = get_session_factory(engine)
        with session_factory() as session:
            persisted_outcome = session.get(CommitOutcomeModel, request.idempotency_key)
            if persisted_outcome is None:
                raise ValueError("Forecast Ledger commit outcome is not persisted.")
            if (
                persisted_outcome.disposition != CommitDisposition.COMMITTED.value
                or persisted_outcome.commit_id != outcome.commit_id
            ):
                raise ValueError("Persisted Forecast Ledger outcome is not the committed result.")
            commit = session.get(CommitModel, outcome.commit_id)
            if commit is None:
                raise ValueError("Forecast Ledger commit row is missing.")
            if commit.run_id != run_id or commit.policy_id != request.policy_id:
                raise ValueError("Forecast Ledger commit is not bound to the requested run/policy.")
            if (
                outcome.resulting_state_version is not None
                and commit.state_version != outcome.resulting_state_version
            ):
                raise ValueError("Forecast Ledger commit state version does not match its outcome.")
            revision = session.get(
                CanonicalRevisionModel,
                (forecast_result.forecast_id, 1),
            )
            if revision is None:
                raise ValueError("Forecast Ledger canonical forecast revision is missing.")
            if revision.kind != ObjectKind.CLAIM.value or revision.commit_id != outcome.commit_id:
                raise ValueError("Forecast Ledger canonical revision is not bound to the commit.")
            payload = json.loads(revision.payload_json)
            forecast_data = ForecastLedgerData.model_validate(payload.get("forecast_ledger"))
            if (
                forecast_data.research_run_id != run_id
                or forecast_data.policy_id != request.policy_id
                or forecast_data.policy_version != request.policy_version
                or forecast_data.idempotency_key != request.idempotency_key
                or forecast_data.status != ForecastStatus.OPEN
                or forecast_data.event_kind != ForecastEventKind.RECORDED
            ):
                raise ValueError(
                    "Forecast Ledger forecast data is not bound to the committed request."
                )
    finally:
        engine.dispose()


def validate_pce_preflight_receipt_for_activation(
    receipt_path: Path,
    workspace_path: Path,
    *,
    now: datetime,
) -> tuple[WP0BEAPCEOneShotReceipt, str]:
    """Validate a PCE receipt before Policy 1.1 activation, without mutating state."""

    receipt, receipt_hash, _inputs, _execution = _validate_pce_preflight_receipt(
        receipt_path, workspace_path, now=now
    )
    return receipt, receipt_hash


def _ensure_clean_pce_workspace(workspace_path: Path) -> None:
    ledger = get_real_call_ledger(workspace_path=workspace_path)
    if ledger.max_calls != 1 or ledger.calls_count != 0:
        raise WP0BEAPCEForecastBlocked(
            "BLOCKED_ONE_SHOT_ALREADY_USED",
            "The PCE one-shot requires an empty max-one call ledger.",
        )
    engine = create_sqlite_engine(workspace_path / "state.sqlite3")
    try:
        with engine.connect() as connection:
            for table, label in (
                (RunModel, "runs"),
                (RunRecordModel, "run records"),
                (ReportBuildModel, "reports"),
                (BudgetLedgerModel, "budget records"),
                (CanonicalRevisionModel, "canonical revisions"),
                (CommitModel, "state commits"),
                (ContractModel, "research contracts"),
                (SourceModel, "sources"),
                (SourceSnapshotModel, "source snapshots"),
                (ObservationModel, "observations"),
                (ArtifactModel, "artifacts"),
            ):
                count = connection.scalar(select(func.count()).select_from(table))
                if count != 0:
                    raise WP0BEAPCEForecastBlocked(
                        "BLOCKED_WORKSPACE_NOT_EMPTY",
                        f"The PCE one-shot workspace already contains {label}.",
                    )
    finally:
        engine.dispose()


def build_wp0_bea_pce_prompt(inputs: dict[str, _ArchivedInput]) -> str:
    """Build the text-only prompt from only the three verified input excerpts."""

    sections: list[str] = []
    for evidence_id, source_url in _ALLOWED_SOURCES:
        item = inputs.get(evidence_id)
        if item is None or item.source_url != source_url:
            raise ValueError(f"PCE prompt input {evidence_id} is missing or has the wrong URL")
        sections.append(
            f"[{evidence_id}] source={source_url}\n"
            f"retrieved_at={item.retrieved_at.isoformat()}\n"
            f"raw_sha256={item.sha256}\n"
            f"{item.excerpt.decode('utf-8')}"
        )
    return (
        "You are producing one prospective probability forecast, not a factual assertion. "
        "Use only the three frozen official source excerpts below. Do not browse, use tools, "
        "read files, access the network, or introduce outside information. The August 2026 "
        "BEA result is not included in the evidence.\n\n"
        f"Frozen sample_id: {_SAMPLE_ID}\n"
        f"Frozen event_group_id: {_EVENT_GROUP_ID}\n"
        f"Question: {_QUESTION}\n"
        f"Input cutoff: {_CUTOFF.isoformat()}\n"
        "Return exactly one JSON object with exactly these keys: sample_id, event_group_id, "
        "probability_yes, rationale, supporting_evidence_ids, key_uncertainties. "
        "probability_yes must be a JSON number from 0 through 1. supporting_evidence_ids "
        "must be a non-empty unique subset of E1, E2, E3. No prose, markdown, code fences, "
        "comments, or additional keys.\n\n"
        "Frozen evidence:\n\n" + "\n\n".join(sections)
    )


def _store_pce_evidence(
    workspace_path: Path,
    run_id: str,
    now: datetime,
    inputs: dict[str, _ArchivedInput],
) -> tuple[dict[str, str], list[str], list[str]]:
    config = load_workspace_config(workspace_path)
    store = ArtifactStore(workspace_path)
    engine = create_sqlite_engine(workspace_path / "state.sqlite3")
    session_factory = get_session_factory(engine)
    operations: list[DiffOperation] = []
    evidence_ids: dict[str, str] = {}
    source_ids: list[str] = []
    artifact_hashes: list[str] = []
    try:
        with session_factory() as session:
            for evidence_id, source_url in _ALLOWED_SOURCES:
                item = inputs[evidence_id]
                raw_record = store.store(item.raw, media_type="text/html", clock=_FixedClock(now))
                excerpt_record = store.store(
                    item.excerpt, media_type="text/plain", clock=_FixedClock(now)
                )
                headers_record = store.store(
                    item.headers, media_type="message/http", clock=_FixedClock(now)
                )
                if store.retrieve(raw_record.sha256) != item.raw:
                    raise WP0BEAPCEForecastBlocked(
                        "BLOCKED_ARTIFACT_STORE_INTEGRITY",
                        f"Stored PCE raw input {evidence_id} did not retain its bytes.",
                        run_id=run_id,
                    )
                if store.retrieve(excerpt_record.sha256) != item.excerpt:
                    raise WP0BEAPCEForecastBlocked(
                        "BLOCKED_ARTIFACT_STORE_INTEGRITY",
                        f"Stored PCE excerpt {evidence_id} did not retain its bytes.",
                        run_id=run_id,
                    )
                for record in (raw_record, excerpt_record, headers_record):
                    if session.get(ArtifactModel, record.sha256) is None:
                        session.add(
                            ArtifactModel(
                                sha256=record.sha256,
                                relative_path=record.relative_path,
                                byte_size=record.byte_size,
                                media_type=record.media_type,
                                synthetic=False,
                                created_at=record.created_at,
                            )
                        )
                    artifact_hashes.append(record.sha256)

                source_id = IdFactory.make_id(
                    config.mode, seed=f"wp0-bea-pce-source:{_SAMPLE_ID}:{source_url}"
                )
                snapshot_id = IdFactory.make_id(
                    config.mode,
                    seed=f"wp0-bea-pce-snapshot:{_SAMPLE_ID}:{source_url}:{raw_record.sha256}",
                )
                evidence_id_value = f"{_SAMPLE_ID}-{evidence_id}"
                source_ids.append(source_id)
                evidence_ids[evidence_id] = evidence_id_value
                publication_temporal = TemporalValue(
                    raw_text="Not substituted from HTTP metadata",
                    normalized_value="unknown",
                    precision=TemporalPrecision.UNKNOWN,
                    basis="Publication date is not used as the retrieval cutoff binding.",
                )
                publisher = _PUBLISHERS[evidence_id]
                session.add(
                    SourceModel(
                        source_id=source_id,
                        canonical_locator=source_url,
                        publisher=publisher,
                        source_type="html",
                        identity_key=f"wp0-bea-pce:{source_url}",
                    )
                )
                session.add(
                    SourceSnapshotModel(
                        snapshot_id=snapshot_id,
                        source_id=source_id,
                        raw_hash=raw_record.sha256,
                        normalized_hash=excerpt_record.sha256,
                        published_at=publication_temporal.normalized_value,
                        event_time=None,
                        data_period=None,
                        acquired_at=item.retrieved_at.isoformat(),
                        available_at=item.retrieved_at.isoformat(),
                        provenance="frozen WP0 BEA PCE pre-cutoff source archive",
                        synthetic=False,
                    )
                )
                source_revision = CanonicalRevision(
                    object_id=source_id,
                    revision=1,
                    kind=ObjectKind.SOURCE,
                    topic_id=config.topic_id,
                    payload=SourcePayload(
                        canonical_locator=source_url,
                        publisher=publisher,
                        source_type="official government website",
                        identity_key=f"wp0-bea-pce:{source_url}",
                    ).model_dump(),
                    search_text=source_url,
                )
                snapshot_revision = CanonicalRevision(
                    object_id=snapshot_id,
                    revision=1,
                    kind=ObjectKind.SOURCE_SNAPSHOT,
                    topic_id=config.topic_id,
                    payload=SnapshotPayload(
                        source_id=source_id,
                        raw_artifact_hash=raw_record.sha256,
                        normalized_artifact_hash=excerpt_record.sha256,
                        published_at=publication_temporal,
                        provenance="frozen WP0 BEA PCE pre-cutoff source archive",
                        synthetic=False,
                    ).model_dump(),
                    search_text=source_url,
                )
                evidence_revision = CanonicalRevision(
                    object_id=evidence_id_value,
                    revision=1,
                    kind=ObjectKind.EVIDENCE,
                    topic_id=config.topic_id,
                    payload=EvidencePayload(
                        snapshot_id=snapshot_id,
                        locator=f"frozen excerpt; raw sha256={raw_record.sha256}",
                        extracted_text=item.excerpt.decode("utf-8"),
                    ).model_dump(),
                    search_text=item.excerpt.decode("utf-8"),
                )
                operations.extend(
                    (
                        CreateRevisionOp(revision=source_revision),
                        CreateRevisionOp(
                            revision=snapshot_revision,
                            links=[
                                CanonicalLink(
                                    owner_id=snapshot_id,
                                    owner_revision=1,
                                    target_id=source_id,
                                    target_revision=1,
                                    relation=LinkRelation.DEPENDS_ON,
                                    rationale="The snapshot belongs to this allowlisted official source.",
                                )
                            ],
                        ),
                        CreateRevisionOp(
                            revision=evidence_revision,
                            links=[
                                CanonicalLink(
                                    owner_id=evidence_id_value,
                                    owner_revision=1,
                                    target_id=snapshot_id,
                                    target_revision=1,
                                    relation=LinkRelation.DEPENDS_ON,
                                    rationale="The excerpt is derived from the exact archived snapshot.",
                                )
                            ],
                        ),
                    )
                )
            session.commit()
    finally:
        engine.dispose()

    authority = StateAuthority(workspace_path, clock=_FixedClock(now))
    try:
        outcome = authority.submit_diff(
            StateDiff(
                diff_id=IdFactory.make_id(config.mode, seed=f"wp0-bea-pce-source-diff:{run_id}"),
                topic_id=config.topic_id,
                base_state_version=authority.get_current_state_version(),
                policy_version=_POLICY_ID,
                idempotency_key=f"wp0-bea-pce-source-evidence:{run_id}",
                operations=operations,
                reason="Bind the PCE Research Run to its exact frozen official source archive.",
            ),
            run_id=run_id,
        )
    finally:
        authority.close()
    if outcome.disposition != CommitDisposition.COMMITTED:
        raise WP0BEAPCEForecastBlocked(
            "BLOCKED_INPUT_EVIDENCE_COMMIT",
            f"The frozen PCE source evidence was not committed: {outcome.disposition.value}.",
            run_id=run_id,
        )
    return evidence_ids, source_ids, sorted(set(artifact_hashes))


class _PCEOneShotResearchExecutor:
    requires_independent_review = True

    def __init__(self, agent: SubscribedAgentExecutor, prompt: str, *, clock: Clock) -> None:
        self.agent = agent
        self.prompt = prompt
        self.clock = clock
        self.raw_response: str | None = None

    def execute(self, contract: Any) -> ResultPackage:
        _ensure_pce_before_completion_deadline(self.clock.now(), stage="provider process spawn")
        self.raw_response = self.agent.invoke_text_once(
            self.prompt,
            run_id=contract.run_id,
            require_empty_cwd=True,
            require_text_only=True,
        )
        invocation = self.agent.last_invocation or {}
        return ResultPackage(
            contract_id=contract.contract_id,
            contract_hash=contract.compute_hash(),
            run_id=contract.run_id,
            executor_id=f"{_PROVIDER}:{_MODEL}",
            completeness=Completeness.PARTIAL,
            unmet_requirements=[
                "An independent review was intentionally not run by this one-shot."
            ],
            identified_gaps=[
                "This is one prospective DEVELOPMENT forecast, not a mature resolved sample."
            ],
            usage=ExecutionUsage(
                tokens_used=invocation.get("tokens_used"),
                cost_usd=None,
                external_calls=1,
            ),
            simulated=False,
            notes=self.raw_response,
        )


def _validate_pce_forecast_lifecycle_lineage(
    workspace_path: Path,
    forecast_id: str,
    outcome: Any,
    *,
    run_id: str,
    idempotency_key: str,
    expected_event_kind: ForecastEventKind,
    expected_status: ForecastStatus,
    expected_validity: ValidityStatus,
) -> int:
    """Require a late lifecycle fallback to have an immutable bound revision."""

    if outcome.disposition != CommitDisposition.COMMITTED or not outcome.commit_id:
        raise ValueError("Late PCE forecast lifecycle event was not committed.")
    engine = create_sqlite_engine(workspace_path / "state.sqlite3")
    try:
        session_factory = get_session_factory(engine)
        with session_factory() as session:
            persisted_outcome = session.get(CommitOutcomeModel, idempotency_key)
            if persisted_outcome is None or (
                persisted_outcome.disposition != CommitDisposition.COMMITTED.value
                or persisted_outcome.commit_id != outcome.commit_id
            ):
                raise ValueError("Late PCE forecast lifecycle outcome is not persisted.")
            commit = session.get(CommitModel, outcome.commit_id)
            if commit is None or commit.run_id != run_id or commit.policy_id != _POLICY_ID:
                raise ValueError("Late PCE forecast lifecycle commit is not bound to the PCE run.")
            revision = (
                session.execute(
                    select(CanonicalRevisionModel)
                    .where(CanonicalRevisionModel.object_id == forecast_id)
                    .order_by(CanonicalRevisionModel.revision.desc())
                )
                .scalars()
                .first()
            )
            if revision is None:
                raise ValueError("Late PCE forecast lifecycle revision is missing.")
            if (
                revision.kind != ObjectKind.CLAIM.value
                or revision.commit_id != outcome.commit_id
                or revision.validity != expected_validity.value
            ):
                raise ValueError("Late PCE forecast lifecycle revision is not fail-closed.")
            payload = json.loads(revision.payload_json)
            forecast_data = ForecastLedgerData.model_validate(payload.get("forecast_ledger"))
            if (
                forecast_data.research_run_id != run_id
                or forecast_data.policy_id != _POLICY_ID
                or forecast_data.policy_version != _POLICY_VERSION
                or forecast_data.status != expected_status
                or forecast_data.event_kind != expected_event_kind
                or forecast_data.idempotency_key != idempotency_key
            ):
                raise ValueError(
                    "Late PCE forecast lifecycle metadata is not bound to the attempt."
                )
            return revision.revision
    finally:
        engine.dispose()


def _validate_pce_forecast_void_lineage(
    workspace_path: Path,
    forecast_id: str,
    outcome: Any,
    *,
    run_id: str,
    idempotency_key: str,
) -> int:
    """Require a late committed forecast to have an immutable VOIDED revision."""

    return _validate_pce_forecast_lifecycle_lineage(
        workspace_path,
        forecast_id,
        outcome,
        run_id=run_id,
        idempotency_key=idempotency_key,
        expected_event_kind=ForecastEventKind.VOIDED,
        expected_status=ForecastStatus.VOIDED,
        expected_validity=ValidityStatus.RETRACTED,
    )


def _mark_pce_forecast_unresolved_after_void_failure(
    workspace_path: Path,
    forecast_id: str,
    *,
    run_id: str,
    clock: Clock,
    void_error: Exception,
) -> dict[str, object]:
    """Keep a failed late void explicitly unresolved and non-scoreable when possible."""

    idempotency_key = f"wp0-bea-pce-late-unresolved:{run_id}"
    reason = (
        "The late PCE forecast could not be voided; it is retained as an explicit unresolved "
        f"blocked lifecycle state and is not scoreable. Void error: {void_error}"
    )
    ledger = ForecastLedger(workspace_path, clock=clock)
    try:
        outcome = ledger.mark_unresolved(
            forecast_id,
            idempotency_key=idempotency_key,
            reason=reason,
        )
    finally:
        ledger.close()
    revision = _validate_pce_forecast_lifecycle_lineage(
        workspace_path,
        forecast_id,
        outcome,
        run_id=run_id,
        idempotency_key=idempotency_key,
        expected_event_kind=ForecastEventKind.MARKED_UNRESOLVED,
        expected_status=ForecastStatus.UNRESOLVED,
        expected_validity=ValidityStatus.ACTIVE,
    )
    return {
        "status": "UNRESOLVED_LATE_COMPLETION",
        "forecast_id": forecast_id,
        "unresolved_commit_id": outcome.commit_id,
        "unresolved_revision": revision,
        "unresolved_idempotency_key": idempotency_key,
        "void_error": str(void_error),
    }


def _void_pce_forecast_after_late_completion(
    workspace_path: Path,
    forecast_id: str,
    *,
    run_id: str,
    clock: Clock,
) -> dict[str, object]:
    """Append a VOIDED event, or an explicit UNRESOLVED fallback, after late completion."""

    idempotency_key = f"wp0-bea-pce-late-void:{run_id}"
    reason = (
        "The one-shot forecast was committed before the final evidence package was sealed "
        "within the frozen completion deadline; it is voided and ineligible."
    )
    ledger = ForecastLedger(workspace_path, clock=clock)
    void_error: Exception | None = None
    try:
        try:
            outcome = ledger.void(
                forecast_id,
                idempotency_key=idempotency_key,
                reason=reason,
            )
        except Exception as exc:
            void_error = exc
        if void_error is None and (
            outcome.disposition != CommitDisposition.COMMITTED or not outcome.commit_id
        ):
            void_error = ValueError("Late PCE forecast void returned a non-committed outcome.")
    finally:
        ledger.close()
    if void_error is not None:
        return _mark_pce_forecast_unresolved_after_void_failure(
            workspace_path,
            forecast_id,
            run_id=run_id,
            clock=clock,
            void_error=void_error,
        )
    revision = _validate_pce_forecast_void_lineage(
        workspace_path,
        forecast_id,
        outcome,
        run_id=run_id,
        idempotency_key=idempotency_key,
    )
    return {
        "status": "VOIDED_LATE_COMPLETION",
        "forecast_id": forecast_id,
        "void_commit_id": outcome.commit_id,
        "void_revision": revision,
        "void_idempotency_key": idempotency_key,
    }


def _write_exclusive(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def _replace_evidence_record(path: Path, data: bytes) -> None:
    """Atomically replace the current attempt's provisional final evidence record."""

    replacement = path.with_name(f".{path.name}.{uuid4().hex}.replacement")
    try:
        _write_exclusive(replacement, data)
        os.replace(replacement, path)
    finally:
        try:
            replacement.unlink()
        except FileNotFoundError:
            pass


def _write_evidence_invalidation_marker(
    evidence_dir: Path,
    *,
    run_id: str,
    reason: str,
    forecast_ineligibility: dict[str, object] | None,
) -> None:
    """Persist a non-success marker when the authoritative record cannot be corrected."""

    marker = {
        "schema_version": "mvp-0.4.wp0.bea-pce-one-shot-evidence-invalidation.v1",
        "status": "AUTHORITATIVE_EVIDENCE_INVALIDATED",
        "run_id": run_id,
        "forecast_recorded": False,
        "reason": reason,
        "forecast_ineligibility": forecast_ineligibility,
    }
    _write_exclusive(
        evidence_dir / "one-shot-evidence-invalidation.json",
        (json.dumps(marker, sort_keys=True, indent=2) + "\n").encode("utf-8"),
    )


def _overwrite_evidence_record(path: Path, data: bytes) -> None:
    """Fail-closed fallback for the current attempt when atomic replacement is unavailable."""

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def _clear_success_record_after_correction_failure(path: Path, data: bytes) -> None:
    """Replace only an already-successful current-attempt record with a blocked record."""

    try:
        current = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    if current.get("forecast_recorded") is not True:
        return
    # This path is a fresh, current-attempt evidence directory. Removing a record that
    # is known to be an unsealed success is fail-closed cleanup; historical packages are
    # never passed here.
    path.unlink()
    _write_exclusive(path, data)


def _persist_attempt_evidence(
    evidence_dir: Path,
    *,
    run_id: str,
    receipt_sha256: str,
    status: str,
    ledger_path: Path | None,
    raw_response: str | None = None,
    response: WP0BEAPCEForecastResponse | None = None,
    error: str | None = None,
    forecast_recorded: bool = False,
    clock: Clock | None = None,
    completion_deadline: datetime | None = None,
    forecast_ineligibility: dict[str, object] | None = None,
    on_late: Callable[[], dict[str, object]] | None = None,
) -> _AttemptEvidenceSeal:
    if forecast_recorded and clock is None:
        raise ValueError("A recorded forecast requires a clock for final evidence sealing")
    sealed_at = clock.now() if clock is not None else None
    effective_status = status
    effective_forecast_recorded = forecast_recorded
    effective_error = error
    effective_forecast_ineligibility = forecast_ineligibility
    if completion_deadline is not None:
        if sealed_at is None:
            raise ValueError("A completion deadline requires a clock for evidence sealing")
        if sealed_at.tzinfo is None or sealed_at.utcoffset() is None:
            raise ValueError("The evidence sealing clock must be timezone-aware")
    final_path = evidence_dir / "one-shot-evidence.json"

    def build_record(seal_time: datetime | None) -> dict[str, object]:
        record: dict[str, object] = {
            "schema_version": "mvp-0.4.wp0.bea-pce-one-shot-evidence.v1",
            "status": effective_status,
            "sample_id": _SAMPLE_ID,
            "event_group_id": _EVENT_GROUP_ID,
            "run_id": run_id,
            "forecast_id": _SAMPLE_ID if effective_forecast_recorded else None,
            "receipt_sha256": receipt_sha256,
            "provider": _PROVIDER,
            "model": _MODEL,
            "max_subprocess_attempts": 1,
            "reviewer_call": False,
            "fallback": False,
            "provider_internal_request_count": "UNKNOWN_AND_NOT_CONTROLLED_BY_THIS_IRH_ATTEMPT_LIMIT",
            "provider_cost_usd": "UNKNOWN",
            "forecast_recorded": effective_forecast_recorded,
            "sample_ready": False,
            "sample_status": "BLOCKED_WAITING_FOR_MATURE_LABELS",
            "error": effective_error,
        }
        if effective_forecast_ineligibility is not None:
            record["forecast_ineligibility"] = effective_forecast_ineligibility
        if seal_time is not None:
            record["sealed_at"] = seal_time.isoformat()
            if completion_deadline is not None:
                record["completion_deadline"] = completion_deadline.isoformat()
        return record

    def record_bytes(seal_time: datetime | None) -> bytes:
        return (json.dumps(build_record(seal_time), sort_keys=True, indent=2) + "\n").encode(
            "utf-8"
        )

    def provisional_record_bytes(seal_time: datetime | None) -> bytes:
        record = build_record(seal_time)
        record["status"] = "ATTEMPT_PENDING_FINAL_SEAL"
        record["forecast_id"] = None
        record["forecast_recorded"] = False
        record["forecast_ineligibility"] = {
            "status": "PENDING_FINAL_SEAL",
            "reason": "Final timing and canonical eligibility have not been established.",
        }
        return (json.dumps(record, sort_keys=True, indent=2) + "\n").encode("utf-8")

    def current_time() -> datetime | None:
        if clock is None:
            return None
        value = clock.now()
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("The evidence sealing clock must be timezone-aware")
        return value

    def mark_ineligible(trigger: str, failure: Exception | None = None) -> None:
        nonlocal effective_error, effective_forecast_ineligibility
        nonlocal effective_forecast_recorded, effective_status

        effective_forecast_recorded = False
        base_status = (
            "ATTEMPT_CONSUMED_EVIDENCE_SEAL_FAILED"
            if "evidence" in trigger and trigger.endswith("failure")
            else "ATTEMPT_CONSUMED_LATE_COMPLETION"
        )
        effective_status = base_status
        detail = f"The PCE evidence package was not sealed before the frozen deadline ({trigger})."
        if failure is not None:
            detail = f"{detail} {failure}"
        effective_error = f"{effective_error}; {detail}" if effective_error else detail
        if on_late is None:
            effective_forecast_ineligibility = {
                "status": "VOID_NOT_ATTEMPTED",
                "trigger": trigger,
                "error": "No late-forecast void callback was supplied.",
            }
            return
        try:
            result = on_late()
            if result.get("status") == "UNRESOLVED_LATE_COMPLETION":
                effective_status = f"{base_status}_UNRESOLVED"
            effective_forecast_ineligibility = {**result, "trigger": trigger}
        except Exception as exc:
            effective_status = f"{base_status}_VOID_FAILED"
            void_error = f"Late committed forecast could not be voided: {exc}"
            effective_error = f"{effective_error}; {void_error}"
            effective_forecast_ineligibility = {
                "status": "VOID_FAILED",
                "trigger": trigger,
                "error": str(exc),
            }

    def write_ineligible_record(seal_time: datetime | None) -> _AttemptEvidenceSeal:
        try:
            _replace_evidence_record(final_path, record_bytes(seal_time))
        except Exception as replace_exc:
            try:
                _overwrite_evidence_record(final_path, record_bytes(seal_time))
            except Exception as overwrite_exc:
                cleanup_error: Exception | None = None
                try:
                    _clear_success_record_after_correction_failure(
                        final_path, record_bytes(seal_time)
                    )
                except Exception as cleanup_exc:
                    cleanup_error = cleanup_exc
                marker_error: Exception | None = None
                try:
                    _write_evidence_invalidation_marker(
                        evidence_dir,
                        run_id=run_id,
                        reason=(
                            "The authoritative evidence record could not be corrected by "
                            f"atomic replacement ({replace_exc}) or fail-closed overwrite "
                            f"({overwrite_exc})."
                        ),
                        forecast_ineligibility=effective_forecast_ineligibility,
                    )
                except Exception as marker_exc:
                    marker_error = marker_exc
                failure_detail = (
                    f" The successful record could not be replaced with a blocked record: "
                    f"{cleanup_error}."
                    if cleanup_error is not None
                    else " The successful record was replaced with a blocked record."
                )
                marker_detail = (
                    f" The invalidation marker also failed: {marker_error}."
                    if marker_error is not None
                    else " An invalidation marker was persisted."
                )
                raise WP0BEAPCEForecastBlocked(
                    "BLOCKED_EVIDENCE_SEAL_FAILED",
                    "The late/ineligible evidence correction could not be persisted; "
                    f"the attempt remains blocked.{failure_detail}{marker_detail}",
                    run_id=run_id,
                ) from overwrite_exc
            return _AttemptEvidenceSeal(
                status=effective_status,
                forecast_recorded=False,
                sealed_at=seal_time,
            )
        return _AttemptEvidenceSeal(
            status=effective_status,
            forecast_recorded=False,
            sealed_at=seal_time,
        )

    def write_supporting_artifacts() -> None:
        supporting_artifacts: list[tuple[Path, bytes]] = []
        if raw_response is not None:
            supporting_artifacts.append(
                (evidence_dir / "provider-response.txt", raw_response.encode("utf-8"))
            )
        if response is not None:
            supporting_artifacts.append(
                (
                    evidence_dir / "forecast-response.json",
                    (
                        json.dumps(response.model_dump(mode="json"), sort_keys=True, indent=2)
                        + "\n"
                    ).encode("utf-8"),
                )
            )
        if ledger_path is not None and ledger_path.is_file():
            supporting_artifacts.append(
                (evidence_dir / "attempt-ledger.json", ledger_path.read_bytes())
            )
        for path, data in supporting_artifacts:
            _write_exclusive(path, data)

    try:
        if forecast_recorded:
            # Establish a non-success state before any post-commit package write. If a
            # raw/parsed/ledger copy fails after the Forecast Ledger commit, the late
            # callback below still gets a chance to remove or quarantine scoreability.
            _write_exclusive(final_path, provisional_record_bytes(sealed_at))
            write_supporting_artifacts()
        else:
            write_supporting_artifacts()
            _write_exclusive(final_path, record_bytes(sealed_at))
    except Exception as exc:
        if not forecast_recorded:
            raise
        mark_ineligible("supporting evidence write failure", exc)
        return write_ineligible_record(current_time() or sealed_at)

    observed_after_write = current_time() or sealed_at
    if (
        completion_deadline is not None
        and observed_after_write is not None
        and observed_after_write >= completion_deadline
        and forecast_recorded
    ):
        mark_ineligible("final evidence write crossed the completion deadline")
        return write_ineligible_record(observed_after_write)

    # The first write contains the pre-write timestamp. Replace it with the observed
    # post-fsync timestamp before the package is considered sealed. The replacement is
    # itself followed by a clock check, so a late finalization cannot retain eligibility.
    if observed_after_write is not None:
        try:
            _replace_evidence_record(final_path, record_bytes(observed_after_write))
        except Exception as exc:
            if not forecast_recorded:
                raise
            mark_ineligible("final evidence finalization write failure", exc)
            return write_ineligible_record(current_time() or observed_after_write)
        observed_after_finalization = current_time() or observed_after_write
        if (
            completion_deadline is not None
            and observed_after_finalization >= completion_deadline
            and forecast_recorded
        ):
            mark_ineligible("final evidence finalization crossed the completion deadline")
            return write_ineligible_record(observed_after_finalization)
        observed_after_write = observed_after_finalization

    return _AttemptEvidenceSeal(
        status=effective_status,
        forecast_recorded=effective_forecast_recorded,
        sealed_at=observed_after_write,
    )


class WP0BEAPCEForecastService:
    """Execute exactly one authorized prospective BEA PCE forecast."""

    def __init__(self, workspace_path: Path, clock: Clock | None = None) -> None:
        self.workspace_path = workspace_path.expanduser().resolve()
        self.clock = clock or SystemClock()

    def run_once(self, preflight_receipt_path: Path) -> dict[str, object]:
        now = self.clock.now()
        if now.tzinfo is None or now.utcoffset() is None:
            raise WP0BEAPCEForecastBlocked(
                "BLOCKED_CLOCK_INVALID", "The PCE forecast clock must be timezone-aware."
            )
        if now < _CUTOFF:
            raise WP0BEAPCEForecastBlocked(
                "BLOCKED_CUTOFF_NOT_REACHED",
                "The frozen PCE input cutoff has not been reached.",
            )
        if now >= _COMPLETION_DEADLINE:
            raise WP0BEAPCEForecastBlocked(
                "BLOCKED_FORECAST_DEADLINE_PASSED",
                "The frozen PCE completion deadline has passed; no prospective call may start.",
            )
        if (
            not self.workspace_path.is_dir()
            or not (self.workspace_path / "state.sqlite3").is_file()
        ):
            raise WP0BEAPCEForecastBlocked(
                "BLOCKED_WORKSPACE_INVALID", "The dedicated PCE workspace is unavailable."
            )
        try:
            config = load_workspace_config(self.workspace_path)
        except Exception as exc:
            raise WP0BEAPCEForecastBlocked(
                "BLOCKED_WORKSPACE_INVALID", f"The dedicated PCE workspace is invalid: {exc}"
            ) from exc
        if config.policy_name != _POLICY_ID:
            raise WP0BEAPCEForecastBlocked(
                "BLOCKED_WRONG_WORKSPACE",
                "The PCE command is restricted to the dedicated PCE nonproduction policy.",
            )

        try:
            _root, _execution, _evaluation, _cohort, _threshold, blockers = (
                verify_frozen_wp0_bea_pce_contracts()
            )
        except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
            raise WP0BEAPCEForecastBlocked("BLOCKED_FROZEN_CONTRACT_INVALID", str(exc)) from exc
        if blockers:
            raise WP0BEAPCEForecastBlocked(
                "BLOCKED_PREPARATION_INCOMPLETE",
                "PCE execution package is not released: " + "; ".join(blockers),
            )

        try:
            receipt, receipt_hash, _inputs, _execution = _validate_pce_preflight_receipt(
                preflight_receipt_path,
                self.workspace_path,
                now=now,
            )
        except (OSError, ValueError, KeyError, json.JSONDecodeError, ValidationError) as exc:
            raise WP0BEAPCEForecastBlocked("BLOCKED_PREFLIGHT_RECEIPT_INVALID", str(exc)) from exc

        try:
            active_policy_version = policy_version._active_policy_version(
                self.workspace_path, payload_policy_id=_POLICY_ID
            )
        except policy_version.PolicyVersionError as exc:
            raise WP0BEAPCEForecastBlocked("BLOCKED_POLICY_NOT_ACTIVE", str(exc)) from exc
        if active_policy_version != _POLICY_VERSION:
            raise WP0BEAPCEForecastBlocked(
                "BLOCKED_POLICY_NOT_ACTIVE", "PCE PolicyVersion 1.1 is not active."
            )
        try:
            _validate_pce_activation_marker(
                self.workspace_path,
                receipt,
                receipt_hash,
                now=now,
            )
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            raise WP0BEAPCEForecastBlocked(
                "BLOCKED_POLICY_RECEIPT_MARKER_INVALID",
                f"PCE Policy 1.1 activation marker is missing or invalid: {exc}",
            ) from exc
        if not is_real_execution_opted_in():
            raise WP0BEAPCEForecastBlocked(
                "BLOCKED_REAL_EXECUTION_OPT_IN_REQUIRED",
                "Set IRH_REAL_EXECUTION=1 only for the separately authorized PCE attempt.",
            )
        _ensure_pce_before_completion_deadline(self.clock.now(), stage="provider executor creation")
        try:
            agent = SubscribedAgentExecutor(
                provider=_PROVIDER,
                model=_MODEL,
                timeout_seconds=300,
                isolated_dir=self.workspace_path / "scratch" / "wp0-bea-pce-once",
                workspace_path=self.workspace_path,
            )
        except SubscribedExecutorError as exc:
            raise WP0BEAPCEForecastBlocked("BLOCKED_CLINE_NOT_READY", str(exc)) from exc
        lock = FileLock(str(self.workspace_path / "config" / ".wp0-bea-pce-once.lock"))
        try:
            lock.acquire(timeout=0)
        except Timeout as exc:
            raise WP0BEAPCEForecastBlocked(
                "BLOCKED_ONE_SHOT_IN_PROGRESS", "Another PCE one-shot is already in progress."
            ) from exc
        try:
            return self._run_locked(preflight_receipt_path, agent)
        finally:
            lock.release()

    def _run_locked(
        self, preflight_receipt_path: Path, agent: SubscribedAgentExecutor
    ) -> dict[str, object]:
        now = self.clock.now()
        receipt, receipt_hash, inputs, execution = _validate_pce_preflight_receipt(
            preflight_receipt_path, self.workspace_path, now=now
        )
        _ensure_clean_pce_workspace(self.workspace_path)
        prompt = build_wp0_bea_pce_prompt(inputs)
        run_id = f"wp0-bea-pce-once-{_SAMPLE_ID}"
        input_hashes = {
            receipt_hash,
            receipt.input_archive_manifest.sha256,
            receipt.call_authorization.sha256,
            receipt.call_time_review.sha256,
            receipt.cline_catalog.sha256,
            execution["policy"]["payload_sha256"],
        }
        input_hashes.update(item.sha256 for item in inputs.values())
        input_hashes.update(_sha256(item.headers) for item in inputs.values())
        input_hashes.update(_sha256(item.excerpt) for item in inputs.values())
        input_hashes.update(
            value
            for value in (
                receipt.execution_contract_sha256,
                receipt.evaluation_contract_sha256,
                receipt.cohort_manifest_sha256,
                receipt.threshold_evidence_sha256,
                receipt.pre_result_attestation_sha256,
                receipt.candidate_freeze_sha256,
                receipt.owner_decision_sha256,
                receipt.workspace_identity_sha256,
                receipt.implementation_bundle_sha256,
            )
            if value
        )
        config = load_workspace_config(self.workspace_path)
        source_ids = [
            IdFactory.make_id(config.mode, seed=f"wp0-bea-pce-source:{_SAMPLE_ID}:{url}")
            for _, url in _ALLOWED_SOURCES
        ]
        planner = ContractPlanner(self.workspace_path, clock=self.clock)
        try:
            contract = planner.plan_contract(
                question=_QUESTION,
                question_type=QuestionType.FORECAST,
                purpose="Create the single frozen prospective WP0 BEA PCE probability forecast.",
                depth=ResearchDepth.SHALLOW,
                run_id=run_id,
                requirement_ids=["WP0-BEA-PCE-PROBABILITY", "WP0-BEA-PCE-EVIDENCE-BASIS"],
                permitted_source_ids=source_ids,
                permitted_artifact_hashes=sorted(input_hashes),
                cutoff_iso=_CUTOFF.isoformat(),
                budget=BudgetRequirements(
                    max_tokens=None,
                    max_cost_usd=None,
                    cost_status="UNKNOWN_ACCEPTED",
                    max_external_calls=1,
                ),
            )
        except Exception as exc:
            raise WP0BEAPCEForecastBlocked(
                "BLOCKED_RESEARCH_RUN_CREATE_FAILED", str(exc), run_id=run_id
            ) from exc
        finally:
            planner.engine.dispose()

        evidence_dir = self.workspace_path / "evidence" / "wp0-bea-pce-one-shot" / run_id
        try:
            evidence_dir.mkdir(parents=True, exist_ok=False)
        except OSError as exc:
            raise WP0BEAPCEForecastBlocked(
                "BLOCKED_EVIDENCE_LOCATION_UNAVAILABLE", str(exc), run_id=run_id
            ) from exc
        try:
            evidence_ids, _source_ids, artifact_hashes = _store_pce_evidence(
                self.workspace_path, run_id, now, inputs
            )
        except WP0BEAPCEForecastBlocked:
            raise
        except Exception as exc:
            raise WP0BEAPCEForecastBlocked(
                "BLOCKED_INPUT_EVIDENCE_STORE_FAILED", str(exc), run_id=run_id
            ) from exc
        if not set(artifact_hashes).issubset(set(contract.permitted_artifact_hashes)):
            raise WP0BEAPCEForecastBlocked(
                "BLOCKED_ARTIFACT_CONTRACT_BINDING",
                "Stored PCE artifacts do not match the planned Research Contract.",
                run_id=run_id,
            )

        executor = _PCEOneShotResearchExecutor(agent, prompt, clock=self.clock)
        _ensure_pce_before_completion_deadline(self.clock.now(), stage="provider process spawn")
        runner = ControlledRunner(self.workspace_path, clock=self.clock)
        try:
            runner.execute_run(run_id=run_id, executor=executor, stop_at_review=True)
        except WP0BEAPCEForecastBlocked as exc:
            ledger = get_real_call_ledger(workspace_path=self.workspace_path)
            _persist_attempt_evidence(
                evidence_dir,
                run_id=run_id,
                receipt_sha256=receipt_hash,
                status="ATTEMPT_BLOCKED_BEFORE_PROVIDER_SPAWN",
                ledger_path=ledger.storage_path,
                error=str(exc),
            )
            raise
        except Exception as exc:
            ledger = get_real_call_ledger(workspace_path=self.workspace_path)
            _persist_attempt_evidence(
                evidence_dir,
                run_id=run_id,
                receipt_sha256=receipt_hash,
                status="ATTEMPT_FAILED_OR_UNVERIFIED",
                ledger_path=ledger.storage_path,
                raw_response=executor.raw_response,
                error=str(exc),
            )
            raise WP0BEAPCEForecastBlocked(
                "BLOCKED_ATTEMPT_FAILED_NO_RETRY",
                f"The single PCE attempt failed or could not be verified; do not retry: {exc}",
                run_id=run_id,
            ) from exc
        finally:
            runner.close()

        ledger = get_real_call_ledger(workspace_path=self.workspace_path)
        entries = list(ledger.entries)
        if (
            len(entries) != 1
            or entries[0].provider != _PROVIDER
            or entries[0].model != _MODEL
            or entries[0].run_id != run_id
            or entries[0].phase != "RESEARCH"
        ):
            error = "The PCE ledger does not prove one bound Cline attempt; no retry."
            _persist_attempt_evidence(
                evidence_dir,
                run_id=run_id,
                receipt_sha256=receipt_hash,
                status="ATTEMPT_CONSUMED_LEDGER_MISMATCH",
                ledger_path=ledger.storage_path,
                raw_response=executor.raw_response,
                error=error,
            )
            raise WP0BEAPCEForecastBlocked(
                "BLOCKED_ATTEMPT_LEDGER_MISMATCH",
                error,
                run_id=run_id,
            )
        raw_response = executor.raw_response
        if raw_response is None:
            error = "The PCE attempt returned no captured response; do not retry."
            _persist_attempt_evidence(
                evidence_dir,
                run_id=run_id,
                receipt_sha256=receipt_hash,
                status="ATTEMPT_CONSUMED_RESPONSE_MISSING",
                ledger_path=ledger.storage_path,
                error=error,
            )
            raise WP0BEAPCEForecastBlocked(
                "BLOCKED_RESPONSE_MISSING_NO_RETRY",
                error,
                run_id=run_id,
            )
        try:
            response_text, _result_event = parse_cline_json_output(raw_response)
        except ValueError as exc:
            agent.record_text_parse_status("INVALID_CLI_JSON", str(exc))
            _persist_attempt_evidence(
                evidence_dir,
                run_id=run_id,
                receipt_sha256=receipt_hash,
                status="ATTEMPT_CONSUMED_INVALID_CLI_JSON",
                ledger_path=ledger.storage_path,
                raw_response=raw_response,
                error=str(exc),
            )
            raise WP0BEAPCEForecastBlocked(
                "BLOCKED_INVALID_CLI_JSON_OUTPUT_NO_RETRY",
                f"The Cline JSON transport failed the strict NDJSON contract; do not retry: {exc}",
                run_id=run_id,
            ) from exc
        try:
            response = WP0BEAPCEForecastResponse.model_validate(_strict_json_object(response_text))
        except (ValueError, ValidationError, json.JSONDecodeError) as exc:
            agent.record_text_parse_status("INVALID_JSON", str(exc))
            _persist_attempt_evidence(
                evidence_dir,
                run_id=run_id,
                receipt_sha256=receipt_hash,
                status="ATTEMPT_CONSUMED_INVALID_JSON",
                ledger_path=ledger.storage_path,
                raw_response=raw_response,
                error=str(exc),
            )
            raise WP0BEAPCEForecastBlocked(
                "BLOCKED_INVALID_MODEL_OUTPUT_NO_RETRY",
                f"The PCE response failed the strict JSON contract; do not retry: {exc}",
                run_id=run_id,
            ) from exc
        agent.record_text_parse_status("VALID")
        now_after = self.clock.now()
        if now_after >= _COMPLETION_DEADLINE:
            error = "The PCE response arrived after the frozen completion deadline."
            _persist_attempt_evidence(
                evidence_dir,
                run_id=run_id,
                receipt_sha256=receipt_hash,
                status="ATTEMPT_CONSUMED_DEADLINE_MISSED",
                ledger_path=ledger.storage_path,
                raw_response=raw_response,
                response=response,
                error=error,
            )
            raise WP0BEAPCEForecastBlocked(
                "BLOCKED_COMPLETION_DEADLINE_MISSED",
                error,
                run_id=run_id,
            )
        basis = [
            ForecastBasisReference(
                object_id=evidence_ids[label],
                revision=1,
                rationale=f"The model identified {label} as supporting the frozen PCE forecast.",
            )
            for label in response.supporting_evidence_ids
        ]
        terms = _build_pce_forecast_terms(response.probability_yes)
        request = ForecastRecordRequest(
            idempotency_key=f"wp0-bea-pce-forecast:{_SAMPLE_ID}",
            forecast_id=_SAMPLE_ID,
            research_run_id=run_id,
            policy_id=_POLICY_ID,
            policy_version=_POLICY_VERSION,
            subject="BEA August 2026 PCE price-index month-over-month change",
            statement=_QUESTION,
            applicable_scope=_EVENT_GROUP_ID,
            terms=terms,
            basis=basis,
        )
        if self.clock.now() >= _COMPLETION_DEADLINE:
            error = "The PCE response was not persisted before the frozen completion deadline."
            _persist_attempt_evidence(
                evidence_dir,
                run_id=run_id,
                receipt_sha256=receipt_hash,
                status="ATTEMPT_CONSUMED_DEADLINE_MISSED",
                ledger_path=ledger.storage_path,
                raw_response=raw_response,
                response=response,
                error=error,
            )
            raise WP0BEAPCEForecastBlocked(
                "BLOCKED_COMPLETION_DEADLINE_MISSED",
                error,
                run_id=run_id,
            )
        forecast_ledger = ForecastLedger(self.workspace_path, clock=self.clock)
        try:
            forecast_result = forecast_ledger.record(request)
        except Exception as exc:
            _persist_attempt_evidence(
                evidence_dir,
                run_id=run_id,
                receipt_sha256=receipt_hash,
                status="ATTEMPT_CONSUMED_FORECAST_LEDGER_FAILED",
                ledger_path=ledger.storage_path,
                raw_response=raw_response,
                response=response,
                error=str(exc),
            )
            raise WP0BEAPCEForecastBlocked(
                "BLOCKED_FORECAST_LEDGER_WRITE_NO_RETRY",
                f"The valid PCE response could not be recorded; do not retry: {exc}",
                run_id=run_id,
            ) from exc
        finally:
            forecast_ledger.close()
        try:
            _validate_pce_forecast_ledger_lineage(
                self.workspace_path,
                forecast_result,
                request,
                run_id=run_id,
            )
        except (OSError, ValueError, KeyError, json.JSONDecodeError, ValidationError) as exc:
            _persist_attempt_evidence(
                evidence_dir,
                run_id=run_id,
                receipt_sha256=receipt_hash,
                status="ATTEMPT_CONSUMED_FORECAST_LEDGER_NOT_COMMITTED",
                ledger_path=ledger.storage_path,
                raw_response=raw_response,
                response=response,
                error=str(exc),
            )
            raise WP0BEAPCEForecastBlocked(
                "BLOCKED_FORECAST_LEDGER_NOT_COMMITTED_NO_RETRY",
                f"The PCE forecast was not proven committed and bound; do not retry: {exc}",
                run_id=run_id,
            ) from exc
        if self.clock.now() >= _COMPLETION_DEADLINE:
            error = "The PCE forecast was persisted after the frozen completion deadline."
            try:
                forecast_ineligibility = _void_pce_forecast_after_late_completion(
                    self.workspace_path,
                    forecast_result.forecast_id,
                    run_id=run_id,
                    clock=self.clock,
                )
                status = (
                    "ATTEMPT_CONSUMED_LATE_COMPLETION_UNRESOLVED"
                    if forecast_ineligibility.get("status") == "UNRESOLVED_LATE_COMPLETION"
                    else "ATTEMPT_CONSUMED_LATE_COMPLETION"
                )
            except Exception as exc:
                status = "ATTEMPT_CONSUMED_LATE_COMPLETION_VOID_FAILED"
                forecast_ineligibility = {
                    "status": "VOID_FAILED",
                    "forecast_id": forecast_result.forecast_id,
                    "error": str(exc),
                }
            _persist_attempt_evidence(
                evidence_dir,
                run_id=run_id,
                receipt_sha256=receipt_hash,
                status=status,
                ledger_path=ledger.storage_path,
                raw_response=raw_response,
                response=response,
                error=error,
                forecast_ineligibility=forecast_ineligibility,
            )
            raise WP0BEAPCEForecastBlocked(
                "BLOCKED_LATE_FORECAST_VOID_FAILED"
                if status.endswith("VOID_FAILED")
                else "BLOCKED_LATE_FORECAST_UNRESOLVED"
                if status.endswith("UNRESOLVED")
                else "BLOCKED_COMPLETION_DEADLINE_MISSED",
                error,
                run_id=run_id,
            )
        seal = _persist_attempt_evidence(
            evidence_dir,
            run_id=run_id,
            receipt_sha256=receipt_hash,
            status="FORECAST_RECORDED_WAITING_FOR_MATURITY",
            ledger_path=ledger.storage_path,
            raw_response=raw_response,
            response=response,
            forecast_recorded=True,
            clock=self.clock,
            completion_deadline=_COMPLETION_DEADLINE,
            on_late=lambda: _void_pce_forecast_after_late_completion(
                self.workspace_path,
                forecast_result.forecast_id,
                run_id=run_id,
                clock=self.clock,
            ),
        )
        if not seal.forecast_recorded:
            blocker = (
                "BLOCKED_LATE_FORECAST_VOID_FAILED"
                if seal.status.endswith("VOID_FAILED")
                else "BLOCKED_LATE_FORECAST_UNRESOLVED"
                if seal.status.endswith("UNRESOLVED")
                else "BLOCKED_EVIDENCE_SEAL_FAILED"
                if seal.status.startswith("ATTEMPT_CONSUMED_EVIDENCE_SEAL_FAILED")
                else "BLOCKED_COMPLETION_DEADLINE_MISSED"
            )
            message = (
                "The final PCE evidence record could not be durably finalized; "
                "the attempt remains blocked."
                if blocker == "BLOCKED_EVIDENCE_SEAL_FAILED"
                else "The PCE forecast remains blocked by late completion/void lineage handling."
            )
            raise WP0BEAPCEForecastBlocked(
                blocker,
                message,
                run_id=run_id,
            )
        return {
            "execution_status": "FORECAST_RECORDED_WAITING_FOR_MATURITY",
            "sample_id": _SAMPLE_ID,
            "event_group_id": _EVENT_GROUP_ID,
            "run_id": run_id,
            "forecast_id": forecast_result.forecast_id,
            "probability_yes": str(response.probability_yes),
            "supporting_evidence_ids": list(response.supporting_evidence_ids),
            "provider": _PROVIDER,
            "model": _MODEL,
            "subprocess_attempts": len(entries),
            "provider_internal_request_count": "UNKNOWN_AND_NOT_CONTROLLED_BY_THIS_IRH_ATTEMPT_LIMIT",
            "provider_cost_usd": "UNKNOWN",
            "independent_review_performed": False,
            "sample_ready": False,
            "sample_status": "BLOCKED_WAITING_FOR_MATURE_LABELS",
            "evidence_dir": str(evidence_dir),
        }
