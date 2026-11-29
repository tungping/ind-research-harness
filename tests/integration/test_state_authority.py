"""Integration tests for StateAuthority commit engine, idempotency, and cascading retraction."""

from pathlib import Path

import pytest

from irh.application.state_authority import (
    IdempotencyKeyConflictError,
    StateAuthority,
)
from irh.application.workspace import init_workspace
from irh.contracts.canonical import (
    CanonicalLink,
    CanonicalRevision,
    ClaimPayload,
    ClaimType,
    EvidencePayload,
    LinkRelation,
    ObjectKind,
    ThesisPayload,
    ValidityStatus,
)
from irh.contracts.diff import (
    CommitDisposition,
    CreateRevisionOp,
    StateDiff,
)
from irh.domain.common import NumericFact, WorkspaceMode
from irh.ports.clock import SimulatedClock


@pytest.fixture
def ws_with_authority(temp_dir: Path, sim_clock: SimulatedClock) -> tuple[Path, StateAuthority]:
    ws_path = temp_dir / "test_state_ws"
    init_workspace(ws_path, mode=WorkspaceMode.OFFLINE, clock=sim_clock)
    auth = StateAuthority(ws_path, clock=sim_clock)
    return ws_path, auth


def test_first_commit_advances_state_version(
    ws_with_authority: tuple[Path, StateAuthority],
) -> None:
    _, auth = ws_with_authority

    # Build 3 connected nodes: Thesis T1 -> Claim C1 -> Evidence E1
    ev_payload = EvidencePayload(
        snapshot_id="snap-001",
        locator="p.3",
        extracted_text="ComputeCo-A reports $1.2B accelerator revenue.",
        numeric_facts=[
            NumericFact(raw_text="$1.2B", value="1200000000.00", unit="USD", currency="USD")
        ],
    )
    rev_e1 = CanonicalRevision(
        object_id="ev-001",
        revision=1,
        kind=ObjectKind.EVIDENCE,
        topic_id="semiconductors-chips-memory",
        payload=ev_payload.model_dump(),
    )

    claim_payload = ClaimPayload(
        claim_type=ClaimType.FACT,
        subject="ComputeCo-A",
        statement="ComputeCo-A accelerator revenue grew rapidly.",
    )
    rev_c1 = CanonicalRevision(
        object_id="claim-001",
        revision=1,
        kind=ObjectKind.CLAIM,
        topic_id="semiconductors-chips-memory",
        payload=claim_payload.model_dump(),
    )
    link_c1_e1 = CanonicalLink(
        owner_id="claim-001",
        owner_revision=1,
        target_id="ev-001",
        target_revision=1,
        relation=LinkRelation.SUPPORTS,
        rationale="Evidence directly supports revenue claim",
    )

    thesis_payload = ThesisPayload(
        statement="High accelerator demand transmits strong HBM requirements to memory makers.",
        hypothesis="Accelerator shipment growth directly drives HBM package allocations.",
    )
    rev_t1 = CanonicalRevision(
        object_id="thesis-001",
        revision=1,
        kind=ObjectKind.THESIS,
        topic_id="semiconductors-chips-memory",
        payload=thesis_payload.model_dump(),
    )
    link_t1_c1 = CanonicalLink(
        owner_id="thesis-001",
        owner_revision=1,
        target_id="claim-001",
        target_revision=1,
        relation=LinkRelation.SUPPORTS,
        rationale="Accelerator revenue growth supports demand transmission thesis",
    )

    diff = StateDiff(
        diff_id="diff-001",
        topic_id="semiconductors-chips-memory",
        base_state_version=0,
        policy_version="mvp-0.1-offline",
        idempotency_key="idemp-diff-001",
        operations=[
            CreateRevisionOp(revision=rev_e1),
            CreateRevisionOp(revision=rev_c1, links=[link_c1_e1]),
            CreateRevisionOp(revision=rev_t1, links=[link_t1_c1]),
        ],
        reason="Initial cognitive state establishment",
    )

    outcome = auth.submit_diff(diff)
    assert outcome.disposition == CommitDisposition.COMMITTED
    assert outcome.resulting_state_version == 1
    assert outcome.commit_id is not None

    current = auth.get_current_state()
    assert len(current) == 3
    ids = {obj.object_id for obj in current}
    assert ids == {"ev-001", "claim-001", "thesis-001"}

    # Verify links
    c1_links = auth.get_links_for_revision("claim-001", 1)
    assert len(c1_links) == 1
    assert c1_links[0].target_id == "ev-001"


def test_idempotent_replay_and_conflict(ws_with_authority: tuple[Path, StateAuthority]) -> None:
    _, auth = ws_with_authority

    rev = CanonicalRevision(
        object_id="ev-002",
        revision=1,
        kind=ObjectKind.EVIDENCE,
        topic_id="semiconductors-chips-memory",
        payload=EvidencePayload(
            snapshot_id="snap-002",
            locator="p.1",
            extracted_text="DRAM contract prices rose 15%.",
        ).model_dump(),
    )
    diff = StateDiff(
        diff_id="diff-002",
        topic_id="semiconductors-chips-memory",
        base_state_version=0,
        policy_version="mvp-0.1-offline",
        idempotency_key="idemp-002",
        operations=[CreateRevisionOp(revision=rev)],
        reason="DRAM pricing update",
    )

    out1 = auth.submit_diff(diff)
    assert out1.disposition == CommitDisposition.COMMITTED

    # Replay exact same diff
    out2 = auth.submit_diff(diff)
    assert out2.disposition == CommitDisposition.COMMITTED
    assert out2.commit_id == out1.commit_id
    assert out2.resulting_state_version == out1.resulting_state_version

    # Reusing idempotency key with different diff content must raise
    tampered_diff = diff.model_copy(update={"reason": "Tampered different reason"})
    with pytest.raises(IdempotencyKeyConflictError):
        auth.submit_diff(tampered_diff)


def test_cas_version_conflict(ws_with_authority: tuple[Path, StateAuthority]) -> None:
    _, auth = ws_with_authority

    diff = StateDiff(
        diff_id="diff-stale",
        topic_id="semiconductors-chips-memory",
        base_state_version=99,  # Mismatched base version
        policy_version="mvp-0.1-offline",
        idempotency_key="idemp-stale",
        operations=[
            CreateRevisionOp(
                revision=CanonicalRevision(
                    object_id="ev-003",
                    revision=1,
                    kind=ObjectKind.EVIDENCE,
                    topic_id="semiconductors-chips-memory",
                    payload=EvidencePayload(
                        snapshot_id="snap-003",
                        locator="p.1",
                        extracted_text="test",
                    ).model_dump(),
                )
            )
        ],
    )
    out = auth.submit_diff(diff)
    assert out.disposition == CommitDisposition.CONFLICT
    assert "CAS failure" in (out.reason or "")


def test_empty_diff_returns_no_change(ws_with_authority: tuple[Path, StateAuthority]) -> None:
    _, auth = ws_with_authority

    diff = StateDiff(
        diff_id="diff-empty",
        topic_id="semiconductors-chips-memory",
        base_state_version=0,
        policy_version="mvp-0.1-offline",
        idempotency_key="idemp-empty",
        operations=[],
        reason="No changes",
    )
    out = auth.submit_diff(diff)
    assert out.disposition == CommitDisposition.NO_CHANGE
    assert out.commit_id is None
    assert out.resulting_state_version == 0


def test_retraction_cascade_closure(ws_with_authority: tuple[Path, StateAuthority]) -> None:
    _, auth = ws_with_authority

    # 1. Establish state version 1: Thesis T1 -> Claim C1 -> Evidence E1
    ev_rev = CanonicalRevision(
        object_id="ev-99",
        revision=1,
        kind=ObjectKind.EVIDENCE,
        topic_id="semiconductors-chips-memory",
        payload=EvidencePayload(
            snapshot_id="s1", locator="l1", extracted_text="Faulty data"
        ).model_dump(),
    )
    claim_rev = CanonicalRevision(
        object_id="claim-99",
        revision=1,
        kind=ObjectKind.CLAIM,
        topic_id="semiconductors-chips-memory",
        payload=ClaimPayload(
            claim_type=ClaimType.FACT,
            subject="Comp",
            statement="Statement based on faulty data",
        ).model_dump(),
    )
    thesis_rev = CanonicalRevision(
        object_id="thesis-99",
        revision=1,
        kind=ObjectKind.THESIS,
        topic_id="semiconductors-chips-memory",
        payload=ThesisPayload(
            statement="Thesis relying on faulty claim",
            hypothesis="Hypo",
        ).model_dump(),
    )

    diff1 = StateDiff(
        diff_id="diff-setup",
        topic_id="semiconductors-chips-memory",
        base_state_version=0,
        policy_version="mvp-0.1-offline",
        idempotency_key="idemp-setup",
        operations=[
            CreateRevisionOp(revision=ev_rev),
            CreateRevisionOp(
                revision=claim_rev,
                links=[
                    CanonicalLink(
                        owner_id="claim-99",
                        owner_revision=1,
                        target_id="ev-99",
                        target_revision=1,
                        relation=LinkRelation.SUPPORTS,
                        rationale="c1->e1",
                    )
                ],
            ),
            CreateRevisionOp(
                revision=thesis_rev,
                links=[
                    CanonicalLink(
                        owner_id="thesis-99",
                        owner_revision=1,
                        target_id="claim-99",
                        target_revision=1,
                        relation=LinkRelation.SUPPORTS,
                        rationale="t1->c1",
                    )
                ],
            ),
        ],
    )
    out1 = auth.submit_diff(diff1)
    assert out1.disposition == CommitDisposition.COMMITTED
    assert out1.resulting_state_version == 1

    # 2. Retract evidence E1
    retract_diff = auth.compute_retraction_closure(
        target_object_id="ev-99",
        reason="Publisher issued correction withdrawing number",
    )
    # Operations should contain: RetractOp for ev-99, and CreateRevisionOp for claim-99 and thesis-99
    assert len(retract_diff.operations) == 3

    out2 = auth.submit_diff(retract_diff)
    assert out2.disposition == CommitDisposition.COMMITTED
    assert out2.resulting_state_version == 2

    # 3. Verify current state (at version 2)
    state_v2 = {obj.object_id: obj for obj in auth.get_current_state()}
    assert state_v2["ev-99"].validity == ValidityStatus.RETRACTED
    assert state_v2["ev-99"].revision == 2
    assert state_v2["claim-99"].validity == ValidityStatus.NEEDS_REVIEW
    assert state_v2["claim-99"].revision == 2
    assert state_v2["thesis-99"].validity == ValidityStatus.NEEDS_REVIEW
    assert state_v2["thesis-99"].revision == 2

    # 4. Verify historical state as-of version 1
    state_v1 = {obj.object_id: obj for obj in auth.get_current_state(as_of_version=1)}
    assert state_v1["ev-99"].validity == ValidityStatus.ACTIVE
    assert state_v1["ev-99"].revision == 1
    assert state_v1["claim-99"].validity == ValidityStatus.ACTIVE
    assert state_v1["thesis-99"].validity == ValidityStatus.ACTIVE

    # 5. Verify history of object
    ev_history = auth.get_object_history("ev-99")
    assert len(ev_history) == 2
    assert ev_history[0].revision == 1 and ev_history[0].validity == ValidityStatus.ACTIVE
    assert ev_history[1].revision == 2 and ev_history[1].validity == ValidityStatus.RETRACTED
