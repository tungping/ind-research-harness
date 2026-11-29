"""Unit tests for ReviewTask construction and FixtureReviewer."""

from pathlib import Path

from irh.application.review import build_blind_review_task
from irh.application.workspace import init_workspace
from irh.contracts.context import ContextSlice
from irh.contracts.research import QuestionType, ResearchContract
from irh.contracts.review import ReviewPhase, ReviewVerdict
from irh.domain.common import WorkspaceMode
from irh.infrastructure.executors.reviewer import FixtureReviewer


def test_blind_review_whitelist_projection(temp_dir: Path) -> None:
    ws_path = temp_dir / "rev_ws"
    init_workspace(ws_path, mode=WorkspaceMode.OFFLINE)

    contract = ResearchContract(
        contract_id="c-rev-01",
        version=1,
        run_id="run-rev-01",
        topic_id="semiconductors-chips-memory",
        base_state_version=0,
        policy_id="pol-1",
        question="What is the capex allocation for HBM?",
        question_type=QuestionType.FACTUAL,
        purpose="Review capex",
        context=ContextSlice(
            topic_id="semiconductors-chips-memory",
            base_state_version=0,
            summary="Pre-existing summary",
        ),
        requirement_ids=["REQ-1"],
        knowledge_cutoff="2026-09-01T00:00:00Z",
    )

    blind_task = build_blind_review_task(ws_path, contract)

    assert blind_task.phase == ReviewPhase.BLIND
    # Blind task MUST NOT contain proposals to review
    assert blind_task.proposals_to_review == []
    assert blind_task.blind_review_hash is None


def test_fixture_reviewer_unknown_input_returns_needs_review(temp_dir: Path) -> None:
    ws_path = temp_dir / "rev_ws2"
    init_workspace(ws_path, mode=WorkspaceMode.OFFLINE)
    reviewer = FixtureReviewer(recorded_results={})

    task = build_blind_review_task(
        ws_path,
        ResearchContract(
            contract_id="c-unknown",
            version=1,
            run_id="r-unknown",
            topic_id="topic",
            base_state_version=0,
            policy_id="p1",
            question="Unknown question?",
            question_type=QuestionType.CAUSAL,
            purpose="test",
            context=ContextSlice(topic_id="topic", base_state_version=0),
            requirement_ids=["REQ-1"],
            knowledge_cutoff="2026-09-01T00:00:00Z",
        ),
    )

    result = reviewer.review(task)
    assert result.verdict == ReviewVerdict.NEEDS_REVIEW
    assert result.simulated is True
    assert any("Unknown input" in item.reason for item in result.items)
