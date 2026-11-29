"""Typed receipt artifacts for the one-time WP0 nonproduction activation gate."""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

_SHA256 = r"^[0-9a-f]{64}$"


class _PreflightModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class PreflightArtifactReference(_PreflightModel):
    """A bundle-relative artifact whose raw bytes are checked by the gate."""

    path: str = Field(min_length=1)
    sha256: str = Field(pattern=_SHA256)


class ForecastInputSnapshot(_PreflightModel):
    """One source with separate publication, server metadata, and retrieval times."""

    source_url: str = Field(min_length=1)
    artifact_path: str = Field(min_length=1)
    sha256: str = Field(pattern=_SHA256)
    source_publication_date: date | None
    http_last_modified_at: datetime | None
    retrieved_at: datetime


class ForecastInputArchiveManifest(_PreflightModel):
    """Manifest of the exact source bytes permitted in the forecast prompt."""

    schema_version: Literal["mvp-0.4.wp0.forecast-input-archive.v2"]
    items: list[ForecastInputSnapshot] = Field(min_length=1)


class ReviewedOfficialSource(_PreflightModel):
    """Official source bytes inspected for schedule or outcome status."""

    source_url: str = Field(min_length=1)
    artifact_path: str = Field(min_length=1)
    sha256: str = Field(pattern=_SHA256)
    retrieved_at: datetime


class CallTimeReviewRecord(_PreflightModel):
    """Separate review record for the post-cutoff FOMC schedule/outcome check."""

    schema_version: Literal["mvp-0.4.wp0.call-time-review.v1"]
    reviewer_id: str = Field(min_length=1)
    reviewed_at: datetime
    execution_contract_sha256: str = Field(pattern=_SHA256)
    evaluation_contract_sha256: str = Field(pattern=_SHA256)
    verdict: Literal["PASS"]
    meeting_schedule_unchanged: Literal[True]
    outcome_unpublished: Literal[True]
    schedule_source: ReviewedOfficialSource
    outcome_source: ReviewedOfficialSource


class WP0IdentityGateAcceptanceRecord(_PreflightModel):
    """Independent acceptance token for the frozen v5 identity/source/policy snapshot."""

    schema_version: Literal["mvp-0.4.wp0.identity-gate-acceptance.v1"]
    record_id: str = Field(min_length=1)
    reviewer_id: str = Field(min_length=1)
    decision: Literal["PENDING", "REJECTED", "ACCEPTED"]
    reviewed_at: datetime
    review_evidence_report_sha256: str = Field(pattern=_SHA256)
    review_evidence_manifest_sha256: str = Field(pattern=_SHA256)
    execution_v5_sha256: str = Field(pattern=_SHA256)
    identity_reconciliation_sha256: str = Field(pattern=_SHA256)
    registration_v1_sha256: str = Field(pattern=_SHA256)
    evaluation_contract_sha256: str = Field(pattern=_SHA256)
    threshold_evidence_sha256: str = Field(pattern=_SHA256)
    cohort_manifest_sha256: str = Field(pattern=_SHA256)
    candidate_freeze_sha256: str = Field(pattern=_SHA256)
    preregistration_attestation_sha256: str = Field(pattern=_SHA256)
    policy_payload_sha256: str = Field(pattern=_SHA256)
    call_authorization_sha256: str = Field(pattern=_SHA256)
    workspace_id: str = Field(min_length=1)
    allowed_source_urls: list[str] = Field(min_length=1)
    provider_call_authorized: Literal[False]
    full_wp0_accepted: Literal[False]


class WP0ActivationPreflightReceipt(_PreflightModel):
    """One-use authorization receipt for activating the frozen WP0 policy."""

    schema_version: Literal["mvp-0.4.wp0.activation-preflight-receipt.v1"]
    receipt_id: UUID
    evaluation_target_id: Literal["wp0-nonproduction-forecast-calibration-01"]
    workspace_id: str = Field(min_length=1)
    issued_at: datetime
    expires_at: datetime
    execution_contract_sha256: str = Field(pattern=_SHA256)
    evaluation_contract_sha256: str = Field(pattern=_SHA256)
    preregistration_attestation_sha256: str = Field(pattern=_SHA256)
    call_authorization_sha256: str = Field(pattern=_SHA256)
    policy_id: Literal["mvp-0.4-wp0-nonproduction-eval"]
    policy_version: Literal["1.1"]
    policy_payload_sha256: str = Field(pattern=_SHA256)
    expected_active_policy_version: Literal["1.0"]
    expected_active_policy_sha256: str = Field(pattern=_SHA256)
    forecast_cutoff: datetime
    prior_provider_attempts: int = Field(ge=0)
    input_archive_manifest: PreflightArtifactReference
    call_time_review: PreflightArtifactReference
    identity_gate_acceptance: PreflightArtifactReference
    cline_catalog: PreflightArtifactReference
    cline_catalog_endpoint: Literal["https://api.cline.bot/api/v1/ai/cline/recommended-models"]
    cline_catalog_model_id: Literal["cline-free/deepseek-v4.1-flash"]
    cline_catalog_retrieved_at: datetime
