"""Unit tests for H-2 runner provenance, time_scope, evidence synthesis, and prompt schema."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from irh.application.html_visualizer import build_workspace_visualization_bundle
from irh.application.runner import (
    ControlledRunner,
    _build_claim_time_scope,
    build_result_diff,
)
from irh.application.scenario_matrix import build_cross_period_metric_matrix
from irh.application.state_authority import StateAuthority
from irh.application.workspace import init_workspace
from irh.contracts.canonical import (
    ClaimType,
    ConfidenceLevel,
    LinkRelation,
    ObjectKind,
)
from irh.contracts.context import ContextSlice
from irh.contracts.diff import CommitDisposition, CreateRevisionOp
from irh.contracts.exchange import ExchangeFile, ExchangeKind, ExchangeManifest
from irh.contracts.research import BudgetRequirements, QuestionType, ResearchContract
from irh.contracts.result import (
    Citation,
    Completeness,
    ExecutionUsage,
    ProposedClaim,
    ProposedEvidence,
    ResultPackage,
)
from irh.domain.common import NumericFact, TemporalPrecision, WorkspaceMode
from irh.infrastructure.executors.subscribed import (
    SubscribedAgentExecutor,
    SubscribedExecutorError,
)
from irh.ports.clock import SimulatedClock


def _create_contract(
    tmp_path: Path, *, run_id: str = "run-prov-1"
) -> tuple[Path, ResearchContract]:
    ws = tmp_path / f"ws_{run_id}"
    clock = SimulatedClock("2026-10-01T00:00:00Z")
    init_workspace(ws, mode=WorkspaceMode.FIXTURE, topic_id="semi-cap", clock=clock)
    runner = ControlledRunner(ws, clock=clock)
    try:
        _, contract = runner.create_run(
            question="What is Micron's HBM wafer capacity in 2026-Q4?",
            question_type=QuestionType.FACTUAL,
            run_id=run_id,
        )
    finally:
        runner.close()
    return ws, contract


def test_build_result_diff_synthesizes_evidence_and_feeds_metric_matrix(tmp_path: Path) -> None:
    """Citations + numeric_facts + valid_from synthesize Evidence, links, and matrix rows."""
    ws, contract = _create_contract(tmp_path, run_id="run-prov-synth")
    quote = "Micron HBM wafer capacity reaches 30 kWSPM in 2026-Q4."
    metric_fact = NumericFact(
        raw_text="30 kWSPM",
        value="30",
        unit="kWSPM",
        period="2026-Q4",
        basis="HBM wafer capacity",
    )
    pkg = ResultPackage(
        contract_id=contract.contract_id,
        contract_hash=contract.compute_hash(),
        run_id=contract.run_id,
        executor_id="fixture-exec",
        completeness=Completeness.COMPLETE,
        requirement_manifest=dict.fromkeys(contract.requirement_ids, "MET"),
        proposed_claims=[
            ProposedClaim(
                claim_id="clm-micron-2026q4",
                title="Micron HBM wafer capacity",
                statement=quote,
                claim_type=ClaimType.FACT,
                confidence=ConfidenceLevel.MEDIUM,
                valid_from="2026-Q4",
                numeric_facts=[metric_fact],
                citations=[
                    Citation(
                        source_id="src-micron",
                        snapshot_id="snap-micron-1",
                        locator="p.4",
                        text_hash=hashlib.sha256(quote.encode("utf-8")).hexdigest(),
                        quote=quote,
                    )
                ],
            )
        ],
        proposed_evidence=[],
        proposed_links=[],
        usage=ExecutionUsage(tokens_used=None, cost_usd=None, external_calls=1),
        simulated=True,
    )

    diff = build_result_diff(
        contract,
        pkg,
        qa_digest="qa-digest-synth",
        mode=WorkspaceMode.FIXTURE,
        controlled_support=False,
    )

    create_ops = [op for op in diff.operations if isinstance(op, CreateRevisionOp)]
    claim_ops = [op for op in create_ops if op.revision.kind == ObjectKind.CLAIM]
    ev_ops = [op for op in create_ops if op.revision.kind == ObjectKind.EVIDENCE]
    assert len(claim_ops) == 1
    assert len(ev_ops) == 1

    claim_payload = claim_ops[0].revision.payload
    assert claim_payload["time_scope"] is not None
    assert claim_payload["time_scope"]["precision"] == TemporalPrecision.QUARTER.value
    assert claim_payload["time_scope"]["normalized_value"] == "2026-Q4"
    assert claim_payload["time_scope"]["basis"] == "claim_validity_window"

    ev_op = ev_ops[0]
    assert ev_op.revision.object_id.startswith("ev-")
    assert ev_op.revision.payload["extracted_text"] == quote
    assert len(ev_op.revision.payload["numeric_facts"]) == 1
    assert ev_op.revision.payload["numeric_facts"][0]["value"] == "30"
    assert ev_op.revision.payload["numeric_facts"][0]["unit"] == "kWSPM"
    assert len(ev_op.revision.payload["temporal_facts"]) == 1
    assert (
        ev_op.revision.payload["temporal_facts"][0]["precision"] == TemporalPrecision.QUARTER.value
    )
    assert len(ev_op.links) == 1
    assert ev_op.links[0].owner_id == ev_op.revision.object_id
    assert ev_op.links[0].target_id == "clm-micron-2026q4"
    assert ev_op.links[0].relation == LinkRelation.SUPPORTS

    auth = StateAuthority(ws, clock=SimulatedClock("2026-10-01T00:01:00Z"))
    try:
        outcome = auth.submit_diff(diff, run_id=contract.run_id)
        assert outcome.disposition == CommitDisposition.COMMITTED
        ev_links = auth.get_links_for_revision(ev_op.revision.object_id, 1)
        assert len(ev_links) == 1
        assert ev_links[0].target_id == "clm-micron-2026q4"
        assert ev_links[0].relation == LinkRelation.SUPPORTS
    finally:
        auth.close()

    bundle = build_workspace_visualization_bundle(ws)
    v1_snap = bundle["version_snapshots"]["1"]
    matrix = build_cross_period_metric_matrix(v1_snap)
    assert matrix["row_count"] >= 1
    assert any(
        row["unit"] == "kWSPM" and row["latest_value"] == "30" and row["latest_period"] == "2026-Q4"
        for row in matrix["rows"]
    )


def test_build_result_diff_preserves_explicit_evidence_without_duplication(tmp_path: Path) -> None:
    """Explicit ProposedEvidence matching a citation prevents duplicate Evidence synthesis."""
    _, contract = _create_contract(tmp_path, run_id="run-prov-explicit")
    quote = "HBM4 bit growth reaches 45% in 2026."
    cit_fact = NumericFact(
        raw_text="45%",
        value="45",
        unit="%",
        period="2026",
        basis="bit growth",
    )
    claim_fact = NumericFact(
        raw_text="45%",
        value="45",
        unit="%",
        period="2026",
        basis="bit growth",
    )
    extra_claim_fact = NumericFact(
        raw_text="1200 GB/s",
        value="1200",
        unit="GB/s",
        period="2026",
        basis="bandwidth",
    )

    pkg = ResultPackage(
        contract_id=contract.contract_id,
        contract_hash=contract.compute_hash(),
        run_id=contract.run_id,
        executor_id="fixture-exec",
        completeness=Completeness.COMPLETE,
        requirement_manifest=dict.fromkeys(contract.requirement_ids, "MET"),
        proposed_claims=[
            ProposedClaim(
                claim_id="clm-hbm4-growth",
                title="HBM4 Growth",
                statement=quote,
                claim_type=ClaimType.FACT,
                confidence=ConfidenceLevel.MEDIUM,
                valid_from="2026-10-18",
                numeric_facts=[claim_fact, extra_claim_fact],
                citations=[
                    Citation(
                        source_id="src-1",
                        snapshot_id="snap-1",
                        locator="sec.2",
                        text_hash=hashlib.sha256(quote.encode("utf-8")).hexdigest(),
                        quote=quote,
                        numeric_fact=cit_fact,
                    )
                ],
            )
        ],
        proposed_evidence=[
            ProposedEvidence(
                evidence_id="ev-explicit-1",
                claim_id="clm-hbm4-growth",
                snapshot_id="snap-1",
                locator="sec.2",
                quote=quote,
                quote_hash=hashlib.sha256(quote.encode("utf-8")).hexdigest(),
            )
        ],
        proposed_links=[],
        simulated=True,
    )

    diff = build_result_diff(
        contract,
        pkg,
        qa_digest="qa-digest-explicit",
        mode=WorkspaceMode.FIXTURE,
        controlled_support=False,
    )

    create_ops = [op for op in diff.operations if isinstance(op, CreateRevisionOp)]
    ev_ops = [op for op in create_ops if op.revision.kind == ObjectKind.EVIDENCE]
    assert len(ev_ops) == 1
    assert ev_ops[0].revision.object_id == "ev-explicit-1"

    # Deduplicated: cit_fact == claim_fact so only 2 distinct NumericFacts remain
    attached_facts = ev_ops[0].revision.payload["numeric_facts"]
    assert len(attached_facts) == 2
    assert {f["value"] for f in attached_facts} == {"45", "1200"}
    assert len(ev_ops[0].revision.payload["temporal_facts"]) == 1
    assert (
        ev_ops[0].revision.payload["temporal_facts"][0]["precision"] == TemporalPrecision.DAY.value
    )


def test_build_result_diff_controlled_support_and_uncited_claim_edge_case(tmp_path: Path) -> None:
    """controlled_support=True suppresses Evidence->Claim links; uncited claims do not crash."""
    _, contract = _create_contract(tmp_path, run_id="run-prov-ctrl")
    quote = "Capex rises to $15B in FY2026Q2."
    fact_with_cit = NumericFact(raw_text="$15B", value="15", unit="USD_B", period="FY2026Q2")
    fact_without_cit = NumericFact(raw_text="20%", value="20", unit="%", period="2026")

    pkg = ResultPackage(
        contract_id=contract.contract_id,
        contract_hash=contract.compute_hash(),
        run_id=contract.run_id,
        executor_id="fixture-exec",
        completeness=Completeness.COMPLETE,
        requirement_manifest=dict.fromkeys(contract.requirement_ids, "MET"),
        proposed_claims=[
            ProposedClaim(
                claim_id="clm-cited",
                title="Capex",
                statement=quote,
                valid_from="FY2026Q2",
                numeric_facts=[fact_with_cit],
                citations=[
                    Citation(
                        source_id="src-1",
                        snapshot_id="snap-1",
                        locator="p.1",
                        text_hash=hashlib.sha256(quote.encode("utf-8")).hexdigest(),
                        quote=quote,
                    )
                ],
            ),
            ProposedClaim(
                claim_id="clm-uncited",
                title="Margin",
                statement="Operating margin reaches 20%.",
                valid_from="2026",
                numeric_facts=[fact_without_cit],
                citations=[],
            ),
        ],
        proposed_evidence=[],
        proposed_links=[],
        simulated=True,
    )

    diff = build_result_diff(
        contract,
        pkg,
        qa_digest="qa-digest-ctrl",
        mode=WorkspaceMode.FIXTURE,
        controlled_support=True,
    )
    create_ops = [op for op in diff.operations if isinstance(op, CreateRevisionOp)]
    ev_ops = [op for op in create_ops if op.revision.kind == ObjectKind.EVIDENCE]
    claim_ops = [op for op in create_ops if op.revision.kind == ObjectKind.CLAIM]

    assert len(claim_ops) == 2
    assert len(ev_ops) == 1
    assert ev_ops[0].links == []

    uncited_claim = next(op for op in claim_ops if op.revision.object_id == "clm-uncited")
    assert uncited_claim.revision.payload["time_scope"]["precision"] == TemporalPrecision.YEAR.value


def test_build_claim_time_scope_precisions() -> None:
    """Verify _build_claim_time_scope precision detection and range formatting."""
    assert _build_claim_time_scope(None, None) is None
    assert _build_claim_time_scope("   ", "") is None

    instant = _build_claim_time_scope("2026-10-18T12:00:00Z", None)
    assert instant is not None and instant.precision == TemporalPrecision.INSTANT

    day = _build_claim_time_scope("2026-10-18", "2026-10-31")
    assert day is not None
    assert day.precision == TemporalPrecision.DAY
    assert day.raw_text == "2026-10-18..2026-10-31"
    assert day.normalized_value == "2026-10-18"
    assert day.basis == "claim_validity_window"

    month = _build_claim_time_scope(None, "2026-10")
    assert month is not None and month.precision == TemporalPrecision.MONTH

    for q in ("2026-Q4", "2026Q4", "CY2026Q1", "fy26q2"):
        q_val = _build_claim_time_scope(q, None)
        assert q_val is not None and q_val.precision == TemporalPrecision.QUARTER

    year = _build_claim_time_scope("2026", None)
    assert year is not None and year.precision == TemporalPrecision.YEAR

    unknown = _build_claim_time_scope("late 2026", None)
    assert unknown is not None and unknown.precision == TemporalPrecision.UNKNOWN


def test_subscribed_executor_prompt_includes_optional_provenance_fields(tmp_path: Path) -> None:
    """_build_prompt exposes optional valid_from and numeric_facts in result_shape and rules."""
    bundle = tmp_path / "relay_bundle"
    sources_dir = bundle / "sources"
    sources_dir.mkdir(parents=True)
    source_text = "Micron targets 30 kWSPM HBM capacity in 2026-Q4."
    source_bytes = source_text.encode("utf-8")
    source_hash = hashlib.sha256(source_bytes).hexdigest()
    (sources_dir / f"{source_hash}.bin").write_bytes(source_bytes)

    ctx = ContextSlice(
        topic_id="semi-cap",
        base_state_version=1,
        evidence=[],
        claims=[],
    )
    (bundle / "context.json").write_text(ctx.model_dump_json(), encoding="utf-8")

    contract = ResearchContract(
        contract_id="c-prov-prompt",
        version=1,
        run_id="r-prov-prompt",
        topic_id="semi-cap",
        base_state_version=1,
        policy_id="pol-default",
        question="What is Micron's HBM capacity target?",
        question_type=QuestionType.FACTUAL,
        purpose="Verify prompt provenance guidance",
        context=ctx,
        requirement_ids=["REQ-1"],
        permitted_source_ids=["src-micron"],
        permitted_artifact_hashes=[source_hash],
        knowledge_cutoff="2026-10-01T00:00:00Z",
        budget=BudgetRequirements(max_tokens=1000, max_external_calls=1),
    )
    (bundle / "contract.json").write_text(contract.model_dump_json(), encoding="utf-8")

    binding = {
        "bindings": [
            {
                "source_id": "src-micron",
                "snapshot_id": "snap-micron-1",
                "raw_hash": source_hash,
                "normalized_hash": source_hash,
            }
        ]
    }
    binding_bytes = json.dumps(binding, sort_keys=True).encode("utf-8")
    (bundle / "source-bindings.json").write_bytes(binding_bytes)

    c_bytes = (bundle / "contract.json").read_bytes()
    ctx_bytes = (bundle / "context.json").read_bytes()
    manifest = ExchangeManifest(
        manifest_id="m-prov-prompt",
        exchange_kind=ExchangeKind.RESEARCH_EXPORT,
        contract_id=contract.contract_id,
        run_id=contract.run_id,
        files=[
            ExchangeFile(
                path="contract.json",
                sha256=hashlib.sha256(c_bytes).hexdigest(),
                byte_size=len(c_bytes),
                media_type="application/json",
            ),
            ExchangeFile(
                path="context.json",
                sha256=hashlib.sha256(ctx_bytes).hexdigest(),
                byte_size=len(ctx_bytes),
                media_type="application/json",
            ),
            ExchangeFile(
                path="source-bindings.json",
                sha256=hashlib.sha256(binding_bytes).hexdigest(),
                byte_size=len(binding_bytes),
                media_type="application/json",
            ),
            ExchangeFile(
                path=f"sources/{source_hash}.bin",
                sha256=source_hash,
                byte_size=len(source_bytes),
                media_type="application/octet-stream",
            ),
        ],
        permitted_artifacts=[source_hash],
        created_at="2026-10-01T00:00:00Z",
    )
    (bundle / "exchange-manifest.json").write_text(manifest.model_dump_json(), encoding="utf-8")

    executor = SubscribedAgentExecutor(provider="codex")
    prompts: list[str] = []

    def capture(
        prompt: str,
        run_id: str | None = None,
        isolated_dir: Path | None = None,
        max_attempts: int = 2,
    ) -> tuple[str, int | None]:
        prompts.append(prompt)
        raise SubscribedExecutorError("captured prompt")

    executor._invoke_cli = capture  # type: ignore[method-assign]
    with pytest.raises(SubscribedExecutorError, match="captured prompt"):
        executor.execute_relay_bundle(bundle)

    assert len(prompts) == 1
    prompt_text = prompts[0]
    assert '"valid_from": "2026-Q4"' in prompt_text
    assert '"numeric_facts": [' in prompt_text
    assert '"raw_text":' in prompt_text
    assert '"value":' in prompt_text
    assert '"unit":' in prompt_text
    assert '"period":' in prompt_text
    assert "are optional:" in prompt_text

    # Confirm minimal LLM JSON omitting valid_from and numeric_facts still validates cleanly
    minimal_payload = {
        "contract_id": contract.contract_id,
        "contract_hash": contract.compute_hash(),
        "run_id": contract.run_id,
        "executor_id": "codex-test",
        "completeness": "COMPLETE",
        "requirement_manifest": {"REQ-1": "MET"},
        "proposed_claims": [
            {
                "claim_id": f"claim-{contract.run_id}-1",
                "title": "Micron HBM",
                "statement": source_text,
                "claim_type": "fact",
                "confidence": "medium",
                "citations": [
                    {
                        "source_id": "src-micron",
                        "snapshot_id": "snap-micron-1",
                        "locator": "p.1",
                        "text_hash": source_hash,
                        "quote": source_text,
                    }
                ],
            }
        ],
        "cited_sources": [
            {
                "source_id": "src-micron",
                "snapshot_id": "snap-micron-1",
                "locator": "p.1",
                "text_hash": source_hash,
                "quote": source_text,
            }
        ],
        "usage": {"tokens_used": None, "cost_usd": None, "external_calls": 1},
        "simulated": False,
    }
    parsed = ResultPackage.model_validate(minimal_payload)
    assert parsed.proposed_claims[0].valid_from is None
    assert parsed.proposed_claims[0].numeric_facts == []
