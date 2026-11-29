"""Unit tests for Context Slice builder and omission tracking."""

from pathlib import Path

from irh.application.context_builder import build_context_slice
from irh.application.state_authority import StateAuthority
from irh.application.workspace import init_workspace
from irh.contracts.canonical import (
    CanonicalRevision,
    ClaimPayload,
    ClaimType,
    EvidencePayload,
    ObjectKind,
    QuestionPayload,
    ThesisPayload,
    ValidityStatus,
)
from irh.contracts.diff import CreateRevisionOp, DiffOperation, StateDiff
from irh.domain.common import WorkspaceMode


def test_context_slice_builder_prioritizes_falsifiers_and_tracks_omissions(temp_dir: Path) -> None:
    ws_path = temp_dir / "ctx_ws"
    init_workspace(ws_path, mode=WorkspaceMode.OFFLINE)

    auth = StateAuthority(ws_path)

    # 1. Thesis with falsifier
    thesis = CanonicalRevision(
        object_id="thesis-hbm",
        revision=1,
        kind=ObjectKind.THESIS,
        topic_id="semiconductors-chips-memory",
        validity=ValidityStatus.ACTIVE,
        payload=ThesisPayload(
            statement="HBM demand outpaces packaging capacity.",
            hypothesis="Accelerator growth transmits directly to memory.",
            falsifiers=["Accelerator shipment growth drops below 15% YoY"],
            competing_hypotheses=["Oversupply from aggressive capex"],
        ).model_dump(),
    )

    # 2. Question
    question = CanonicalRevision(
        object_id="q-001",
        revision=1,
        kind=ObjectKind.QUESTION,
        topic_id="semiconductors-chips-memory",
        validity=ValidityStatus.ACTIVE,
        payload=QuestionPayload(
            question_text="Will HBM3e yield reach 85% by Q3?",
            required_evidence="Monthly yield report",
            resolution_criteria="Yield >= 85%",
            trigger_condition="Quarterly earnings",
        ).model_dump(),
    )

    ops: list[DiffOperation] = [
        CreateRevisionOp(revision=thesis),
        CreateRevisionOp(revision=question),
    ]

    # Add 10 claims and 10 evidence items
    for i in range(10):
        c = CanonicalRevision(
            object_id=f"claim-{i}",
            revision=1,
            kind=ObjectKind.CLAIM,
            topic_id="semiconductors-chips-memory",
            validity=ValidityStatus.ACTIVE,
            payload=ClaimPayload(
                claim_type=ClaimType.FACT,
                subject=f"Subj-{i}",
                statement=f"Statement {i}",
            ).model_dump(),
        )
        e = CanonicalRevision(
            object_id=f"ev-{i}",
            revision=1,
            kind=ObjectKind.EVIDENCE,
            topic_id="semiconductors-chips-memory",
            validity=ValidityStatus.ACTIVE,
            payload=EvidencePayload(
                snapshot_id="s1",
                locator=f"loc-{i}",
                extracted_text=f"Extracted {i}",
            ).model_dump(),
        )
        ops.append(CreateRevisionOp(revision=c))
        ops.append(CreateRevisionOp(revision=e))

    diff = StateDiff(
        diff_id="diff-ctx",
        topic_id="semiconductors-chips-memory",
        base_state_version=0,
        policy_version="mvp-0.1-offline",
        idempotency_key="idemp-ctx",
        operations=ops,
        reason="Context builder test",
    )
    auth.submit_diff(diff)
    auth.close()

    # Build context with max_items = 6 (forcing truncation of peripheral items)
    ctx = build_context_slice(ws_path, topic_id="semiconductors-chips-memory", max_items=6)

    # Falsifier and Active Thesis MUST be preserved
    assert len(ctx.theses) == 1
    assert "Accelerator shipment growth drops below 15% YoY" in ctx.falsifiers
    assert len(ctx.questions) == 1

    # Omissions manifest must track omitted claims/evidence
    assert len(ctx.omissions) > 0
    assert any("omitted due to context window limit" in om for om in ctx.omissions)
