"""W4 batch, deduplication, provenance, and triage contracts."""

from __future__ import annotations

import hashlib
import json
from enum import StrEnum

from pydantic import ConfigDict, Field, field_validator, model_validator

from irh.contracts.automation import AutomationContract, FetchResultClass, _utc_timestamp
from irh.contracts.triage import TriageAction

DEDUP_POLICY_VERSION = "w4-dedup-policy-v2"
DEDUP_ALGORITHM_VERSION = "char-ngram-simhash-jaccard-v1"
DEDUP_SCORE_COMPOSITION = "mean(jaccard,simhash_hamming_similarity)"
DEDUP_NORMALIZATION_VERSION = "nfkc-casefold-whitespace-v1"


class BatchStatus(StrEnum):
    """Terminal classification for one W4 batch."""

    EMPTY = "empty"
    NO_CHANGE = "no_change"
    COMPLETED = "completed"
    PARTIAL = "partial"
    FAILED = "failed"


class BatchItemState(StrEnum):
    """Durable lifecycle of one batch input."""

    QUEUED = "queued"
    DEFERRED = "deferred"
    PROCESSED = "processed"
    EXACT_DUPLICATE = "exact_duplicate"
    NO_CHANGE = "no_change"
    FAILED = "failed"
    PARTIAL = "partial"


class DedupRelation(StrEnum):
    """A candidate relationship, never a semantic assertion."""

    EXACT_DUPLICATE = "exact_duplicate"
    NEAR_DUPLICATE = "near_duplicate"


class ProvenanceRelation(StrEnum):
    """Explicitly separated source/provenance relationships."""

    NONE = "none"
    SAME_SITE_UPDATE = "same_site_update"
    CROSS_SITE_REPOST = "cross_site_repost"
    EXPLICIT_ATTRIBUTION = "explicit_attribution"
    POSSIBLE_SYNDICATION = "possible_syndication"


class TriageDispatchState(StrEnum):
    """Whether a triage decision was safely handed to an existing pipeline."""

    AUTO_TERMINAL = "auto_terminal"
    PENDING_DOWNSTREAM = "pending_downstream"
    DISPATCHING = "dispatching"
    PENDING_RECONCILIATION = "pending_reconciliation"
    DISPATCHED = "dispatched"
    REJECTED = "rejected"


class BatchQuota(AutomationContract):
    """Hard per-batch limits persisted with the batch control row."""

    max_url_count: int = Field(default=100, ge=1)
    max_total_bytes: int = Field(default=50_000_000, ge=1)
    max_active_seconds: int = Field(default=3_600, ge=1)
    max_downstream_research_count: int = Field(default=10, ge=0)


class DedupPolicy(AutomationContract):
    """Immutable policy inputs used by the W4 candidate graph."""

    policy_version: str = Field(default=DEDUP_POLICY_VERSION, min_length=1, max_length=128)
    algorithm_version: str = Field(default=DEDUP_ALGORITHM_VERSION, min_length=1, max_length=128)
    threshold: float = Field(default=0.82, ge=0.0, le=1.0)
    ngram_size: int = Field(default=3, ge=1, le=64)
    score_composition: str = Field(default=DEDUP_SCORE_COMPOSITION, min_length=1, max_length=128)
    normalization_version: str = Field(
        default=DEDUP_NORMALIZATION_VERSION, min_length=1, max_length=128
    )

    def canonical_json(self) -> str:
        return json.dumps(
            self.model_dump(mode="json"),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )

    def compute_hash(self) -> str:
        return hashlib.sha256(self.canonical_json().encode("utf-8")).hexdigest()


class BatchInput(AutomationContract):
    """One already acquired source item entering the deterministic W4 pipeline."""

    source_id: str = Field(min_length=1)
    publisher: str = Field(default="unknown", min_length=1, max_length=256)
    source_type: str = Field(default="html", min_length=1, max_length=32)
    url: str = Field(min_length=1, max_length=2048)
    title: str = Field(default="", max_length=512)
    extracted_text: str = Field(default="", max_length=2_000_000)
    raw_content: bytes = Field(default=b"", max_length=20_000_000)
    content_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    retention_policy: str = Field(default="default", min_length=1, max_length=64)
    locator: str = Field(default="body", min_length=1, max_length=512)
    published_at: str
    available_at: str | None = None
    canonical_link: str | None = Field(default=None, max_length=2048)
    attribution_source_id: str | None = Field(default=None, max_length=256)
    result_class: FetchResultClass = FetchResultClass.SUCCESS
    error_code: str | None = Field(default=None, max_length=128)
    active_seconds: int = Field(default=0, ge=0)

    _validate_timestamps = field_validator("published_at", "available_at")(_utc_timestamp)

    @model_validator(mode="after")
    def validate_result_payload(self) -> BatchInput:
        if self.result_class is FetchResultClass.SUCCESS:
            if self.retention_policy == "metadata_hash_only":
                if self.raw_content or self.extracted_text:
                    raise ValueError("metadata-only batch input must not contain source body")
                if self.content_sha256 is None:
                    raise ValueError("metadata-only batch input requires content_sha256")
            elif not self.raw_content:
                raise ValueError("successful batch input requires raw_content")
        if self.result_class is FetchResultClass.FAILED and not self.error_code:
            raise ValueError("failed batch input requires error_code")
        if self.canonical_link is not None and not self.canonical_link.strip():
            raise ValueError("canonical_link must not be blank")
        return self


class BatchRun(AutomationContract):
    """Durable W4 batch summary and quota ledger."""

    model_config = ConfigDict(extra="forbid")

    batch_id: str = Field(min_length=1)
    window_id: str = Field(min_length=1)
    status: BatchStatus = BatchStatus.EMPTY
    quotas: BatchQuota = Field(default_factory=BatchQuota)
    dedup_policy: DedupPolicy = Field(default_factory=DedupPolicy)
    url_count: int = Field(default=0, ge=0)
    total_bytes: int = Field(default=0, ge=0)
    active_seconds: int = Field(default=0, ge=0)
    downstream_research_count: int = Field(default=0, ge=0)
    candidate_count: int = Field(default=0, ge=0)
    exact_duplicate_count: int = Field(default=0, ge=0)
    near_duplicate_group_count: int = Field(default=0, ge=0)
    success_count: int = Field(default=0, ge=0)
    failed_count: int = Field(default=0, ge=0)
    deferred_count: int = Field(default=0, ge=0)
    no_change_count: int = Field(default=0, ge=0)
    independent_source_count: int = Field(default=0, ge=0)
    created_at: str
    updated_at: str

    _validate_timestamps = field_validator("created_at", "updated_at")(_utc_timestamp)


class BatchItemRecord(AutomationContract):
    """Persisted output of the W4 ordered pipeline for one input."""

    item_id: str = Field(min_length=1)
    batch_id: str = Field(min_length=1)
    source_id: str = Field(min_length=1)
    url: str
    canonical_url: str
    http_cache_identity: str
    title: str = ""
    locator: str = Field(min_length=1)
    raw_sha256: str | None = None
    extracted_sha256: str | None = None
    raw_artifact_hash: str | None = None
    extracted_artifact_hash: str | None = None
    snapshot_id: str | None = None
    observation_id: str | None = None
    state: BatchItemState
    result_class: FetchResultClass
    byte_size: int = Field(default=0, ge=0)
    active_seconds: int = Field(default=0, ge=0)
    dedup_representative: bool = False
    deferred_reason: str | None = None
    error_code: str | None = None
    provenance_group_id: str | None = None
    created_at: str
    updated_at: str

    _validate_timestamps = field_validator("created_at", "updated_at")(_utc_timestamp)


class DedupCandidateRecord(AutomationContract):
    """Persisted exact/near candidate with explicit anti-assertion flags."""

    candidate_id: str = Field(min_length=1)
    batch_item_id: str = Field(min_length=1)
    matched_item_id: str = Field(min_length=1)
    relation: DedupRelation
    score: float = Field(ge=0.0, le=1.0)
    threshold: float = Field(ge=0.0, le=1.0)
    algorithm_version: str = Field(min_length=1, max_length=128)
    candidate_group_id: str = Field(min_length=1)
    same_fact_asserted: bool = False
    same_event_asserted: bool = False
    counts_as_independent_source: bool = False
    created_at: str

    _validate_timestamp = field_validator("created_at")(_utc_timestamp)

    @model_validator(mode="after")
    def candidate_is_not_assertion(self) -> DedupCandidateRecord:
        if self.same_fact_asserted or self.same_event_asserted or self.counts_as_independent_source:
            raise ValueError("dedup candidate cannot assert fact, event, or independent source")
        if self.relation is DedupRelation.EXACT_DUPLICATE and self.score != 1.0:
            raise ValueError("exact duplicate candidate must have score 1.0")
        return self


class ProvenanceGroupRecord(AutomationContract):
    """Persisted source relationship classification with an explanation."""

    group_id: str = Field(min_length=1)
    batch_item_id: str = Field(min_length=1)
    source_id: str = Field(min_length=1)
    relation: ProvenanceRelation
    related_source_id: str | None = None
    canonical_url: str
    canonical_link: str | None = None
    attribution_source_id: str | None = None
    rationale: str = Field(min_length=1, max_length=512)
    algorithm_version: str = Field(min_length=1, max_length=128)
    created_at: str

    _validate_timestamp = field_validator("created_at")(_utc_timestamp)


class TriageRecord(AutomationContract):
    """Versioned, explainable W4 triage decision."""

    decision_id: str = Field(min_length=1)
    batch_item_id: str = Field(min_length=1)
    observation_id: str = Field(min_length=1)
    action: TriageAction
    rule_id: str = Field(min_length=1, max_length=128)
    rule_version: str = Field(min_length=1, max_length=128)
    input_digest: str = Field(min_length=1, max_length=128)
    reason: str = Field(min_length=1, max_length=512)
    dispatch_state: TriageDispatchState
    dispatch_key: str = Field(min_length=1, max_length=256)
    downstream_run_id: str | None = None
    created_at: str

    _validate_timestamp = field_validator("created_at")(_utc_timestamp)


class BatchProcessResult(AutomationContract):
    """Stable result returned by one idempotent W4 batch pass."""

    batch: BatchRun
    items: list[BatchItemRecord] = Field(default_factory=list)
    candidates: list[DedupCandidateRecord] = Field(default_factory=list)
    provenance_groups: list[ProvenanceGroupRecord] = Field(default_factory=list)
    triage: list[TriageRecord] = Field(default_factory=list)
    stage_trace: dict[str, list[str]] = Field(default_factory=dict)
