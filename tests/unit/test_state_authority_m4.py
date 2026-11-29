"""Unit tests for M-4 StateAuthority retraction validation, closure filtering, and historical explain isolation."""

from __future__ import annotations

from pathlib import Path

import pytest

from irh.application.state_authority import StateAuthority, StateAuthorityError
from irh.application.workspace import init_workspace
from irh.contracts.canonical import (
    CanonicalLink,
    CanonicalRevision,
    ClaimPayload,
    ClaimType,
    EvidencePayload,
    LinkRelation,
    ObjectKind,
    ValidityStatus,
)
from irh.contracts.diff import (
    CommitDisposition,
    CreateRevisionOp,
    RetractOp,
    StateDiff,
)
from irh.domain.common import WorkspaceMode
from irh.ports.clock import SimulatedClock


def _make_claim(object_id: str, revision: int, statement: str) -> CanonicalRevision:
    return CanonicalRevision(
        object_id=object_id,
        revision=revision,
        kind=ObjectKind.CLAIM,
        topic_id="semiconductors-chips-memory",
        payload=ClaimPayload(
            claim_type=ClaimType.FACT,
            subject="CoWoS",
            statement=statement,
        ).model_dump(),
    )


def _make_evidence(object_id: str, revision: int, text: str) -> CanonicalRevision:
    return CanonicalRevision(
        object_id=object_id,
        revision=revision,
        kind=ObjectKind.EVIDENCE,
        topic_id="semiconductors-chips-memory",
        payload=EvidencePayload(
            snapshot_id="snap-m4-001",
            locator="p.1",
            extracted_text=text,
        ).model_dump(),
    )


def test_retract_op_rejects_wrong_target_revision_and_double_retraction(tmp_path: Path) -> None:
    ws_path = tmp_path / "ws_retract_val"
    clock = SimulatedClock("2026-10-01T00:00:00Z")
    init_workspace(ws_path, mode=WorkspaceMode.OFFLINE, clock=clock)
    auth = StateAuthority(ws_path, clock=clock)
    try:
        # Commit v1: claim-1 r1
        d1 = StateDiff(
            diff_id="d1",
            topic_id="semiconductors-chips-memory",
            base_state_version=0,
            policy_version="mvp-0.1-offline",
            idempotency_key="idem-d1",
            operations=[CreateRevisionOp(revision=_make_claim("claim-1", 1, "Initial claim"))],
        )
        assert auth.submit_diff(d1).disposition == CommitDisposition.COMMITTED

        # Commit v2: claim-1 r2 (superseded/updated active revision)
        d2 = StateDiff(
            diff_id="d2",
            topic_id="semiconductors-chips-memory",
            base_state_version=1,
            policy_version="mvp-0.1-offline",
            idempotency_key="idem-d2",
            operations=[CreateRevisionOp(revision=_make_claim("claim-1", 2, "Updated claim"))],
        )
        assert auth.submit_diff(d2).disposition == CommitDisposition.COMMITTED

        # Attempting RetractOp with stale target_revision=1 must fail
        stale_retract = StateDiff(
            diff_id="d-stale-rev",
            topic_id="semiconductors-chips-memory",
            base_state_version=2,
            policy_version="mvp-0.1-offline",
            idempotency_key="idem-stale-rev",
            operations=[
                RetractOp(object_id="claim-1", target_revision=1, reason="Stale target rev")
            ],
        )
        with pytest.raises(StateAuthorityError, match="latest revision is 2"):
            auth.submit_diff(stale_retract)

        # State version must remain 2 after rollback
        assert auth.get_current_state_version() == 2

        # Valid retraction targeting latest revision=2 succeeds -> state v3, claim-1 at r3 RETRACTED
        valid_retract = StateDiff(
            diff_id="d-valid-ret",
            topic_id="semiconductors-chips-memory",
            base_state_version=2,
            policy_version="mvp-0.1-offline",
            idempotency_key="idem-valid-ret",
            operations=[RetractOp(object_id="claim-1", target_revision=2, reason="Withdrawn")],
        )
        out = auth.submit_diff(valid_retract)
        assert out.disposition == CommitDisposition.COMMITTED
        assert out.resulting_state_version == 3

        # Re-retraction via RetractOp (even matching latest revision=3) must fail
        double_retract = StateDiff(
            diff_id="d-double-ret",
            topic_id="semiconductors-chips-memory",
            base_state_version=3,
            policy_version="mvp-0.1-offline",
            idempotency_key="idem-double-ret",
            operations=[RetractOp(object_id="claim-1", target_revision=3, reason="Again")],
        )
        with pytest.raises(StateAuthorityError, match="already retracted"):
            auth.submit_diff(double_retract)

        # compute_retraction_closure on already retracted object must also fail
        with pytest.raises(StateAuthorityError, match="already retracted"):
            auth.compute_retraction_closure("claim-1", reason="Again via closure")
    finally:
        auth.close()


def test_compute_retraction_closure_ignores_contradicts_and_superseded_revision_links(
    tmp_path: Path,
) -> None:
    ws_path = tmp_path / "ws_closure_filter"
    clock = SimulatedClock("2026-10-01T00:00:00Z")
    init_workspace(ws_path, mode=WorkspaceMode.OFFLINE, clock=clock)
    auth = StateAuthority(ws_path, clock=clock)
    try:
        # v1:
        # - ev-a (r1)
        # - claim-a (r1) SUPPORTS ev-a (r1)
        # - claim-b (r1) CONTRADICTS claim-a (r1)  -> must NOT be marked NEEDS_REVIEW when claim-a is retracted
        # - claim-c (r1) SUPPORTS claim-a (r1)     -> will later drop dependency in r2
        # - claim-d (r1) SUPPORTS claim-a (r1)     -> remains dependent at active r1
        d1 = StateDiff(
            diff_id="d1",
            topic_id="semiconductors-chips-memory",
            base_state_version=0,
            policy_version="mvp-0.1-offline",
            idempotency_key="idem-closure-1",
            operations=[
                CreateRevisionOp(revision=_make_evidence("ev-a", 1, "Source quote A")),
                CreateRevisionOp(
                    revision=_make_claim("claim-a", 1, "Claim A"),
                    links=[
                        CanonicalLink(
                            owner_id="claim-a",
                            owner_revision=1,
                            target_id="ev-a",
                            target_revision=1,
                            relation=LinkRelation.SUPPORTS,
                            rationale="Supported by ev-a",
                        )
                    ],
                ),
                CreateRevisionOp(
                    revision=_make_claim("claim-b", 1, "Claim B contradicting A"),
                    links=[
                        CanonicalLink(
                            owner_id="claim-b",
                            owner_revision=1,
                            target_id="claim-a",
                            target_revision=1,
                            relation=LinkRelation.CONTRADICTS,
                            rationale="Contradicts claim A",
                        )
                    ],
                ),
                CreateRevisionOp(
                    revision=_make_claim("claim-c", 1, "Claim C initially depending on A"),
                    links=[
                        CanonicalLink(
                            owner_id="claim-c",
                            owner_revision=1,
                            target_id="claim-a",
                            target_revision=1,
                            relation=LinkRelation.SUPPORTS,
                            rationale="Initially depended on A",
                        )
                    ],
                ),
                CreateRevisionOp(
                    revision=_make_claim("claim-d", 1, "Claim D actively depending on A"),
                    links=[
                        CanonicalLink(
                            owner_id="claim-d",
                            owner_revision=1,
                            target_id="claim-a",
                            target_revision=1,
                            relation=LinkRelation.SUPPORTS,
                            rationale="Actively depends on A",
                        )
                    ],
                ),
            ],
        )
        assert auth.submit_diff(d1).disposition == CommitDisposition.COMMITTED

        # v2: claim-c is updated to r2 and now depends only on ev-a (NOT claim-a)
        d2 = StateDiff(
            diff_id="d2",
            topic_id="semiconductors-chips-memory",
            base_state_version=1,
            policy_version="mvp-0.1-offline",
            idempotency_key="idem-closure-2",
            operations=[
                CreateRevisionOp(
                    revision=_make_claim("claim-c", 2, "Claim C updated without claim-a"),
                    links=[
                        CanonicalLink(
                            owner_id="claim-c",
                            owner_revision=2,
                            target_id="ev-a",
                            target_revision=1,
                            relation=LinkRelation.SUPPORTS,
                            rationale="Now grounded directly on ev-a",
                        )
                    ],
                )
            ],
        )
        assert auth.submit_diff(d2).disposition == CommitDisposition.COMMITTED

        # Compute retraction closure for claim-a:
        # Only claim-a (RetractOp) and claim-d (CreateRevisionOp -> NEEDS_REVIEW) should be affected.
        # claim-b (CONTRADICTS) and claim-c (only r1 had link, r2 removed it) must NOT be affected.
        closure_diff = auth.compute_retraction_closure("claim-a", reason="Claim A invalidated")
        affected_rev_ids = {
            op.revision.object_id
            for op in closure_diff.operations
            if isinstance(op, CreateRevisionOp)
        }
        assert affected_rev_ids == {"claim-d"}

        out = auth.submit_diff(closure_diff)
        assert out.disposition == CommitDisposition.COMMITTED

        state_v3 = {o.object_id: o for o in auth.get_current_state()}
        assert state_v3["claim-a"].validity == ValidityStatus.RETRACTED
        assert state_v3["claim-d"].validity == ValidityStatus.NEEDS_REVIEW
        assert state_v3["claim-b"].validity == ValidityStatus.ACTIVE
        assert state_v3["claim-c"].validity == ValidityStatus.ACTIVE
    finally:
        auth.close()


def test_explain_object_as_of_version_isolates_future_and_superseded_contradictions(
    tmp_path: Path,
) -> None:
    ws_path = tmp_path / "ws_explain_iso"
    clock = SimulatedClock("2026-10-01T00:00:00Z")
    init_workspace(ws_path, mode=WorkspaceMode.OFFLINE, clock=clock)
    auth = StateAuthority(ws_path, clock=clock)
    try:
        # v1: claim-a (r1) committed alone
        d1 = StateDiff(
            diff_id="d1",
            topic_id="semiconductors-chips-memory",
            base_state_version=0,
            policy_version="mvp-0.1-offline",
            idempotency_key="idem-iso-1",
            operations=[CreateRevisionOp(revision=_make_claim("claim-a", 1, "Claim A at v1"))],
        )
        assert auth.submit_diff(d1).disposition == CommitDisposition.COMMITTED

        # v2: claim-b (r1) committed with CONTRADICTS -> claim-a (r1)
        d2 = StateDiff(
            diff_id="d2",
            topic_id="semiconductors-chips-memory",
            base_state_version=1,
            policy_version="mvp-0.1-offline",
            idempotency_key="idem-iso-2",
            operations=[
                CreateRevisionOp(
                    revision=_make_claim("claim-b", 1, "Contradicting Claim B introduced at v2"),
                    links=[
                        CanonicalLink(
                            owner_id="claim-b",
                            owner_revision=1,
                            target_id="claim-a",
                            target_revision=1,
                            relation=LinkRelation.CONTRADICTS,
                            rationale="Introduced in v2",
                        )
                    ],
                )
            ],
        )
        assert auth.submit_diff(d2).disposition == CommitDisposition.COMMITTED

        # v3: claim-b revised to r2 removing the CONTRADICTS link
        d3 = StateDiff(
            diff_id="d3",
            topic_id="semiconductors-chips-memory",
            base_state_version=2,
            policy_version="mvp-0.1-offline",
            idempotency_key="idem-iso-3",
            operations=[
                CreateRevisionOp(
                    revision=_make_claim("claim-b", 2, "Claim B revised without contradiction")
                )
            ],
        )
        assert auth.submit_diff(d3).disposition == CommitDisposition.COMMITTED

        # At as_of_version=1: contradiction from v2 MUST NOT leak
        node_v1 = auth.explain_object("claim-a", as_of_version=1)
        assert node_v1.counter_links == []

        # At as_of_version=2: contradiction from claim-b r1 IS active and visible
        node_v2 = auth.explain_object("claim-a", as_of_version=2)
        assert len(node_v2.counter_links) == 1
        assert node_v2.counter_links[0].target_id == "claim-b"
        assert node_v2.counter_links[0].target_revision == 1

        # At as_of_version=3: claim-b r1 was superseded by r2 (which removed CONTRADICTS)
        node_v3 = auth.explain_object("claim-a", as_of_version=3)
        assert node_v3.counter_links == []
    finally:
        auth.close()
