"""Unit tests for canonical object models and state diff serialization."""

import pytest
from pydantic import ValidationError

from irh.contracts.canonical import (
    CanonicalLink,
    CanonicalRevision,
    ClaimPayload,
    ClaimType,
    ConfidenceLevel,
    EvidencePayload,
    LinkRelation,
    ObjectKind,
    ThesisPayload,
    ValidityStatus,
)
from irh.contracts.diff import (
    CreateRevisionOp,
    StateDiff,
)
from irh.domain.common import NumericFact


def test_canonical_revision_payload_validation() -> None:
    # Valid Claim payload
    claim_payload = ClaimPayload(
        claim_type=ClaimType.FACT,
        subject="ComputeCo-A",
        statement="Server accelerator revenue reached $1.2B in Q2.",
    )
    rev = CanonicalRevision(
        object_id="claim-001",
        revision=1,
        kind=ObjectKind.CLAIM,
        topic_id="semiconductors-chips-memory",
        validity=ValidityStatus.ACTIVE,
        confidence=ConfidenceLevel.HIGH,
        payload=claim_payload.model_dump(),
        search_text="ComputeCo-A server accelerator revenue",
    )
    assert rev.kind == ObjectKind.CLAIM
    assert rev.payload["claim_type"] == "fact"

    # Mismatched payload (Thesis payload passed for a Claim kind)
    thesis_payload = ThesisPayload(
        statement="HBM supply will remain constrained through 2026.",
        hypothesis="Accelerator demand outpaces HBM3e packaging capacity.",
    )
    with pytest.raises(ValidationError):
        CanonicalRevision(
            object_id="claim-002",
            revision=1,
            kind=ObjectKind.CLAIM,
            topic_id="semiconductors-chips-memory",
            payload=thesis_payload.model_dump(),
        )


def test_canonical_link_forbids_self_link() -> None:
    with pytest.raises(ValidationError, match="Self-referential link forbidden"):
        CanonicalLink(
            owner_id="claim-001",
            owner_revision=1,
            target_id="claim-001",
            target_revision=1,
            relation=LinkRelation.SUPPORTS,
            rationale="A claim cannot support itself",
        )


def test_state_diff_hash_is_deterministic() -> None:
    ev_payload = EvidencePayload(
        snapshot_id="snap-001",
        locator="p1",
        extracted_text="Accelerator shipments reached 250k units.",
        numeric_facts=[NumericFact(raw_text="250k units", value="250000", unit="units")],
    )
    rev = CanonicalRevision(
        object_id="ev-001",
        revision=1,
        kind=ObjectKind.EVIDENCE,
        topic_id="semiconductors-chips-memory",
        payload=ev_payload.model_dump(),
    )
    diff1 = StateDiff(
        diff_id="diff-100",
        topic_id="semiconductors-chips-memory",
        base_state_version=0,
        policy_version="mvp-0.1-offline",
        idempotency_key="key-100",
        operations=[CreateRevisionOp(revision=rev)],
        reason="Initial evidence ingestion",
    )
    diff2 = StateDiff(
        diff_id="diff-100",
        topic_id="semiconductors-chips-memory",
        base_state_version=0,
        policy_version="mvp-0.1-offline",
        idempotency_key="key-100",
        operations=[CreateRevisionOp(revision=rev)],
        reason="Initial evidence ingestion",
    )
    assert diff1.canonical_hash() == diff2.canonical_hash()
    assert len(diff1.canonical_hash()) == 64
