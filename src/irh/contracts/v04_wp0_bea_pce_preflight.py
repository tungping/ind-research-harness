"""Typed, one-attempt preflight artifacts for the WP0 BEA PCE candidate."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

_SHA256 = r"^[0-9a-f]{64}$"
_CUTOFF = datetime.fromisoformat("2026-09-29T23:59:59+08:00")
_DEADLINE = datetime.fromisoformat("2026-09-30T19:30:00+08:00")


class _PCEPreflightModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class PCEArtifactReference(_PCEPreflightModel):
    """Bundle-relative evidence file whose raw bytes are hash-checked by the gate."""

    path: str = Field(min_length=1)
    sha256: str = Field(pattern=_SHA256)


class WP0BEAPCEInputArchiveItem(_PCEPreflightModel):
    """One allowlisted, byte-verified input and its reviewable derivatives."""

    evidence_id: Literal["E1", "E2", "E3"]
    source_url: Literal[
        "https://www.bea.gov/news/2026/personal-income-and-outlays-july-2026",
        "https://www.bls.gov/news.release/archives/ppi_09102026.htm",
        "https://www.bls.gov/news.release/archives/cpi_09112026.htm",
    ]
    role: str = Field(min_length=1)
    raw_source: PCEArtifactReference
    response_headers: PCEArtifactReference
    excerpt: PCEArtifactReference
    retrieved_at: datetime
    http_last_modified_at: datetime | None = None

    @model_validator(mode="after")
    def validate_timestamps(self) -> WP0BEAPCEInputArchiveItem:
        if self.retrieved_at.tzinfo is None or self.retrieved_at.utcoffset() is None:
            raise ValueError("PCE input retrieved_at must be timezone-aware")
        if self.http_last_modified_at is not None and (
            self.http_last_modified_at.tzinfo is None
            or self.http_last_modified_at.utcoffset() is None
        ):
            raise ValueError("PCE input HTTP Last-Modified must be timezone-aware")
        return self


class WP0BEAPCEInputArchiveManifest(_PCEPreflightModel):
    """Exactly the three official sources allowed by the PCE candidate."""

    schema_version: Literal["mvp-0.4.wp0.bea-pce-input-archive.v2"]
    sample_id: Literal["wp0-np-bea-pce-2026-08-mom-01"]
    event_group_id: Literal["us-bea-pce-2026-08-price-index-release"]
    cutoff_at: datetime
    items: list[WP0BEAPCEInputArchiveItem] = Field(min_length=3, max_length=3)

    @model_validator(mode="after")
    def validate_archive(self) -> WP0BEAPCEInputArchiveManifest:
        cutoff = _CUTOFF
        if self.cutoff_at != cutoff:
            raise ValueError("PCE input archive cutoff must match the frozen candidate cutoff")
        if self.cutoff_at.tzinfo is None or self.cutoff_at.utcoffset() is None:
            raise ValueError("PCE input archive cutoff must be timezone-aware")
        by_id = {item.evidence_id: item for item in self.items}
        if set(by_id) != {"E1", "E2", "E3"}:
            raise ValueError("PCE input archive must contain exactly E1, E2, and E3")
        expected_urls = {
            "E1": "https://www.bea.gov/news/2026/personal-income-and-outlays-july-2026",
            "E2": "https://www.bls.gov/news.release/archives/ppi_09102026.htm",
            "E3": "https://www.bls.gov/news.release/archives/cpi_09112026.htm",
        }
        if any(item.source_url != expected_urls[item.evidence_id] for item in self.items):
            raise ValueError("PCE input archive source URLs do not match the frozen allowlist")
        if any(item.retrieved_at > cutoff for item in self.items):
            raise ValueError("PCE input archive contains a source retrieved after the cutoff")
        if any(
            item.http_last_modified_at is not None
            and item.http_last_modified_at > item.retrieved_at
            for item in self.items
        ):
            raise ValueError("PCE input HTTP Last-Modified metadata postdates retrieval")
        return self


class WP0BEAPCECallAuthorization(_PCEPreflightModel):
    """Owner-authored, exact-package authorization for at most one CLI process."""

    schema_version: Literal["mvp-0.4.wp0.bea-pce-call-authorization.v1"]
    authorization_id: str = Field(min_length=1)
    authorized_at: datetime
    expires_at: datetime
    execution_contract_sha256: str = Field(pattern=_SHA256)
    evaluation_contract_sha256: str = Field(pattern=_SHA256)
    cohort_manifest_sha256: str = Field(pattern=_SHA256)
    threshold_evidence_sha256: str = Field(pattern=_SHA256)
    pre_result_attestation_sha256: str = Field(pattern=_SHA256)
    candidate_freeze_sha256: str = Field(pattern=_SHA256)
    owner_decision_sha256: str = Field(pattern=_SHA256)
    input_archive_manifest_sha256: str = Field(pattern=_SHA256)
    implementation_bundle_sha256: str = Field(pattern=_SHA256)
    workspace_identity_sha256: str = Field(pattern=_SHA256)
    call_time_review_sha256: str = Field(pattern=_SHA256)
    cline_catalog_sha256: str = Field(pattern=_SHA256)
    provider: Literal["cline"]
    model_id: Literal["cline-free/deepseek-v4.1-flash"]
    maximum_irh_to_cline_cli_processes: Literal[1]
    irh_retry_or_fallback: Literal[False]
    decision: Literal["AUTHORIZE_ONE_PROCESS"]

    @model_validator(mode="after")
    def validate_window(self) -> WP0BEAPCECallAuthorization:
        if self.authorized_at.tzinfo is None or self.authorized_at.utcoffset() is None:
            raise ValueError("owner call authorization timestamp must be timezone-aware")
        if self.expires_at.tzinfo is None or self.expires_at.utcoffset() is None:
            raise ValueError("owner call authorization expiry must be timezone-aware")
        if not (_CUTOFF <= self.authorized_at < _DEADLINE):
            raise ValueError(
                "owner call authorization must be issued after cutoff and before deadline"
            )
        if self.expires_at <= self.authorized_at or self.expires_at > _DEADLINE:
            raise ValueError("owner call authorization expiry must fall within the frozen window")
        return self


class WP0BEAPCECallTimeReview(_PCEPreflightModel):
    """Captured official schedule/outcome review performed immediately before activation."""

    schema_version: Literal["mvp-0.4.wp0.bea-pce-call-time-review.v1"]
    reviewer_id: str = Field(min_length=1)
    reviewed_at: datetime
    execution_contract_sha256: str = Field(pattern=_SHA256)
    evaluation_contract_sha256: str = Field(pattern=_SHA256)
    verdict: Literal["PASS"]
    schedule_unchanged: Literal[True]
    outcome_unpublished: Literal[True]
    schedule_source: PCEArtifactReference
    outcome_source: PCEArtifactReference

    @model_validator(mode="after")
    def validate_review_time(self) -> WP0BEAPCECallTimeReview:
        if self.reviewed_at.tzinfo is None or self.reviewed_at.utcoffset() is None:
            raise ValueError("call-time review must be timezone-aware")
        if not (_CUTOFF <= self.reviewed_at < _DEADLINE):
            raise ValueError("call-time review must be after cutoff and before deadline")
        return self


class WP0BEAClineCatalogEvidence(_PCEPreflightModel):
    """Exact model membership captured from Cline's official catalog."""

    schema_version: Literal["mvp-0.4.wp0.cline-free-catalog-evidence.v1"]
    endpoint: Literal["https://api.cline.bot/api/v1/ai/cline/recommended-models"]
    retrieved_at: datetime
    artifact: PCEArtifactReference
    model_id: Literal["cline-free/deepseek-v4.1-flash"]
    listed_as_free: Literal[True]

    @model_validator(mode="after")
    def validate_retrieval_time(self) -> WP0BEAClineCatalogEvidence:
        if self.retrieved_at.tzinfo is None or self.retrieved_at.utcoffset() is None:
            raise ValueError("Cline catalog retrieval timestamp must be timezone-aware")
        if not (_CUTOFF <= self.retrieved_at < _DEADLINE):
            raise ValueError("Cline catalog evidence must be current to the frozen attempt window")
        return self


class WP0BEAPCEOneShotReceipt(_PCEPreflightModel):
    """One exact-package receipt consumed by policy activation and the PCE attempt."""

    schema_version: Literal["mvp-0.4.wp0.bea-pce-one-shot-receipt.v1"]
    receipt_id: UUID
    evaluation_target_id: Literal["wp0-nonproduction-forecast-calibration-01"]
    workspace_id: UUID
    issued_at: datetime
    expires_at: datetime
    execution_contract_sha256: str = Field(pattern=_SHA256)
    evaluation_contract_sha256: str = Field(pattern=_SHA256)
    cohort_manifest_sha256: str = Field(pattern=_SHA256)
    threshold_evidence_sha256: str = Field(pattern=_SHA256)
    pre_result_attestation_sha256: str = Field(pattern=_SHA256)
    candidate_freeze_sha256: str = Field(pattern=_SHA256)
    owner_decision_sha256: str = Field(pattern=_SHA256)
    workspace_identity_sha256: str = Field(pattern=_SHA256)
    input_archive_manifest: PCEArtifactReference
    implementation_bundle_sha256: str = Field(pattern=_SHA256)
    call_authorization: PCEArtifactReference
    call_time_review: PCEArtifactReference
    cline_catalog: PCEArtifactReference
    policy_id: Literal["mvp-0.4-wp0-nonproduction-eval"]
    policy_version: Literal["1.1"]
    policy_payload_sha256: str = Field(pattern=_SHA256)
    expected_active_policy_version: Literal["1.0"]
    expected_active_policy_sha256: str = Field(pattern=_SHA256)
    prior_provider_process_attempts: Literal[0]
    provider: Literal["cline"]
    model_id: Literal["cline-free/deepseek-v4.1-flash"]
    maximum_irh_to_cline_cli_processes: Literal[1]
    irh_retry_or_fallback: Literal[False]

    @model_validator(mode="after")
    def validate_receipt_window(self) -> WP0BEAPCEOneShotReceipt:
        if self.issued_at.tzinfo is None or self.issued_at.utcoffset() is None:
            raise ValueError("PCE receipt issued_at must be timezone-aware")
        if self.expires_at.tzinfo is None or self.expires_at.utcoffset() is None:
            raise ValueError("PCE receipt expires_at must be timezone-aware")
        if not (_CUTOFF <= self.issued_at < _DEADLINE):
            raise ValueError("PCE receipt must be issued inside the frozen attempt window")
        if self.expires_at <= self.issued_at or self.expires_at > _DEADLINE:
            raise ValueError("PCE receipt expiry must be after issue and no later than deadline")
        if self.expires_at - self.issued_at > timedelta(minutes=15):
            raise ValueError("PCE receipt may remain valid for at most 15 minutes")
        return self
