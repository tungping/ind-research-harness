"""Unit and protocol mutation tests for SubscribedReviewer and QAEngine semantic review guards."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from irh.application.qa import QAEngine, QAVerdict
from irh.application.review import build_blind_review_task, build_compare_review_task
from irh.application.workspace import init_workspace
from irh.contracts.canonical import ClaimType, ConfidenceLevel
from irh.contracts.context import ContextSlice
from irh.contracts.research import QuestionType, ResearchContract, ResearchDepth
from irh.contracts.result import Completeness, ProposedClaim, ResultPackage
from irh.contracts.review import (
    ReviewPhase,
    ReviewResult,
    ReviewResultItem,
    ReviewVerdict,
)
from irh.domain.common import WorkspaceMode
from irh.infrastructure.executors.subscribed_reviewer import (
    SubscribedReviewer,
    SubscribedReviewerError,
)


def _make_contract(question_type: QuestionType = QuestionType.CAUSAL) -> ResearchContract:
    return ResearchContract(
        contract_id="c-sub-rev-01",
        version=1,
        run_id="run-sub-rev-01",
        topic_id="semiconductors-chips-memory",
        base_state_version=0,
        policy_id="pol-1",
        question="What is the capex allocation for HBM3e?",
        question_type=question_type,
        depth=ResearchDepth.DEEP,
        purpose="Review capex allocation",
        context=ContextSlice(
            topic_id="semiconductors-chips-memory",
            base_state_version=0,
            summary="HBM3e production context summary",
        ),
        requirement_ids=["REQ-HBM-01"],
        knowledge_cutoff="2026-09-01T00:00:00Z",
    )


def test_subscribed_reviewer_invalid_provider() -> None:
    with pytest.raises(SubscribedReviewerError, match="Unsupported provider"):
        SubscribedReviewer(provider="invalid_provider")


def test_subscribed_reviewer_blind_phase_disallows_proposals(temp_dir: Path) -> None:
    ws_path = temp_dir / "ws_blind"
    init_workspace(ws_path, mode=WorkspaceMode.OFFLINE)
    contract = _make_contract()
    task = build_blind_review_task(ws_path, contract)

    # Mutate task to illegally contain candidate proposals
    task.proposals_to_review = [
        ProposedClaim(
            claim_id="clm-1",
            title="HBM Capex",
            statement="HBM3e capex increased.",
            claim_type=ClaimType.FACT,
            confidence=ConfidenceLevel.MEDIUM,
            citations=[],
        )
    ]

    reviewer = SubscribedReviewer(provider="opencode")
    with pytest.raises(SubscribedReviewerError, match="empty proposals_to_review"):
        reviewer.review_blind(task)


def test_subscribed_reviewer_compare_phase_requires_proposals(temp_dir: Path) -> None:
    ws_path = temp_dir / "ws_comp"
    init_workspace(ws_path, mode=WorkspaceMode.OFFLINE)
    contract = _make_contract()

    # Empty proposals in compare task
    pkg = ResultPackage(
        run_id=contract.run_id,
        contract_id=contract.contract_id,
        contract_hash="hash",
        executor_id="executor-test",
        completeness=Completeness.COMPLETE,
        requirement_manifest={"REQ-HBM-01": "MET"},
        proposed_claims=[],
    )
    task = build_compare_review_task(ws_path, contract, pkg, blind_review_hash="dummy_blind_hash")

    reviewer = SubscribedReviewer(provider="opencode")
    blind_res = ReviewResult(
        result_id="rr-blind",
        task_id="task-1",
        task_hash="dummy_blind_hash",
        reviewer_id="gemini",
        phase=ReviewPhase.BLIND,
        verdict=ReviewVerdict.APPROVE,
        items=[],
        material_access="local_permitted_artifacts",
        identified_gaps=[],
        simulated=False,
        created_at="2026-09-01T10:00:00Z",
    )

    with pytest.raises(SubscribedReviewerError, match="must contain proposals_to_review"):
        reviewer.review_compare(task, blind_res)


def test_subscribed_reviewer_compare_phase_hash_mismatch(temp_dir: Path) -> None:
    ws_path = temp_dir / "ws_comp2"
    init_workspace(ws_path, mode=WorkspaceMode.OFFLINE)
    contract = _make_contract()

    pkg = ResultPackage(
        run_id=contract.run_id,
        contract_id=contract.contract_id,
        contract_hash="hash",
        executor_id="executor-test",
        completeness=Completeness.COMPLETE,
        requirement_manifest={"REQ-HBM-01": "MET"},
        proposed_claims=[
            ProposedClaim(
                claim_id="clm-1",
                title="HBM Capex",
                statement="Capex is $2B.",
                claim_type=ClaimType.FACT,
                confidence=ConfidenceLevel.MEDIUM,
                citations=[],
            )
        ],
    )
    task = build_compare_review_task(
        ws_path, contract, pkg, blind_review_hash="tampered_blind_hash"
    )

    blind_res = ReviewResult(
        result_id="rr-blind",
        task_id="task-1",
        task_hash="original_hash",
        reviewer_id="gemini",
        phase=ReviewPhase.BLIND,
        verdict=ReviewVerdict.APPROVE,
        items=[],
        material_access="local_permitted_artifacts",
        identified_gaps=[],
        simulated=False,
        created_at="2026-09-01T10:00:00Z",
    )

    reviewer = SubscribedReviewer(provider="opencode")
    with pytest.raises(SubscribedReviewerError, match="does not match blind_result hash"):
        reviewer.review_compare(task, blind_res)


def test_subscribed_reviewer_mocked_blind_and_compare_lifecycle(temp_dir: Path) -> None:
    ws_path = temp_dir / "ws_mock"
    init_workspace(ws_path, mode=WorkspaceMode.OFFLINE)
    contract = _make_contract()

    # 1. Blind Phase
    blind_task = build_blind_review_task(ws_path, contract)
    reviewer = SubscribedReviewer(provider="opencode")

    blind_cli_json = json.dumps(
        {
            "verdict": "APPROVE",
            "identified_gaps": [],
            "items": [
                {
                    "target_id": "REQ-HBM-01",
                    "verdict": "APPROVE",
                    "rule_id": "RULE-SEMANTIC-BLIND",
                    "reason": "Source confirms HBM3e capex allocation.",
                    "citations": ["HBM3e capex is $2B."],
                }
            ],
        }
    )
    reviewer._invoke_cli = MagicMock(return_value=blind_cli_json)  # type: ignore[method-assign]

    blind_res = reviewer.review_blind(blind_task, sources_text={"src-1": "HBM3e capex is $2B."})
    assert blind_res.phase == ReviewPhase.BLIND
    assert blind_res.simulated is False
    assert blind_res.verdict == ReviewVerdict.APPROVE
    assert blind_res.task_hash == blind_task.compute_hash()

    # 2. Compare Phase
    pkg = ResultPackage(
        run_id=contract.run_id,
        contract_id=contract.contract_id,
        contract_hash="hash",
        executor_id="executor-test",
        completeness=Completeness.COMPLETE,
        requirement_manifest={"REQ-HBM-01": "MET"},
        proposed_claims=[
            ProposedClaim(
                claim_id="clm-1",
                title="HBM Capex",
                statement="Capex is $2B.",
                claim_type=ClaimType.FACT,
                confidence=ConfidenceLevel.MEDIUM,
                citations=[],
            )
        ],
    )
    compare_task = build_compare_review_task(
        ws_path,
        contract,
        pkg,
        blind_review_hash=blind_res.compute_hash(),
    )

    compare_cli_json = json.dumps(
        {
            "verdict": "APPROVE",
            "identified_gaps": [],
            "items": [
                {
                    "target_id": "clm-1",
                    "verdict": "APPROVE",
                    "rule_id": "RULE-SEMANTIC-COMPARE",
                    "reason": "Claim accurately cites $2B capex verbatim from source.",
                    "citations": ["HBM3e capex is $2B."],
                }
            ],
        }
    )
    reviewer._invoke_cli = MagicMock(return_value=compare_cli_json)  # type: ignore[method-assign]

    compare_res = reviewer.review_compare(
        compare_task, blind_res, sources_text={"src-1": "HBM3e capex is $2B."}
    )
    assert compare_res.phase == ReviewPhase.COMPARE
    assert compare_res.simulated is False
    assert compare_res.verdict == ReviewVerdict.APPROVE
    assert compare_res.task_hash == compare_task.compute_hash()
    compare_prompt = reviewer._invoke_cli.call_args.args[0]
    assert (
        "Use the question wording and listed requirements to define answer scope" in compare_prompt
    )
    assert "truthful supplemental finding may be present or absent" in compare_prompt


def test_qa_stage3_rejects_simulated_review_in_offline_mode(temp_dir: Path) -> None:
    ws_path = temp_dir / "ws_qa_sim"
    init_workspace(ws_path, mode=WorkspaceMode.OFFLINE)
    from irh.application.runner import ControlledRunner

    runner = ControlledRunner(ws_path)
    run_id, contract = runner.create_run(
        question="What is the capex allocation for HBM3e?",
        question_type=QuestionType.CAUSAL,
        depth=ResearchDepth.DEEP,
    )
    runner.close()

    pkg = ResultPackage(
        run_id=run_id,
        contract_id=contract.contract_id,
        contract_hash=contract.compute_hash(),
        executor_id="executor-test",
        completeness=Completeness.COMPLETE,
        requirement_manifest=dict.fromkeys(contract.requirement_ids, "MET"),
        proposed_claims=[],
    )

    simulated_review = ReviewResult(
        result_id="rev-sim-01",
        task_id="task-01",
        task_hash="hash",
        reviewer_id="fixture-reviewer",
        phase=ReviewPhase.COMPARE,
        verdict=ReviewVerdict.APPROVE,
        items=[],
        material_access="local_permitted_artifacts",
        identified_gaps=[],
        simulated=True,  # SIMULATED IN OFFLINE WORKSPACE
        created_at="2026-09-01T10:00:00Z",
    )

    qa = QAEngine(ws_path)
    report = qa.evaluate(contract, pkg, simulated_review)
    qa.close()

    assert report.overall_verdict == QAVerdict.FAIL
    rev_checks = [c for c in report.checks if c.rule_id == "QA-REV-06"]
    assert len(rev_checks) == 1
    assert rev_checks[0].verdict == QAVerdict.FAIL
    assert "Simulated review result cannot be accepted" in rev_checks[0].reason


def test_qa_stage3_rejects_blind_phase_result_for_approval(temp_dir: Path) -> None:
    ws_path = temp_dir / "ws_qa_phase"
    init_workspace(ws_path, mode=WorkspaceMode.OFFLINE)
    from irh.application.runner import ControlledRunner

    runner = ControlledRunner(ws_path)
    run_id, contract = runner.create_run(
        question="What is the capex allocation for HBM3e?",
        question_type=QuestionType.CAUSAL,
        depth=ResearchDepth.DEEP,
    )
    runner.close()

    pkg = ResultPackage(
        run_id=run_id,
        contract_id=contract.contract_id,
        contract_hash=contract.compute_hash(),
        executor_id="executor-test",
        completeness=Completeness.COMPLETE,
        requirement_manifest=dict.fromkeys(contract.requirement_ids, "MET"),
        proposed_claims=[],
    )

    blind_review = ReviewResult(
        result_id="rev-blind-01",
        task_id="task-01",
        task_hash="hash",
        reviewer_id="real-reviewer",
        phase=ReviewPhase.BLIND,  # BLIND PHASE PASSED DIRECTLY TO FINAL STAGE
        verdict=ReviewVerdict.APPROVE,
        items=[],
        material_access="local_permitted_artifacts",
        identified_gaps=[],
        simulated=False,
        created_at="2026-09-01T10:00:00Z",
    )

    qa = QAEngine(ws_path)
    report = qa.evaluate(contract, pkg, blind_review)
    qa.close()

    assert report.overall_verdict == QAVerdict.FAIL
    rev_checks = [c for c in report.checks if c.rule_id == "QA-REV-07"]
    assert len(rev_checks) == 1
    assert rev_checks[0].verdict == QAVerdict.FAIL
    assert "must be from COMPARE phase" in rev_checks[0].reason


def test_qa_stage3_rejects_forged_and_untrusted_review(temp_dir: Path) -> None:
    ws_path = temp_dir / "ws_qa_forged"
    init_workspace(ws_path, mode=WorkspaceMode.OFFLINE)
    contract = _make_contract()
    qa = QAEngine(ws_path)

    pkg = ResultPackage(
        run_id=contract.run_id,
        contract_id=contract.contract_id,
        contract_hash=contract.compute_hash(),
        executor_id="executor-test",
        completeness=Completeness.COMPLETE,
        requirement_manifest=dict.fromkeys(contract.requirement_ids, "MET"),
        proposed_claims=[
            ProposedClaim(
                claim_id="clm-1",
                title="HBM Capex",
                statement="Capex is $2B.",
                claim_type=ClaimType.FACT,
                confidence=ConfidenceLevel.MEDIUM,
                citations=[],
            )
        ],
    )

    # 1. Untrusted reviewer ID
    review_untrusted = ReviewResult(
        result_id="forged-1",
        task_id="task-1",
        task_hash="valid_hash_len_64_0000000000000000000000000000000000000000000000000",
        reviewer_id="UNTRUSTED_ID",
        phase=ReviewPhase.COMPARE,
        verdict=ReviewVerdict.APPROVE,
        items=[
            ReviewResultItem(
                target_id="clm-1",
                verdict=ReviewVerdict.APPROVE,
                rule_id="RULE-1",
                reason="Looks good",
            )
        ],
        material_access="local_permitted_artifacts",
        simulated=False,
        created_at="2026-09-06T00:00:00Z",
    )
    checks: list[Any] = []
    qa._stage3_semantic_review(contract, pkg, review_untrusted, checks)
    assert any(c.rule_id == "QA-REV-08" and c.verdict == QAVerdict.FAIL for c in checks)

    # 2. Forged task ID and task hash
    checks = []
    review_forged_task = ReviewResult(
        result_id="forged-2",
        task_id="WRONG_TASK",
        task_hash="WRONG_HASH",
        reviewer_id="fixture-reviewer-01",
        phase=ReviewPhase.COMPARE,
        verdict=ReviewVerdict.APPROVE,
        items=[
            ReviewResultItem(
                target_id="clm-1",
                verdict=ReviewVerdict.APPROVE,
                rule_id="RULE-1",
                reason="Looks good",
            )
        ],
        material_access="local_permitted_artifacts",
        simulated=False,
        created_at="2026-09-06T00:00:00Z",
    )
    qa._stage3_semantic_review(contract, pkg, review_forged_task, checks)
    assert any(c.rule_id == "QA-REV-12" and c.verdict == QAVerdict.FAIL for c in checks)

    # 3. Empty items
    checks = []
    review_empty_items = ReviewResult(
        result_id="forged-3",
        task_id="task-valid",
        task_hash="valid_hash_len_64_0000000000000000000000000000000000000000000000000",
        reviewer_id="fixture-reviewer-01",
        phase=ReviewPhase.COMPARE,
        verdict=ReviewVerdict.APPROVE,
        items=[],
        material_access="local_permitted_artifacts",
        simulated=False,
        created_at="2026-09-06T00:00:00Z",
    )
    qa._stage3_semantic_review(contract, pkg, review_empty_items, checks)
    assert any(c.rule_id == "QA-REV-09" and c.verdict == QAVerdict.FAIL for c in checks)

    # 4. Material access NONE
    checks = []
    review_no_material = ReviewResult(
        result_id="forged-4",
        task_id="task-valid",
        task_hash="valid_hash_len_64_0000000000000000000000000000000000000000000000000",
        reviewer_id="fixture-reviewer-01",
        phase=ReviewPhase.COMPARE,
        verdict=ReviewVerdict.APPROVE,
        items=[
            ReviewResultItem(
                target_id="clm-1",
                verdict=ReviewVerdict.APPROVE,
                rule_id="RULE-1",
                reason="Looks good",
            )
        ],
        material_access="NONE",
        simulated=False,
        created_at="2026-09-06T00:00:00Z",
    )
    qa._stage3_semantic_review(contract, pkg, review_no_material, checks)
    assert any(c.rule_id == "QA-REV-10" and c.verdict == QAVerdict.FAIL for c in checks)

    qa.close()


def test_subscribed_reviewer_missing_cas_artifact_fails_closed(temp_dir: Path) -> None:
    ws_path = temp_dir / "ws_cas_missing"
    init_workspace(ws_path, mode=WorkspaceMode.OFFLINE)
    contract = _make_contract()
    contract.permitted_artifact_hashes = [
        "0000000000000000000000000000000000000000000000000000000000000000"
    ]
    task = build_blind_review_task(ws_path, contract)

    reviewer = SubscribedReviewer(provider="opencode")
    with pytest.raises(SubscribedReviewerError, match="missing from CAS ArtifactStore"):
        reviewer._resolve_sources_text(task, workspace_path=ws_path)


@pytest.mark.parametrize(
    "payload",
    [
        {"verdict": "APPROVE", "items": []},
        {
            "verdict": "APPROVE",
            "items": [
                {
                    "target_id": "wrong",
                    "verdict": "APPROVE",
                    "rule_id": "R",
                    "reason": "Evidence",
                    "citations": ["HBM"],
                }
            ],
        },
        {
            "verdict": "REJECT",
            "items": [
                {
                    "target_id": "REQ-HBM-01",
                    "verdict": "APPROVE",
                    "rule_id": "R",
                    "reason": "Evidence",
                    "citations": ["HBM"],
                }
            ],
        },
    ],
)
def test_blind_incomplete_or_conflicting_items_fail_closed(
    temp_dir: Path, payload: dict[str, Any]
) -> None:
    ws = temp_dir / "strict"
    init_workspace(ws, mode=WorkspaceMode.OFFLINE)
    task = build_blind_review_task(ws, _make_contract())
    reviewer = SubscribedReviewer()
    reviewer._invoke_cli = MagicMock(return_value=json.dumps(payload))  # type: ignore[method-assign]
    with pytest.raises(SubscribedReviewerError):
        reviewer.review_blind(task, sources_text={"src-1": "HBM"}, workspace_path=ws)
    assert (ws / "review_results" / f"{task.compute_hash()}.raw.txt").is_file()


@pytest.mark.parametrize("pending", [ReviewVerdict.NEEDS_REVIEW, ReviewVerdict.REVISE])
def test_compare_never_upgrades_pending_blind(temp_dir: Path, pending: ReviewVerdict) -> None:
    from tests.review_payloads import review_payload

    ws = temp_dir / "pending"
    init_workspace(ws, mode=WorkspaceMode.OFFLINE)
    contract = _make_contract()
    task = build_blind_review_task(ws, contract)
    reviewer = SubscribedReviewer()
    reviewer._invoke_cli = MagicMock(  # type: ignore[method-assign]
        side_effect=lambda p: review_payload(p, {"verdict": pending.value})
    )
    blind = reviewer.review_blind(task, sources_text={"src-1": "HBM"}, workspace_path=ws)
    pkg = ResultPackage(
        run_id=contract.run_id,
        contract_id=contract.contract_id,
        contract_hash=contract.compute_hash(),
        executor_id="test",
        completeness=Completeness.COMPLETE,
        proposed_claims=[
            ProposedClaim(
                claim_id="claim",
                title="HBM",
                statement="HBM",
                claim_type=ClaimType.FACT,
                confidence=ConfidenceLevel.MEDIUM,
            )
        ],
    )
    compare = build_compare_review_task(ws, contract, pkg, blind.compute_hash())
    reviewer._invoke_cli.reset_mock()
    with pytest.raises(SubscribedReviewerError, match="not approved"):
        reviewer.review_compare(compare, blind, sources_text={"src-1": "HBM"}, workspace_path=ws)
    reviewer._invoke_cli.assert_not_called()


def test_compare_requires_each_candidate_and_persisted_blind(temp_dir: Path) -> None:
    from tests.review_payloads import review_payload

    ws = temp_dir / "compare-strict"
    init_workspace(ws, mode=WorkspaceMode.OFFLINE)
    contract = _make_contract()
    task = build_blind_review_task(ws, contract)
    reviewer = SubscribedReviewer()
    reviewer._invoke_cli = MagicMock(  # type: ignore[method-assign]
        side_effect=lambda p: review_payload(p, {"verdict": "APPROVE"})
    )
    blind = reviewer.review_blind(task, sources_text={"src-1": "HBM"}, workspace_path=ws)
    pkg = ResultPackage(
        run_id=contract.run_id,
        contract_id=contract.contract_id,
        contract_hash=contract.compute_hash(),
        executor_id="test",
        completeness=Completeness.COMPLETE,
        proposed_claims=[
            ProposedClaim(
                claim_id="claim",
                title="HBM",
                statement="HBM",
                claim_type=ClaimType.FACT,
                confidence=ConfidenceLevel.MEDIUM,
            )
        ],
    )
    compare = build_compare_review_task(ws, contract, pkg, blind.compute_hash())
    reviewer._invoke_cli = MagicMock(return_value='{"verdict":"APPROVE","items":[]}')  # type: ignore[method-assign]
    with pytest.raises(SubscribedReviewerError, match="every target"):
        reviewer.review_compare(compare, blind, sources_text={"src-1": "HBM"}, workspace_path=ws)
    reviewer._invoke_cli.reset_mock()
    with pytest.raises(SubscribedReviewerError, match="materials differ"):
        reviewer.review_compare(
            compare, blind, sources_text={"src-1": "Changed HBM source"}, workspace_path=ws
        )
    reviewer._invoke_cli.assert_not_called()
    (ws / "review_results" / f"{blind.result_id}.json").unlink()
    reviewer._invoke_cli.reset_mock()
    with pytest.raises(SubscribedReviewerError, match="Missing persisted"):
        reviewer.review_compare(compare, blind, sources_text={"src-1": "HBM"}, workspace_path=ws)
    reviewer._invoke_cli.assert_not_called()


def test_blind_and_compare_retry_once_on_ungrounded_citation_and_fail_closed(
    temp_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import irh.infrastructure.executors.call_ledger as call_ledger
    from irh.infrastructure.executors.call_ledger import RealCallLedger

    ws = temp_dir / "quote-retry"
    init_workspace(ws, mode=WorkspaceMode.OFFLINE)
    ledger = RealCallLedger(max_calls=10, storage_path=ws / ".irh_call_ledger.json")
    monkeypatch.setattr(call_ledger, "_GLOBAL_CALL_LEDGER", ledger)

    contract = _make_contract()
    blind_task = build_blind_review_task(ws, contract)
    src_text = "- Friday: HBM3e capex is $2B."

    def _blind_json(quote: str) -> str:
        return json.dumps(
            {
                "verdict": "APPROVE",
                "identified_gaps": [],
                "items": [
                    {
                        "target_id": "REQ-HBM-01",
                        "verdict": "APPROVE",
                        "rule_id": "RULE-SEMANTIC-BLIND",
                        "reason": "Supported.",
                        "citations": [quote],
                    }
                ],
            }
        )

    reviewer = SubscribedReviewer(workspace_path=ws)
    # 1. Blind review fixes bad quote on the 1-shot retry
    reviewer._invoke_cli = MagicMock(  # type: ignore[method-assign]
        side_effect=[
            _blind_json("On Friday: HBM3e capex is $2B."),
            _blind_json("- Friday: HBM3e capex is $2B."),
        ]
    )
    blind_res = reviewer.review_blind(
        blind_task, sources_text={"src-1": src_text}, workspace_path=ws
    )
    assert blind_res.verdict == ReviewVerdict.APPROVE
    assert reviewer._invoke_cli.call_count == 2
    retry_prompt = reviewer._invoke_cli.call_args_list[1].args[0]
    assert "PROTOCOL RETRY" in retry_prompt
    assert "On Friday: HBM3e capex is $2B." in retry_prompt

    # 2. Still ungrounded after 1 retry -> fail-closed after exactly 2 calls
    reviewer._invoke_cli = MagicMock(  # type: ignore[method-assign]
        side_effect=[
            _blind_json("On Friday: HBM3e capex is $2B."),
            _blind_json("Still altered quote."),
        ]
    )
    with pytest.raises(
        SubscribedReviewerError, match="Review citations are not in permitted materials"
    ):
        reviewer.review_blind(blind_task, sources_text={"src-1": src_text}, workspace_path=ws)
    assert reviewer._invoke_cli.call_count == 2

    # 3. Compare review fixes bad quote on the 1-shot retry
    pkg = ResultPackage(
        run_id=contract.run_id,
        contract_id=contract.contract_id,
        contract_hash=contract.compute_hash(),
        executor_id="test",
        completeness=Completeness.COMPLETE,
        proposed_claims=[
            ProposedClaim(
                claim_id="clm-1",
                title="HBM",
                statement="HBM3e capex is $2B.",
                claim_type=ClaimType.FACT,
                confidence=ConfidenceLevel.MEDIUM,
            )
        ],
    )
    compare_task = build_compare_review_task(ws, contract, pkg, blind_res.compute_hash())

    def _compare_json(quote: str) -> str:
        return json.dumps(
            {
                "verdict": "APPROVE",
                "identified_gaps": [],
                "items": [
                    {
                        "target_id": "clm-1",
                        "verdict": "APPROVE",
                        "rule_id": "RULE-SEMANTIC-COMPARE",
                        "reason": "Verified.",
                        "citations": [quote],
                    }
                ],
            }
        )

    reviewer._invoke_cli = MagicMock(  # type: ignore[method-assign]
        side_effect=[
            _compare_json("On Friday: HBM3e capex is $2B."),
            _compare_json("- Friday: HBM3e capex is $2B."),
        ]
    )
    compare_res = reviewer.review_compare(
        compare_task, blind_res, sources_text={"src-1": src_text}, workspace_path=ws
    )
    assert compare_res.verdict == ReviewVerdict.APPROVE
    assert reviewer._invoke_cli.call_count == 2
