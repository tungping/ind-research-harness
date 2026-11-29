"""Unit tests for O3 data contracts: ResearchContract, ResultPackage, ReviewTask, ExchangeManifest."""

import pytest
from pydantic import ValidationError

from irh.contracts.canonical import ConfidenceLevel
from irh.contracts.context import ContextSlice
from irh.contracts.exchange import ExchangeFile
from irh.contracts.research import (
    BudgetRequirements,
    QuestionType,
    ResearchContract,
    ResearchDepth,
)
from irh.contracts.result import (
    Citation,
    Completeness,
    ExecutionUsage,
    ProposedClaim,
    ResultPackage,
)
from irh.domain.common import NumericFact


def test_research_budget_can_explicitly_accept_unknown_provider_cost() -> None:
    budget = BudgetRequirements(
        max_cost_usd=None,
        cost_status="UNKNOWN_ACCEPTED",
        max_external_calls=1,
    )

    assert budget.max_cost_usd is None
    assert budget.cost_status == "UNKNOWN_ACCEPTED"
    assert budget.max_external_calls == 1


def test_research_budget_does_not_encode_unknown_cost_as_zero() -> None:
    with pytest.raises(ValidationError, match="must not be represented as a number"):
        BudgetRequirements(max_cost_usd="0", cost_status="UNKNOWN_ACCEPTED")

    with pytest.raises(ValidationError, match="requires a numeric max_cost_usd"):
        BudgetRequirements(max_cost_usd=None, cost_status="KNOWN_LIMIT")


def test_research_contract_hash_and_immutability() -> None:
    context = ContextSlice(
        topic_id="test-topic",
        base_state_version=1,
    )
    contract = ResearchContract(
        contract_id="contract-001",
        version=1,
        run_id="run-001",
        topic_id="test-topic",
        base_state_version=1,
        policy_id="pol-001",
        question="What is the packaging yield for ComputeCo-A?",
        question_type=QuestionType.FACTUAL,
        purpose="Evaluate yield claims",
        depth=ResearchDepth.STANDARD,
        context=context,
        requirement_ids=["REQ-1", "REQ-2"],
        permitted_source_ids=["src-1"],
        permitted_artifact_hashes=["hash1", "hash2"],
        knowledge_cutoff="2026-09-01T00:00:00Z",
    )

    h1 = contract.compute_hash()
    assert isinstance(h1, str) and len(h1) == 64
    assert contract.compute_hash() == h1

    # Extra fields forbidden
    with pytest.raises(ValidationError):
        ResearchContract(
            **contract.model_dump(),
            extra_field="disallowed",  # type: ignore[call-arg]
        )


def test_result_package_model_validation() -> None:
    pkg = ResultPackage(
        contract_id="contract-001",
        contract_hash="0" * 64,
        run_id="run-001",
        executor_id="exec-001",
        completeness=Completeness.COMPLETE,
        requirement_manifest={"REQ-1": "MET", "REQ-2": "MET"},
        proposed_claims=[
            ProposedClaim(
                claim_id="clm-1",
                title="Yield Rate",
                statement="Packaging yield improved to 85%",
                confidence=ConfidenceLevel.MEDIUM,
                citations=[
                    Citation(
                        source_id="src-1",
                        snapshot_id="snap-1",
                        locator="p.2",
                        text_hash="abc",
                        quote="Yield improved to 85%",
                        numeric_fact=NumericFact(
                            raw_text="85%",
                            value="85.0",
                            unit="percent",
                            source_locator="p.2",
                        ),
                    )
                ],
            )
        ],
        usage=ExecutionUsage(tokens_used=100, cost_usd="0", external_calls=0),
        simulated=False,
    )

    assert pkg.completeness == Completeness.COMPLETE
    assert len(pkg.proposed_claims) == 1
    assert pkg.compute_hash() is not None


def test_exchange_manifest_path_traversal_prevention() -> None:
    # Valid relative path succeeds
    f1 = ExchangeFile(
        path="sources/data.bin",
        byte_size=10,
        sha256="abc",
        media_type="application/octet-stream",
    )
    assert f1.path == "sources/data.bin"

    # Absolute path forbidden
    with pytest.raises(ValidationError, match="must not be absolute"):
        ExchangeFile(
            path="/etc/passwd",
            byte_size=10,
            sha256="abc",
            media_type="text/plain",
        )

    # Parent traversal forbidden
    with pytest.raises(ValidationError, match="forbidden parent traversal"):
        ExchangeFile(
            path="../sensitive.txt",
            byte_size=10,
            sha256="abc",
            media_type="text/plain",
        )
