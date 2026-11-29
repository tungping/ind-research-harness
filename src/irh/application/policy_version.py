"""Register immutable workspace policy versions and explicitly activate them."""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import stat
import tempfile
import tomllib
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from uuid import UUID

from filelock import FileLock
from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy import func, select

from irh.application.workspace import load_workspace_config
from irh.application.wp0_frozen_contract import verify_frozen_wp0_contracts
from irh.contracts.v04_wp0_preflight import (
    CallTimeReviewRecord,
    ForecastInputArchiveManifest,
    ForecastInputSnapshot,
    PreflightArtifactReference,
    WP0ActivationPreflightReceipt,
    WP0IdentityGateAcceptanceRecord,
)
from irh.infrastructure.executors.call_ledger import (
    CallBudgetExceededError,
    CorruptedCallLedgerError,
    get_real_call_ledger,
)
from irh.infrastructure.persistence.database import create_sqlite_engine, get_session_factory
from irh.infrastructure.persistence.models import (
    BudgetLedgerModel,
    PolicyVersionModel,
    ReportBuildModel,
    RunModel,
    RunRecordModel,
    WorkspaceMetaModel,
)

_WP0_EXECUTION_CONTRACT_SHA256 = "997074a9fc866103f86ce148397cb4615ea43f6574cdbc3f7e17ac9cf17011b7"
_WP0_EXECUTION_V5_SHA256 = "06680537ea4898539fccb5027019cdb47eeeec429da6840891d96bc5c8e393ca"
_WP0_EVALUATION_CONTRACT_SHA256 = "0a265950c973c9f9826dabe02613429fd97e947349dea79ff2dcb5bc3e073bf9"
_WP0_PREREGISTRATION_ATTESTATION_SHA256 = (
    "735d88a2d0ad18cda3b4b2510e1ce5516ea264c92edb328637379657dfbf0e16"
)
_WP0_CALL_AUTHORIZATION_SHA256 = "47366b610aca9b2b7b0a6c43b63ada40a9e88a403919b7008d1d2a49065533b1"
_WP0_POLICY_SHA256 = "b3ad8e2e1c4ff880481ac006e9b57a6cca20d999ccf50695f7fd2df22bd344ac"
_WP0_ACTIVE_POLICY_SHA256 = "b164a1b7e985a09de536dfdf0c02be9ba1a3a8c1141ddcd2f53bb2528b8b39dd"
_WP0_WORKSPACE_ID = "3337beca-ae43-52fd-b65c-ae980da0a1cb"
_WP0_IDENTITY_RECONCILIATION_SHA256 = (
    "0d6e897681e3586219bf83027bea24284ed87fa9b1b06d874179d511f2c70f25"
)
_WP0_REVIEW_EVIDENCE_REPORT_REFERENCE = "docs/verification/evidence/v0.4/WP0/2026-09-24-workspace-identity-independent-acceptance-01/independent-acceptance.md"
_WP0_REVIEW_EVIDENCE_REPORT_SHA256 = (
    "d5f25a2ccbba8d7c524c7a083cfb3115be7be87b7c48270650373a5c323ed2f0"
)
_WP0_REVIEW_EVIDENCE_MANIFEST_REFERENCE = "docs/verification/evidence/v0.4/WP0/2026-09-24-workspace-identity-independent-acceptance-01/MANIFEST.sha256"
_WP0_REVIEW_EVIDENCE_MANIFEST_SHA256 = (
    "4643025b4755a2820db061e05a3cc4e30c6510bd4c485353f9c9d75e4d7ff368"
)
_WP0_REGISTRATION_V1_SHA256 = "acd745a5c207969fad044e53a551632a61482e8bad0b3a2b3a0e9f1b675efa5a"
_WP0_THRESHOLD_EVIDENCE_SHA256 = "126fc9a3916059cac1f3c35e525f8a9d37a35262d9e849e02d838230ab053b63"
_WP0_COHORT_MANIFEST_SHA256 = "6e1c3358afa5a8b6c28724bc510a268fd2405a884fb7d111422fbc57c0b2fe22"
_WP0_CANDIDATE_FREEZE_SHA256 = "76d0ddcd0e1d1c31f96c75035edcfe273f9e79e5a75b732605edfff029777f63"
_WP0_CUTOFF = datetime.fromisoformat("2026-10-26T23:59:59-04:00")
_WP0_RECEIPT_TTL = timedelta(minutes=5)
_WP0_ALLOWED_SOURCE_URLS = frozenset(
    {
        "https://www.federalreserve.gov/monetarypolicy.htm",
        "https://www.federalreserve.gov/newsevents/pressreleases/monetary20260916a.htm",
        "https://www.federalreserve.gov/newsevents/pressreleases/monetary20260916a1.htm",
        "https://www.federalreserve.gov/newsevents/pressreleases/2026-press-fomc.htm",
    }
)
_WP0_CLINE_CATALOG_ENDPOINT = "https://api.cline.bot/api/v1/ai/cline/recommended-models"
_WP0_CLINE_MODEL_ID = "cline-free/deepseek-v4.1-flash"
_WP0_POLICY_ID = "mvp-0.4-wp0-nonproduction-eval"
_WP0_PCE_API_EXECUTION_REFERENCE = (
    "docs/verification/contracts/v0.4/MVP-0.4-WP0-nonproduction-bea-pce-execution-v6-api.json"
)
_WP0_SCHEDULE_SOURCE_URL = "https://www.federalreserve.gov/monetarypolicy.htm"
_WP0_OUTCOME_SOURCE_URL = (
    "https://www.federalreserve.gov/newsevents/pressreleases/2026-press-fomc.htm"
)


class PolicyVersionError(ValueError):
    """Raised when a policy version cannot be safely registered or activated."""


class WP0PreflightReceiptExpiredError(PolicyVersionError):
    """Raised when an activated WP0 receipt is outside its frozen five-minute window."""


class PolicyVersionResult(BaseModel):
    """Immutable result of registering or activating a workspace policy version."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    policy_id: str
    version: str
    payload_sha256: str
    active_version_before: str
    active_version_after: str
    registered_new: bool
    activated: bool


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _as_utc(value: datetime, label: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise PolicyVersionError(f"Preflight {label} must include a timezone.")
    return value.astimezone(UTC)


def _read_preflight_artifact(
    bundle_root: Path,
    reference: PreflightArtifactReference,
    label: str,
) -> bytes:
    relative_path = Path(reference.path)
    if relative_path.is_absolute() or ".." in relative_path.parts or "\\" in reference.path:
        raise PolicyVersionError(f"Preflight {label} path must stay inside its receipt bundle.")
    source_path = bundle_root / relative_path
    if source_path.is_symlink():
        raise PolicyVersionError(f"Preflight {label} must not be a symlink.")
    try:
        resolved_path = source_path.resolve(strict=True)
    except OSError as exc:
        raise PolicyVersionError(f"Preflight {label} is missing: {reference.path}.") from exc
    if not resolved_path.is_relative_to(bundle_root) or not resolved_path.is_file():
        raise PolicyVersionError(f"Preflight {label} must be a regular bundle file.")
    try:
        raw = resolved_path.read_bytes()
    except OSError as exc:
        raise PolicyVersionError(f"Preflight {label} cannot be read: {reference.path}.") from exc
    actual_hash = hashlib.sha256(raw).hexdigest()
    if actual_hash != reference.sha256:
        raise PolicyVersionError(f"Preflight {label} SHA-256 does not match its receipt.")
    return raw


def _verify_wp0_identity_review_evidence() -> None:
    repository_root = Path(__file__).resolve().parents[3]
    manifest_path = repository_root / _WP0_REVIEW_EVIDENCE_MANIFEST_REFERENCE
    report_path = repository_root / _WP0_REVIEW_EVIDENCE_REPORT_REFERENCE
    for path, expected_sha256, label in (
        (manifest_path, _WP0_REVIEW_EVIDENCE_MANIFEST_SHA256, "acceptance manifest"),
        (report_path, _WP0_REVIEW_EVIDENCE_REPORT_SHA256, "acceptance report"),
    ):
        if path.is_symlink() or not path.is_file():
            raise PolicyVersionError(f"Pinned identity {label} is missing or not a regular file.")
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != expected_sha256:
            raise PolicyVersionError(f"Pinned identity {label} SHA-256 does not match.")
        if label == "acceptance manifest":
            manifest_lines = raw.decode("utf-8").splitlines()
            report_entry = (
                f"{_WP0_REVIEW_EVIDENCE_REPORT_SHA256}  {_WP0_REVIEW_EVIDENCE_REPORT_REFERENCE}"
            )
            if report_entry not in manifest_lines:
                raise PolicyVersionError(
                    "Pinned identity acceptance manifest does not seal its reviewer report."
                )


def _validate_identity_gate_acceptance(
    bundle_root: Path,
    receipt: WP0ActivationPreflightReceipt,
) -> WP0IdentityGateAcceptanceRecord:
    raw = _read_preflight_artifact(
        bundle_root, receipt.identity_gate_acceptance, "identity acceptance record"
    )
    try:
        record = WP0IdentityGateAcceptanceRecord.model_validate_json(raw)
    except ValidationError as exc:
        raise PolicyVersionError(f"Identity acceptance record is invalid: {exc}") from exc

    if record.decision != "ACCEPTED":
        raise PolicyVersionError("Identity acceptance record is not ACCEPTED.")
    if (
        record.record_id != "2026-09-24-workspace-identity-independent-acceptance-01"
        or record.reviewer_id != "Codex acceptance task 01a06fa4-380c-74d1-9930-ca7811185fee"
        or record.review_evidence_report_sha256 != _WP0_REVIEW_EVIDENCE_REPORT_SHA256
        or record.review_evidence_manifest_sha256 != _WP0_REVIEW_EVIDENCE_MANIFEST_SHA256
        or record.execution_v5_sha256 != _WP0_EXECUTION_V5_SHA256
        or record.identity_reconciliation_sha256 != _WP0_IDENTITY_RECONCILIATION_SHA256
        or record.registration_v1_sha256 != _WP0_REGISTRATION_V1_SHA256
        or record.evaluation_contract_sha256 != _WP0_EVALUATION_CONTRACT_SHA256
        or record.threshold_evidence_sha256 != _WP0_THRESHOLD_EVIDENCE_SHA256
        or record.cohort_manifest_sha256 != _WP0_COHORT_MANIFEST_SHA256
        or record.candidate_freeze_sha256 != _WP0_CANDIDATE_FREEZE_SHA256
        or record.preregistration_attestation_sha256 != _WP0_PREREGISTRATION_ATTESTATION_SHA256
        or record.policy_payload_sha256 != _WP0_POLICY_SHA256
        or record.call_authorization_sha256 != _WP0_CALL_AUTHORIZATION_SHA256
        or record.workspace_id != _WP0_WORKSPACE_ID
        or len(record.allowed_source_urls) != len(_WP0_ALLOWED_SOURCE_URLS)
        or set(record.allowed_source_urls) != _WP0_ALLOWED_SOURCE_URLS
    ):
        raise PolicyVersionError(
            "Identity acceptance record does not bind the frozen v5 source/policy snapshot."
        )
    reviewed_at = _as_utc(record.reviewed_at, "identity acceptance reviewed_at")
    if reviewed_at != datetime.fromisoformat("2026-09-24T01:33:56+08:00").astimezone(UTC):
        raise PolicyVersionError(
            "Identity acceptance record review time differs from its evidence."
        )
    if reviewed_at > _as_utc(receipt.issued_at, "issued_at"):
        raise PolicyVersionError("Identity acceptance record postdates the preflight receipt.")
    _verify_wp0_identity_review_evidence()
    return record


def _validate_preflight_times(
    receipt: WP0ActivationPreflightReceipt,
    review: CallTimeReviewRecord,
    now: datetime,
) -> None:
    cutoff = _as_utc(receipt.forecast_cutoff, "forecast cutoff")
    issued_at = _as_utc(receipt.issued_at, "issued_at")
    expires_at = _as_utc(receipt.expires_at, "expires_at")
    reviewed_at = _as_utc(review.reviewed_at, "review reviewed_at")
    catalog_retrieved_at = _as_utc(receipt.cline_catalog_retrieved_at, "catalog retrieved_at")

    if cutoff != _WP0_CUTOFF.astimezone(UTC) or now < cutoff:
        raise PolicyVersionError(
            "The frozen forecast cutoff has not been reached or does not match."
        )
    if issued_at < cutoff or issued_at > now:
        raise PolicyVersionError(
            "Preflight receipt must be issued after cutoff and not in the future."
        )
    if expires_at <= issued_at:
        raise PolicyVersionError("Preflight receipt has an invalid expiry.")
    if expires_at <= now or now - issued_at > _WP0_RECEIPT_TTL:
        raise WP0PreflightReceiptExpiredError(
            "Preflight receipt has expired or is older than the five-minute validity window."
        )
    if expires_at - issued_at > _WP0_RECEIPT_TTL:
        raise PolicyVersionError("Preflight receipt validity exceeds five minutes.")
    if reviewed_at < cutoff or reviewed_at > issued_at or now - reviewed_at > _WP0_RECEIPT_TTL:
        raise PolicyVersionError("Call-time FOMC review is outside the current preflight window.")
    if (
        catalog_retrieved_at < cutoff
        or catalog_retrieved_at > issued_at
        or now - catalog_retrieved_at > _WP0_RECEIPT_TTL
    ):
        raise WP0PreflightReceiptExpiredError(
            "Cline free-catalog evidence is outside the current preflight window."
        )


def _validate_preflight_receipt(
    receipt_path: Path,
    workspace: Path,
    *,
    policy_id: str,
    version: str,
    policy_hash: str,
    active_version: str,
    active_policy_bytes: bytes,
) -> tuple[WP0ActivationPreflightReceipt, str]:
    if receipt_path.is_symlink():
        raise PolicyVersionError("Preflight receipt must not be a symlink.")
    try:
        resolved_receipt_path = receipt_path.expanduser().resolve(strict=True)
        if not resolved_receipt_path.is_file():
            raise OSError("not a regular file")
        receipt_bytes = resolved_receipt_path.read_bytes()
        receipt = WP0ActivationPreflightReceipt.model_validate_json(receipt_bytes)
    except (OSError, ValidationError) as exc:
        raise PolicyVersionError(f"Preflight receipt is unreadable or invalid: {exc}") from exc

    receipt_hash = hashlib.sha256(receipt_bytes).hexdigest()
    bundle_root = resolved_receipt_path.parent.resolve(strict=True)
    if receipt.workspace_id != _WP0_WORKSPACE_ID:
        raise PolicyVersionError("Preflight receipt is not bound to the frozen WP0 workspace.")
    if load_workspace_config(workspace).workspace_id != receipt.workspace_id:
        raise PolicyVersionError("Preflight receipt workspace ID does not match this workspace.")
    if (
        receipt.execution_contract_sha256 != _WP0_EXECUTION_CONTRACT_SHA256
        or receipt.evaluation_contract_sha256 != _WP0_EVALUATION_CONTRACT_SHA256
        or receipt.preregistration_attestation_sha256 != _WP0_PREREGISTRATION_ATTESTATION_SHA256
        or receipt.call_authorization_sha256 != _WP0_CALL_AUTHORIZATION_SHA256
    ):
        raise PolicyVersionError("Preflight receipt does not bind the frozen WP0 authorization.")
    if (
        receipt.policy_id != policy_id
        or receipt.policy_version != version
        or receipt.policy_payload_sha256 != policy_hash
        or policy_hash != _WP0_POLICY_SHA256
    ):
        raise PolicyVersionError("Preflight receipt does not bind the registered WP0 policy bytes.")
    active_hash = hashlib.sha256(active_policy_bytes).hexdigest()
    if (
        active_version != receipt.expected_active_policy_version
        or active_version != "1.0"
        or active_hash != receipt.expected_active_policy_sha256
        or active_hash != _WP0_ACTIVE_POLICY_SHA256
    ):
        raise PolicyVersionError("Active policy is not the frozen zero-call WP0 PolicyVersion 1.0.")
    if receipt.prior_provider_attempts != 0:
        raise PolicyVersionError("Preflight receipt must declare zero prior provider attempts.")

    _validate_identity_gate_acceptance(bundle_root, receipt)

    input_manifest_raw = _read_preflight_artifact(
        bundle_root, receipt.input_archive_manifest, "forecast input archive manifest"
    )
    try:
        input_manifest = ForecastInputArchiveManifest.model_validate_json(input_manifest_raw)
    except ValidationError as exc:
        raise PolicyVersionError(f"Forecast input archive manifest is invalid: {exc}") from exc
    cutoff = _as_utc(receipt.forecast_cutoff, "forecast cutoff")
    seen_sources: set[str] = set()
    for input_source in input_manifest.items:
        if input_source.source_url not in _WP0_ALLOWED_SOURCE_URLS:
            raise PolicyVersionError("Forecast input archive contains a non-allowlisted source.")
        if input_source.source_url in seen_sources:
            raise PolicyVersionError("Forecast input archive repeats a source URL.")
        seen_sources.add(input_source.source_url)
        retrieved_at = _as_utc(input_source.retrieved_at, "input retrieved_at")
        if retrieved_at > cutoff:
            raise PolicyVersionError(
                "Forecast input bytes were not retrieved by the frozen cutoff."
            )
        if (
            input_source.http_last_modified_at is not None
            and _as_utc(input_source.http_last_modified_at, "input HTTP Last-Modified")
            > retrieved_at
        ):
            raise PolicyVersionError(
                "Forecast input HTTP Last-Modified metadata postdates retrieval."
            )
        _read_preflight_artifact(
            bundle_root,
            PreflightArtifactReference(path=input_source.artifact_path, sha256=input_source.sha256),
            "forecast input source",
        )
    if seen_sources != _WP0_ALLOWED_SOURCE_URLS:
        raise PolicyVersionError(
            "Forecast input archive must include all four frozen Federal Reserve sources."
        )

    review_raw = _read_preflight_artifact(bundle_root, receipt.call_time_review, "call-time review")
    try:
        review = CallTimeReviewRecord.model_validate_json(review_raw)
    except ValidationError as exc:
        raise PolicyVersionError(f"Call-time FOMC review record is invalid: {exc}") from exc
    if (
        review.execution_contract_sha256 != _WP0_EXECUTION_CONTRACT_SHA256
        or review.evaluation_contract_sha256 != _WP0_EVALUATION_CONTRACT_SHA256
    ):
        raise PolicyVersionError("Call-time review record is not bound to the frozen contracts.")
    for label, reviewed_source, expected_url in (
        ("meeting schedule", review.schedule_source, _WP0_SCHEDULE_SOURCE_URL),
        ("FOMC outcome index", review.outcome_source, _WP0_OUTCOME_SOURCE_URL),
    ):
        if reviewed_source.source_url != expected_url:
            raise PolicyVersionError(
                f"Call-time {label} source does not match the frozen source role."
            )
        retrieved_at = _as_utc(reviewed_source.retrieved_at, f"{label} retrieved_at")
        reviewed_at = _as_utc(review.reviewed_at, "review reviewed_at")
        if retrieved_at < cutoff or retrieved_at > reviewed_at:
            raise PolicyVersionError(f"Call-time {label} snapshot is outside the review window.")
        _read_preflight_artifact(
            bundle_root,
            PreflightArtifactReference(
                path=reviewed_source.artifact_path, sha256=reviewed_source.sha256
            ),
            f"call-time {label} source",
        )

    catalog_raw = _read_preflight_artifact(bundle_root, receipt.cline_catalog, "Cline catalog")
    try:
        catalog_data = json.loads(catalog_raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PolicyVersionError("Cline free catalog is not valid JSON.") from exc
    if not isinstance(catalog_data, dict) or not isinstance(catalog_data.get("free"), list):
        raise PolicyVersionError("Cline catalog does not contain the required free array.")
    free_ids: list[str] = []
    for item in catalog_data["free"]:
        if isinstance(item, str):
            free_ids.append(item)
        elif isinstance(item, dict) and isinstance(item.get("id"), str):
            free_ids.append(item["id"])
        else:
            raise PolicyVersionError("Cline free catalog contains an unrecognized model entry.")
    if _WP0_CLINE_MODEL_ID not in free_ids:
        raise PolicyVersionError("Exact authorized Cline model is not listed in the free array.")

    now = _as_utc(_utc_now(), "system clock")
    _validate_preflight_times(receipt, review, now)
    reviewed_at = _as_utc(review.reviewed_at, "review reviewed_at")
    if reviewed_at > _as_utc(receipt.issued_at, "issued_at"):
        raise PolicyVersionError(
            "Preflight receipt was issued before its call-time review completed."
        )

    ledger = get_real_call_ledger(workspace_path=workspace)
    try:
        if ledger.calls_count != 0:
            raise PolicyVersionError("WP0 activation requires an empty provider-call ledger.")
    except (CallBudgetExceededError, CorruptedCallLedgerError) as exc:
        raise PolicyVersionError(f"WP0 provider-call ledger cannot be verified: {exc}") from exc
    database_engine = create_sqlite_engine(workspace / "state.sqlite3")
    try:
        with database_engine.connect() as connection:
            for table, label in (
                (RunModel, "runs"),
                (RunRecordModel, "run_records"),
                (ReportBuildModel, "report_builds"),
                (BudgetLedgerModel, "budget_ledger"),
            ):
                count = connection.scalar(select(func.count()).select_from(table))
                if count != 0:
                    raise PolicyVersionError(f"WP0 activation requires zero prior {label} rows.")
    finally:
        database_engine.dispose()

    return receipt, receipt_hash


def _preflight_receipt_marker(workspace: Path, receipt_id: UUID) -> Path:
    marker_directory = workspace / "config" / ".wp0-preflight-receipts"
    if marker_directory.is_symlink():
        raise PolicyVersionError("WP0 preflight receipt-use path must not be a symlink.")
    try:
        marker_directory.mkdir(mode=0o700, exist_ok=True)
    except OSError as exc:
        raise PolicyVersionError(f"Could not prepare WP0 receipt-use record: {exc}") from exc
    return marker_directory / f"{receipt_id}.json"


def _pce_preflight_receipt_marker(workspace: Path, receipt_id: UUID) -> Path:
    """Return the isolated one-use marker path for a BEA PCE receipt."""

    marker_directory = workspace / "config" / ".wp0-bea-pce-preflight-receipts"
    if marker_directory.is_symlink():
        raise PolicyVersionError("PCE preflight receipt-use path must not be a symlink.")
    try:
        marker_directory.mkdir(mode=0o700, exist_ok=True)
    except OSError as exc:
        raise PolicyVersionError(f"Could not prepare PCE receipt-use record: {exc}") from exc
    return marker_directory / f"{receipt_id}.json"


def _is_pce_preflight_receipt(receipt_path: Path | None) -> bool:
    if receipt_path is None or receipt_path.is_symlink() or not receipt_path.is_file():
        return False
    try:
        payload = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False
    return isinstance(payload, dict) and payload.get("schema_version") == (
        "mvp-0.4.wp0.bea-pce-one-shot-receipt.v1"
    )


def _is_current_api_pce_preflight_receipt(receipt_path: Path | None) -> bool:
    """Route only a receipt bound to the exact current v6 API contract."""
    if not _is_pce_preflight_receipt(receipt_path) or receipt_path is None:
        return False
    try:
        payload = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False
    execution_contract_sha256 = payload.get("execution_contract_sha256")
    if (
        not isinstance(execution_contract_sha256, str)
        or len(execution_contract_sha256) != 64
        or any(character not in "0123456789abcdef" for character in execution_contract_sha256)
    ):
        return False
    repository_root = Path(__file__).resolve().parents[3]
    contract_path = repository_root / _WP0_PCE_API_EXECUTION_REFERENCE
    if contract_path.is_symlink() or not contract_path.is_file():
        return False
    try:
        contract_raw = contract_path.read_bytes()
    except OSError:
        return False
    return hashlib.sha256(contract_raw).hexdigest() == execution_contract_sha256


def validate_activated_wp0_forecast_receipt(
    receipt_path: Path,
    workspace_path: Path,
    *,
    now: datetime,
) -> tuple[
    WP0ActivationPreflightReceipt,
    str,
    dict[str, tuple[ForecastInputSnapshot, bytes]],
]:
    """Revalidate a consumed activation receipt before its single forecast attempt.

    Activation is the authority for the full preflight. This second check binds
    the one-shot run to that exact consumed receipt, checks its five-minute
    freshness, and returns only the four hash-verified, cutoff-eligible input
    snapshots. Call-time review and catalog artifacts are checked again so the
    evidence bundle cannot be silently replaced between activation and use.
    """

    workspace = _validate_workspace_path(workspace_path)
    config = load_workspace_config(workspace)
    if config.workspace_id != _WP0_WORKSPACE_ID or config.policy_name != _WP0_POLICY_ID:
        raise PolicyVersionError("Receipt does not target the frozen WP0 workspace.")
    if now.tzinfo is None or now.utcoffset() is None:
        raise PolicyVersionError("Forecast clock must return a timezone-aware timestamp.")
    now_utc = now.astimezone(UTC)

    if receipt_path.is_symlink():
        raise PolicyVersionError("Preflight receipt must not be a symlink.")
    try:
        resolved_receipt = receipt_path.expanduser().resolve(strict=True)
        if not resolved_receipt.is_file():
            raise OSError("not a regular file")
        receipt_bytes = resolved_receipt.read_bytes()
        receipt = WP0ActivationPreflightReceipt.model_validate_json(receipt_bytes)
    except (OSError, ValidationError) as exc:
        raise PolicyVersionError(f"Preflight receipt is unreadable or invalid: {exc}") from exc
    receipt_hash = hashlib.sha256(receipt_bytes).hexdigest()

    if (
        receipt.workspace_id != _WP0_WORKSPACE_ID
        or receipt.execution_contract_sha256 != _WP0_EXECUTION_CONTRACT_SHA256
        or receipt.evaluation_contract_sha256 != _WP0_EVALUATION_CONTRACT_SHA256
        or receipt.preregistration_attestation_sha256 != _WP0_PREREGISTRATION_ATTESTATION_SHA256
        or receipt.call_authorization_sha256 != _WP0_CALL_AUTHORIZATION_SHA256
        or receipt.policy_id != _WP0_POLICY_ID
        or receipt.policy_version != "1.1"
        or receipt.policy_payload_sha256 != _WP0_POLICY_SHA256
        or receipt.expected_active_policy_version != "1.0"
        or receipt.expected_active_policy_sha256 != _WP0_ACTIVE_POLICY_SHA256
        or receipt.prior_provider_attempts != 0
        or receipt.cline_catalog_model_id != _WP0_CLINE_MODEL_ID
    ):
        raise PolicyVersionError("Preflight receipt does not bind the frozen WP0 authorization.")

    policy_path = workspace / "config" / "policy.toml"
    if policy_path.is_symlink() or not policy_path.is_file():
        raise PolicyVersionError("The active WP0 policy path must be a regular file.")
    active_policy_bytes = policy_path.read_bytes()
    if hashlib.sha256(active_policy_bytes).hexdigest() != _WP0_POLICY_SHA256:
        raise PolicyVersionError("The frozen WP0 PolicyVersion 1.1 is not active.")
    if _active_policy_version(workspace, payload_policy_id=_WP0_POLICY_ID) != "1.1":
        raise PolicyVersionError("The frozen WP0 PolicyVersion 1.1 is not registered as active.")

    marker_directory = workspace / "config" / ".wp0-preflight-receipts"
    if marker_directory.is_symlink():
        raise PolicyVersionError("WP0 preflight receipt-use path must not be a symlink.")
    marker_path = marker_directory / f"{receipt.receipt_id}.json"
    if marker_path.is_symlink() or not marker_path.is_file():
        raise PolicyVersionError("The activation receipt has no persisted one-use marker.")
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
        raise PolicyVersionError("The activation receipt-use marker is invalid.") from exc
    if set(marker) != {"receipt_id", "receipt_sha256", "policy_payload_sha256", "consumed_at"}:
        raise PolicyVersionError("The activation receipt-use marker has unexpected fields.")
    if (
        marker["receipt_id"] != str(receipt.receipt_id)
        or marker["receipt_sha256"] != receipt_hash
        or marker["policy_payload_sha256"] != _WP0_POLICY_SHA256
    ):
        raise PolicyVersionError("The activation marker is not bound to these exact bytes.")
    consumed_at_utc = _as_utc(consumed_at, "receipt consumed_at")
    issued_at_utc = _as_utc(receipt.issued_at, "receipt issued_at")
    expires_at_utc = _as_utc(receipt.expires_at, "receipt expires_at")
    if consumed_at_utc < issued_at_utc or consumed_at_utc > now_utc:
        raise PolicyVersionError(
            "The receipt-use marker timestamp is outside the activation window."
        )
    if now_utc >= expires_at_utc or now_utc - consumed_at_utc > _WP0_RECEIPT_TTL:
        raise WP0PreflightReceiptExpiredError(
            "The activated WP0 receipt is outside its five-minute use window."
        )

    bundle_root = resolved_receipt.parent.resolve(strict=True)
    _validate_identity_gate_acceptance(bundle_root, receipt)

    input_manifest_raw = _read_preflight_artifact(
        bundle_root, receipt.input_archive_manifest, "forecast input archive manifest"
    )
    try:
        input_manifest = ForecastInputArchiveManifest.model_validate_json(input_manifest_raw)
    except ValidationError as exc:
        raise PolicyVersionError(f"Forecast input archive manifest is invalid: {exc}") from exc
    cutoff = _as_utc(receipt.forecast_cutoff, "forecast cutoff")
    if cutoff != _WP0_CUTOFF.astimezone(UTC) or now_utc < cutoff:
        raise PolicyVersionError(
            "The frozen forecast cutoff has not been reached or does not match."
        )

    source_bytes: dict[str, tuple[ForecastInputSnapshot, bytes]] = {}
    for item in input_manifest.items:
        if item.source_url not in _WP0_ALLOWED_SOURCE_URLS or item.source_url in source_bytes:
            raise PolicyVersionError("Forecast input archive has an unexpected or repeated source.")
        retrieved_at = _as_utc(item.retrieved_at, "input retrieved_at")
        if retrieved_at > cutoff:
            raise PolicyVersionError("Forecast input bytes were retrieved after the frozen cutoff.")
        if (
            item.http_last_modified_at is not None
            and _as_utc(item.http_last_modified_at, "input HTTP Last-Modified") > retrieved_at
        ):
            raise PolicyVersionError(
                "Forecast input HTTP Last-Modified metadata postdates retrieval."
            )
        raw_source = _read_preflight_artifact(
            bundle_root,
            PreflightArtifactReference(path=item.artifact_path, sha256=item.sha256),
            "forecast input source",
        )
        if len(raw_source) > 20 * 1024 * 1024:
            raise PolicyVersionError("A frozen forecast input exceeds the 20 MiB source limit.")
        source_bytes[item.source_url] = (item, raw_source)
    if set(source_bytes) != _WP0_ALLOWED_SOURCE_URLS:
        raise PolicyVersionError("Forecast input archive must include all four frozen sources.")

    review_raw = _read_preflight_artifact(bundle_root, receipt.call_time_review, "call-time review")
    try:
        review = CallTimeReviewRecord.model_validate_json(review_raw)
    except ValidationError as exc:
        raise PolicyVersionError(f"Call-time review record is invalid: {exc}") from exc
    if (
        review.execution_contract_sha256 != _WP0_EXECUTION_CONTRACT_SHA256
        or review.evaluation_contract_sha256 != _WP0_EVALUATION_CONTRACT_SHA256
    ):
        raise PolicyVersionError("Call-time review is not bound to the frozen contracts.")
    for label, source, expected_url in (
        ("meeting schedule", review.schedule_source, _WP0_SCHEDULE_SOURCE_URL),
        ("FOMC outcome index", review.outcome_source, _WP0_OUTCOME_SOURCE_URL),
    ):
        if source.source_url != expected_url:
            raise PolicyVersionError(f"Call-time {label} source does not match its frozen role.")
        retrieved_at = _as_utc(source.retrieved_at, f"{label} retrieved_at")
        if retrieved_at < cutoff or retrieved_at > _as_utc(review.reviewed_at, "reviewed_at"):
            raise PolicyVersionError(f"Call-time {label} source is outside the review window.")
        _read_preflight_artifact(
            bundle_root,
            PreflightArtifactReference(path=source.artifact_path, sha256=source.sha256),
            f"call-time {label} source",
        )

    catalog_raw = _read_preflight_artifact(bundle_root, receipt.cline_catalog, "Cline catalog")
    try:
        catalog = json.loads(catalog_raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PolicyVersionError("Cline free catalog is not valid JSON.") from exc
    if not isinstance(catalog, dict) or not isinstance(catalog.get("free"), list):
        raise PolicyVersionError("Cline catalog does not contain a free-model list.")
    free_ids = [
        item if isinstance(item, str) else item.get("id")
        for item in catalog["free"]
        if isinstance(item, str) or isinstance(item, dict)
    ]
    if _WP0_CLINE_MODEL_ID not in free_ids:
        raise PolicyVersionError(
            "Exact authorized Cline model is not in the free catalog snapshot."
        )
    _validate_preflight_times(receipt, review, now_utc)

    ledger = get_real_call_ledger(workspace_path=workspace)
    if ledger.max_calls != 1 or ledger.calls_count != 0:
        raise PolicyVersionError("WP0 one-shot requires an empty call ledger with max_calls=1.")

    return receipt, receipt_hash, source_bytes


def _consume_preflight_receipt(
    marker_path: Path,
    receipt_id: UUID,
    receipt_hash: str,
    policy_hash: str,
) -> None:
    payload = {
        "receipt_id": str(receipt_id),
        "receipt_sha256": receipt_hash,
        "policy_payload_sha256": policy_hash,
        "consumed_at": _utc_now().isoformat(),
    }
    try:
        with marker_path.open("x", encoding="utf-8") as stream:
            json.dump(payload, stream, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError as exc:
        raise PolicyVersionError("WP0 preflight receipt has already been consumed.") from exc
    except OSError as exc:
        raise PolicyVersionError(f"Could not persist WP0 receipt-use record: {exc}") from exc


def register_policy_version(
    workspace_path: Path,
    payload_path: Path,
    version: str,
) -> PolicyVersionResult:
    """Register exact policy bytes without changing the active policy file."""
    if not version or version != version.strip():
        raise PolicyVersionError("Policy version must be a non-empty, trimmed string.")

    workspace = _validate_workspace_path(workspace_path)
    payload_bytes, payload_text, payload_hash, policy_id = _read_policy_payload(payload_path)
    lock_path = workspace / "config" / ".policy.lock"

    with FileLock(str(lock_path)):
        active_version_before = _active_policy_version(workspace, payload_policy_id=policy_id)
        engine = create_sqlite_engine(workspace / "state.sqlite3")
        try:
            session_factory = get_session_factory(engine)
            with session_factory() as session:
                existing_versions = session.scalars(
                    select(PolicyVersionModel).where(PolicyVersionModel.policy_id == policy_id)
                ).all()
                existing = next((row for row in existing_versions if row.version == version), None)
                if existing is not None:
                    if (
                        existing.canonical_hash != payload_hash
                        or existing.payload_json.encode("utf-8") != payload_bytes
                    ):
                        raise PolicyVersionError(
                            f"Policy version {policy_id}@{version} is already registered with different bytes."
                        )
                    registered_new = False
                else:
                    if any(row.canonical_hash == payload_hash for row in existing_versions):
                        raise PolicyVersionError(
                            "The exact policy payload is already registered under another version."
                        )
                    session.add(
                        PolicyVersionModel(
                            policy_id=policy_id,
                            version=version,
                            canonical_hash=payload_hash,
                            payload_json=payload_text,
                        )
                    )
                    session.commit()
                    registered_new = True
        finally:
            engine.dispose()

        active_version_after = _active_policy_version(workspace, payload_policy_id=policy_id)
        if active_version_after != active_version_before:
            raise PolicyVersionError(
                "Registering a policy version unexpectedly changed the active version."
            )

    return PolicyVersionResult(
        policy_id=policy_id,
        version=version,
        payload_sha256=payload_hash,
        active_version_before=active_version_before,
        active_version_after=active_version_after,
        registered_new=registered_new,
        activated=False,
    )


def activate_policy_version(
    workspace_path: Path,
    version: str,
    *,
    preflight_receipt_path: Path | None = None,
) -> PolicyVersionResult:
    """Activate one previously registered version by atomically replacing policy.toml."""
    if not version or version != version.strip():
        raise PolicyVersionError("Policy version must be a non-empty, trimmed string.")

    workspace = _validate_workspace_path(workspace_path)
    lock_path = workspace / "config" / ".policy.lock"

    with FileLock(str(lock_path)):
        config = load_workspace_config(workspace)
        policy_path = workspace / "config" / "policy.toml"
        if policy_path.is_symlink() or not policy_path.is_file():
            raise PolicyVersionError("The active policy path must be a regular file.")
        active_version_before = _active_policy_version(
            workspace, payload_policy_id=config.policy_name
        )

        engine = create_sqlite_engine(workspace / "state.sqlite3")
        try:
            session_factory = get_session_factory(engine)
            with session_factory() as session:
                row = session.get(PolicyVersionModel, (config.policy_name, version))
                if row is None:
                    raise PolicyVersionError(
                        f"Policy version {config.policy_name}@{version} is not registered."
                    )
                policy_bytes = row.payload_json.encode("utf-8")
                policy_hash = hashlib.sha256(policy_bytes).hexdigest()
                if row.canonical_hash != policy_hash:
                    raise PolicyVersionError("The registered policy payload hash is invalid.")
                _validate_policy_bytes(policy_bytes, config.policy_name)
                policy_data = tomllib.loads(policy_bytes.decode("utf-8"))
                duplicate_hash = session.scalars(
                    select(PolicyVersionModel).where(
                        PolicyVersionModel.policy_id == config.policy_name,
                        PolicyVersionModel.canonical_hash == policy_hash,
                    )
                ).all()
                if len(duplicate_hash) != 1:
                    raise PolicyVersionError(
                        "The registered policy payload matches multiple versions; activation is ambiguous."
                    )
        finally:
            engine.dispose()

        if config.policy_name == _WP0_POLICY_ID and (
            policy_data["network_enabled"] or policy_data["max_external_calls"] > 0
        ):
            if preflight_receipt_path is None:
                raise PolicyVersionError(
                    "An activation preflight receipt is required for policies with external access."
                )
            if _is_pce_preflight_receipt(preflight_receipt_path):
                if version != "1.1" or active_version_before != "1.0":
                    raise PolicyVersionError(
                        "PCE activation requires registered PolicyVersion 1.1 over active 1.0."
                    )
                try:
                    if _is_current_api_pce_preflight_receipt(preflight_receipt_path):
                        script_mod = importlib.import_module("scripts.wp0_bea_pce_api_forecast")
                        validate_pce_preflight_receipt_for_activation = (
                            script_mod.validate_pce_preflight_receipt_for_activation
                        )
                    else:
                        from irh.application.wp0_bea_pce_forecast import (
                            validate_pce_preflight_receipt_for_activation,
                        )

                    pce_receipt, pce_receipt_hash = validate_pce_preflight_receipt_for_activation(
                        preflight_receipt_path,
                        workspace,
                        now=_utc_now(),
                    )
                    if pce_receipt.policy_payload_sha256 != policy_hash:
                        raise PolicyVersionError(
                            "PCE preflight receipt policy payload hash does not match "
                            "the registered policy bytes."
                        )
                except (
                    ImportError,
                    OSError,
                    ValueError,
                    KeyError,
                    json.JSONDecodeError,
                    ValidationError,
                ) as exc:
                    raise PolicyVersionError(
                        f"PCE contract and receipt validation failed before activation: {exc}"
                    ) from exc
                marker_path = _pce_preflight_receipt_marker(workspace, pce_receipt.receipt_id)
                if marker_path.exists():
                    raise PolicyVersionError("PCE preflight receipt has already been consumed.")
                ledger = get_real_call_ledger(workspace_path=workspace)
                if ledger.max_calls < 1:
                    raise PolicyVersionError("PCE provider-call budget is already disabled.")
                try:
                    constrained_budget = ledger.constrain_max_calls(1, require_empty=True)
                except (CallBudgetExceededError, CorruptedCallLedgerError) as exc:
                    raise PolicyVersionError(
                        f"PCE call budget cannot be constrained: {exc}"
                    ) from exc
                if constrained_budget != 1:
                    raise PolicyVersionError(
                        "PCE provider-call budget could not be fixed at one attempt."
                    )
                _consume_preflight_receipt(
                    marker_path,
                    pce_receipt.receipt_id,
                    pce_receipt_hash,
                    policy_hash,
                )
            else:
                try:
                    verify_frozen_wp0_contracts()
                except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
                    raise PolicyVersionError(
                        f"Frozen WP0 contract chain verification failed before activation: {exc}"
                    ) from exc
                receipt, receipt_hash = _validate_preflight_receipt(
                    preflight_receipt_path,
                    workspace,
                    policy_id=config.policy_name,
                    version=version,
                    policy_hash=policy_hash,
                    active_version=active_version_before,
                    active_policy_bytes=policy_path.read_bytes(),
                )
                marker_path = _preflight_receipt_marker(workspace, receipt.receipt_id)
                if marker_path.exists():
                    raise PolicyVersionError("WP0 preflight receipt has already been consumed.")

                ledger = get_real_call_ledger(workspace_path=workspace)
                if ledger.max_calls < 1:
                    raise PolicyVersionError("WP0 provider-call budget is already disabled.")
                try:
                    constrained_budget = ledger.constrain_max_calls(1, require_empty=True)
                except (CallBudgetExceededError, CorruptedCallLedgerError) as exc:
                    raise PolicyVersionError(
                        f"WP0 call budget cannot be constrained: {exc}"
                    ) from exc
                if constrained_budget != 1:
                    raise PolicyVersionError(
                        "WP0 provider-call budget could not be fixed at one attempt."
                    )
                _consume_preflight_receipt(
                    marker_path,
                    receipt.receipt_id,
                    receipt_hash,
                    policy_hash,
                )

        if version != active_version_before:
            _replace_policy_file(policy_path, policy_bytes)
        active_version_after = _active_policy_version(
            workspace, payload_policy_id=config.policy_name
        )
        if active_version_after != version:
            raise PolicyVersionError("The activated policy does not match the requested version.")

    return PolicyVersionResult(
        policy_id=config.policy_name,
        version=version,
        payload_sha256=policy_hash,
        active_version_before=active_version_before,
        active_version_after=active_version_after,
        registered_new=False,
        activated=version != active_version_before,
    )


def _validate_workspace_path(workspace_path: Path) -> Path:
    workspace = workspace_path.expanduser().resolve()
    if not workspace.is_dir():
        raise PolicyVersionError(f"Workspace directory does not exist: {workspace}")
    if not (workspace / "state.sqlite3").is_file():
        raise PolicyVersionError("Workspace database is missing.")
    if not (workspace / "workspace.toml").is_file():
        raise PolicyVersionError("Workspace configuration is missing.")
    return workspace


def _read_policy_payload(payload_path: Path) -> tuple[bytes, str, str, str]:
    payload_file = payload_path.expanduser().resolve()
    try:
        payload_bytes = payload_file.read_bytes()
        payload_text = payload_bytes.decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise PolicyVersionError(f"Could not read a UTF-8 policy payload: {exc}") from exc
    policy_id = _validate_policy_bytes(payload_bytes)
    return payload_bytes, payload_text, hashlib.sha256(payload_bytes).hexdigest(), policy_id


def _validate_policy_bytes(payload: bytes, expected_policy_id: str | None = None) -> str:
    try:
        data = tomllib.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise PolicyVersionError(f"Policy payload is not valid UTF-8 TOML: {exc}") from exc

    policy_id = data.get("policy_name")
    if not isinstance(policy_id, str) or not policy_id.strip():
        raise PolicyVersionError("Policy payload must declare a non-empty policy_name.")
    if expected_policy_id is not None and policy_id != expected_policy_id:
        raise PolicyVersionError(
            f"Policy payload policy_name must match workspace policy '{expected_policy_id}'."
        )

    required = ("network_enabled", "api_spend_limit_usd", "max_external_calls")
    missing = [field for field in required if field not in data]
    if missing:
        raise PolicyVersionError(
            f"Policy payload is missing required fields: {', '.join(missing)}."
        )
    if type(data["network_enabled"]) is not bool:
        raise PolicyVersionError("Policy network_enabled must be a TOML boolean.")
    if type(data["max_external_calls"]) is not int or data["max_external_calls"] < 0:
        raise PolicyVersionError("Policy max_external_calls must be a non-negative integer.")
    spend = data["api_spend_limit_usd"]
    if not isinstance(spend, str):
        raise PolicyVersionError("Policy api_spend_limit_usd must be a decimal string.")
    try:
        parsed_spend = Decimal(spend)
    except InvalidOperation as exc:
        raise PolicyVersionError(
            "Policy api_spend_limit_usd must be a valid decimal string."
        ) from exc
    if not parsed_spend.is_finite() or parsed_spend < 0:
        raise PolicyVersionError("Policy api_spend_limit_usd must be finite and non-negative.")
    return policy_id


def _active_policy_version(workspace: Path, *, payload_policy_id: str) -> str:
    config = load_workspace_config(workspace)
    if config.policy_name != payload_policy_id:
        raise PolicyVersionError("Policy payload policy_name must match workspace policy.")
    policy_path = workspace / "config" / "policy.toml"
    if policy_path.is_symlink() or not policy_path.is_file():
        raise PolicyVersionError("The active policy path must be a regular file.")
    active_bytes = policy_path.read_bytes()
    active_hash = hashlib.sha256(active_bytes).hexdigest()
    active_policy_id = _validate_policy_bytes(active_bytes, config.policy_name)

    engine = create_sqlite_engine(workspace / "state.sqlite3")
    try:
        session_factory = get_session_factory(engine)
        with session_factory() as session:
            workspace_row = session.get(WorkspaceMetaModel, config.workspace_id)
            if workspace_row is None or workspace_row.active_policy_id != config.policy_name:
                raise PolicyVersionError("Workspace active policy metadata is inconsistent.")
            versions = session.scalars(
                select(PolicyVersionModel).where(PolicyVersionModel.policy_id == config.policy_name)
            ).all()
            matching = [row for row in versions if row.canonical_hash == active_hash]
            if len(matching) != 1:
                raise PolicyVersionError(
                    "The active policy file must match exactly one registered PolicyVersion."
                )
            row = matching[0]
            if row.payload_json.encode("utf-8") != active_bytes:
                raise PolicyVersionError(
                    "The active PolicyVersion payload bytes do not match its file."
                )
            _validate_policy_bytes(active_bytes, active_policy_id)
            return row.version
    finally:
        engine.dispose()


def _replace_policy_file(policy_path: Path, payload: bytes) -> None:
    mode = stat.S_IMODE(policy_path.stat().st_mode)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{policy_path.name}.", suffix=".tmp", dir=policy_path.parent
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary_path, mode)
        os.replace(temporary_path, policy_path)
    finally:
        temporary_path.unlink(missing_ok=True)
