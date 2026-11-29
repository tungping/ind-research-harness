"""Hypothesis property tests for State Authority: CAS monotonic versioning, replay idempotency, retraction closure."""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from irh.application.state_authority import IdempotencyKeyConflictError, StateAuthority
from irh.application.workspace import init_workspace
from irh.contracts.canonical import (
    CanonicalRevision,
    ConfidenceLevel,
    ObjectKind,
    ValidityStatus,
)
from irh.contracts.diff import CommitDisposition, CreateRevisionOp, StateDiff
from irh.domain.common import IdFactory, WorkspaceMode
from irh.infrastructure.persistence.database import create_sqlite_engine, get_session_factory
from irh.infrastructure.persistence.models import (
    CanonicalRevisionModel,
    CommitModel,
)


def _make_claim_diff(
    ws_path: Path,
    base_version: int,
    claim_id: str,
    statement: str,
    idempotency_key: str,
    confidence: ConfidenceLevel = ConfidenceLevel.MEDIUM,
) -> StateDiff:
    diff_id = IdFactory.make_id(WorkspaceMode.OFFLINE, seed=f"diff-{claim_id}-{base_version}")
    rev = CanonicalRevision(
        object_id=claim_id,
        revision=1,
        kind=ObjectKind.CLAIM,
        topic_id="semiconductors-chips-memory",
        validity=ValidityStatus.ACTIVE,
        confidence=confidence,
        payload={
            "claim_type": "fact",
            "subject": "semiconductors",
            "statement": statement,
            "applicable_scope": "general",
        },
        search_text=statement,
    )
    return StateDiff(
        diff_id=diff_id,
        topic_id="semiconductors-chips-memory",
        base_state_version=base_version,
        policy_version="mvp-0.1-offline",
        idempotency_key=idempotency_key,
        operations=[CreateRevisionOp(revision=rev, links=[])],
        reason=f"Add claim {claim_id}",
    )


@settings(max_examples=15, deadline=None)
@given(num_commits=st.integers(min_value=1, max_value=5))
def test_cas_monotonic_versioning_property(num_commits: int) -> None:
    """Property: every successful commit increments state_version by exactly 1, and stale CAS fails."""
    with tempfile.TemporaryDirectory() as td:
        ws_path = Path(td) / "ws"
        init_workspace(ws_path, mode=WorkspaceMode.OFFLINE)
        authority = StateAuthority(ws_path)

        expected_version = 0
        assert authority.get_current_state_version() == expected_version

        for i in range(num_commits):
            claim_id = f"clm-prop-{i}"
            statement = f"Monotonic assertion statement number {i}."
            diff = _make_claim_diff(
                ws_path=ws_path,
                base_version=expected_version,
                claim_id=claim_id,
                statement=statement,
                idempotency_key=f"idem-step-{i}",
            )

            outcome = authority.submit_diff(diff)
            assert outcome.disposition == CommitDisposition.COMMITTED
            assert outcome.resulting_state_version == expected_version + 1
            expected_version += 1
            assert authority.get_current_state_version() == expected_version

        # Test CAS conflict invariant: submitting with stale version must be rejected with CONFLICT
        stale_diff = _make_claim_diff(
            ws_path=ws_path,
            base_version=0,  # Stale version
            claim_id="clm-conflict",
            statement="This must fail CAS.",
            idempotency_key="idem-stale-conflict",
        )
        conflict_outcome = authority.submit_diff(stale_diff)
        assert conflict_outcome.disposition == CommitDisposition.CONFLICT
        assert authority.get_current_state_version() == expected_version  # Version untainted

        authority.close()


@settings(max_examples=15, deadline=None)
@given(
    statement=st.text(
        alphabet=st.characters(whitelist_categories=("L", "N", "Zs")),
        min_size=5,
        max_size=40,
    )
)
def test_idempotency_replay_property(statement: str) -> None:
    """Property: submitting duplicate diff produces duplicate_replay without creating rows; key conflict raises."""
    with tempfile.TemporaryDirectory() as td:
        ws_path = Path(td) / "ws"
        init_workspace(ws_path, mode=WorkspaceMode.OFFLINE)
        authority = StateAuthority(ws_path)

        claim_id = "clm-replay-01"
        idem_key = "fixed-idempotency-key"
        diff = _make_claim_diff(
            ws_path=ws_path,
            base_version=0,
            claim_id=claim_id,
            statement=statement,
            idempotency_key=idem_key,
        )

        # 1. Initial commit
        first_outcome = authority.submit_diff(diff)
        assert first_outcome.disposition == CommitDisposition.COMMITTED
        assert first_outcome.resulting_state_version == 1

        engine = create_sqlite_engine(ws_path / "state.sqlite3")
        sf = get_session_factory(engine)
        with sf() as session:
            commits_before = session.query(CommitModel).count()
            revs_before = session.query(CanonicalRevisionModel).count()
        engine.dispose()

        # 2. Duplicate submission with exact same diff
        replay_outcome = authority.submit_diff(diff)
        assert replay_outcome.disposition == CommitDisposition.COMMITTED
        assert replay_outcome.resulting_state_version == 1
        assert replay_outcome.commit_id == first_outcome.commit_id

        # Database rows must be unchanged
        engine = create_sqlite_engine(ws_path / "state.sqlite3")
        sf = get_session_factory(engine)
        with sf() as session:
            commits_after = session.query(CommitModel).count()
            revs_after = session.query(CanonicalRevisionModel).count()
            assert commits_after == commits_before == 1
            assert revs_after == revs_before == 1
        engine.dispose()

        # 3. Same idempotency key with different diff content raises IdempotencyKeyConflictError
        diff_tampered = _make_claim_diff(
            ws_path=ws_path,
            base_version=0,
            claim_id=claim_id,
            statement=statement + " [TAMPERED CONTENT]",
            idempotency_key=idem_key,
        )
        with pytest.raises(IdempotencyKeyConflictError):
            authority.submit_diff(diff_tampered)

        authority.close()


@settings(max_examples=15, deadline=None)
@given(claim_count=st.integers(min_value=1, max_value=3))
def test_retraction_graph_closure_property(claim_count: int) -> None:
    """Property: retracted claims transition to RETRACTED validity, are excluded from active state, and explain reflects retraction."""
    with tempfile.TemporaryDirectory() as td:
        ws_path = Path(td) / "ws"
        init_workspace(ws_path, mode=WorkspaceMode.OFFLINE)
        authority = StateAuthority(ws_path)

        current_ver = 0
        claim_ids = []
        for i in range(claim_count):
            cid = f"clm-retract-{i}"
            claim_ids.append(cid)
            diff = _make_claim_diff(
                ws_path=ws_path,
                base_version=current_ver,
                claim_id=cid,
                statement=f"Retraction test claim {i}",
                idempotency_key=f"idem-setup-{i}",
            )
            outcome = authority.submit_diff(diff)
            assert outcome.disposition == CommitDisposition.COMMITTED
            assert outcome.resulting_state_version is not None
            current_ver = outcome.resulting_state_version

        # Retract the first claim
        target_cid = claim_ids[0]
        retract_outcome = authority.retract_revision(
            object_id=target_cid,
            reason="Falsified by property test",
        )
        assert retract_outcome.disposition == CommitDisposition.COMMITTED
        assert retract_outcome.resulting_state_version == current_ver + 1

        # Check current state: latest revision of target_cid is RETRACTED
        curr_state = authority.get_current_state()
        retracted_obj = next(o for o in curr_state if o.object_id == target_cid)
        assert retracted_obj.validity == ValidityStatus.RETRACTED
        assert retracted_obj.revision == 2

        # Active objects must NOT include target_cid
        active_objects = [o for o in curr_state if o.validity == ValidityStatus.ACTIVE]
        assert all(o.object_id != target_cid for o in active_objects)

        # Explain node reflects retraction
        node = authority.explain_object(target_cid)
        assert node.validity == ValidityStatus.RETRACTED.value
        assert node.object_id == target_cid

        authority.close()
