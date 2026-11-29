"""Unit tests for P1-2 DomainPack calendar alignment, unit conversion, and QA-NUM-02 share conservation."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

from irh.application.ingest import ingest_manifest
from irh.application.planner import ContractPlanner
from irh.application.qa import QAEngine, QAVerdict
from irh.application.workspace import init_workspace
from irh.contracts.canonical import ConfidenceLevel
from irh.contracts.research import QuestionType
from irh.contracts.result import (
    Citation,
    Completeness,
    ExecutionUsage,
    ProposedClaim,
    ResultPackage,
)
from irh.domain.common import NumericFact, WorkspaceMode
from irh.domain.domain_normalization import (
    align_fiscal_period,
    are_units_compatible,
    convert_unit_value,
)
from irh.domain.domain_pack import load_domain_pack


def test_fiscal_quarter_alignment_and_unit_conversion_primitives() -> None:
    pack = load_domain_pack("semiconductor")

    # Micron offset = -1 quarter: FY26Q1 -> CY2025Q4
    assert align_fiscal_period(pack, "FY26Q1", owner_hint="Micron Technology") == "CY2025Q4"
    assert align_fiscal_period(pack, "1QFY26", owner_hint="MU earnings") == "CY2025Q4"
    # NVIDIA offset = -4 quarters: FY2026Q1 -> CY2025Q1
    assert align_fiscal_period(pack, "FY2026-Q1", owner_hint="NVIDIA Corp") == "CY2025Q1"
    # Standard calendar quarters normalize to CY<YYYY>Q<Q>
    assert align_fiscal_period(pack, "2025-Q4") == "CY2025Q4"
    assert align_fiscal_period(pack, "4Q25") == "CY2025Q4"
    # Unconfigured company fiscal period remains distinct from calendar quarter
    assert align_fiscal_period(pack, "FY26Q1", owner_hint="UnmappedCo") == "FY2026Q1"
    assert (
        align_fiscal_period(pack, "FY26Q1", owner_hint="Cumulative multiple formula simulation")
        == "FY2026Q1"
    )
    # Unit group conversions
    assert are_units_compatible(pack, "kWSPM", "WSPM")
    assert convert_unit_value(pack, Decimal("15"), "kWSPM", "WSPM") == Decimal("15000")
    assert convert_unit_value(pack, Decimal("2.5"), "TB", "GB") == Decimal("2560.0")
    assert convert_unit_value(pack, Decimal("150"), "bps", "%") == Decimal("1.50")
    assert convert_unit_value(pack, Decimal("10"), "WSPM", "GB") is None


def test_qa_num01_domain_pack_fiscal_alignment_and_unit_scale_validation(
    temp_dir: Path,
) -> None:
    ws_path = temp_dir / "ws_semi_norm"
    init_workspace(ws_path, mode=WorkspaceMode.OFFLINE)

    data_dir = temp_dir / "data"
    data_dir.mkdir()
    src_text = (
        "Micron reported FY26Q1 HBM capacity reached 15 kWSPM, "
        "while gross margin expanded by 150 bps in FY26Q1."
    )
    (data_dir / "micron.txt").write_text(src_text, encoding="utf-8")
    manifest = {
        "manifest_id": "m-micron",
        "sources": [
            {
                "path": "micron.txt",
                "source_type": "txt",
                "publisher": "Micron",
                "canonical_locator": "https://example.com/micron-fy26q1",
                "identity_key": "micron:fy26q1",
                "published_at": "2025-12-20",
            }
        ],
    }
    (data_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    ingest_res = ingest_manifest(ws_path, data_dir / "manifest.json")
    item = ingest_res.items[0]

    planner = ContractPlanner(ws_path)
    contract = planner.plan_contract(
        question="What was Micron's CY2025Q4 HBM capacity in WSPM?",
        question_type=QuestionType.FACTUAL,
    )

    # Claim 1: valid fiscal alignment (FY26Q1 -> CY2025Q4) + valid unit scale (15 kWSPM -> 15000 WSPM)
    # Claim 2: invalid unit scale arithmetic (15 kWSPM -> 12000 WSPM) -> QA-NUM-01 FAIL
    pkg = ResultPackage(
        contract_id=contract.contract_id,
        contract_hash=contract.compute_hash(),
        run_id=contract.run_id,
        executor_id="exec-1",
        completeness=Completeness.COMPLETE,
        requirement_manifest=dict.fromkeys(contract.requirement_ids, "MET"),
        proposed_claims=[
            ProposedClaim(
                claim_id="clm-aligned-ok",
                title="Micron CY2025Q4 HBM Capacity",
                statement="Micron CY2025Q4 HBM capacity reached 15000 WSPM.",
                confidence=ConfidenceLevel.MEDIUM,
                citations=[
                    Citation(
                        source_id=item.source_id,
                        snapshot_id=item.snapshot_id,
                        locator="p.1",
                        text_hash="dummy",
                        quote="Micron reported FY26Q1 HBM capacity reached 15 kWSPM",
                        numeric_fact=NumericFact(
                            raw_text="15 kWSPM",
                            value="15",
                            unit="kWSPM",
                            period="FY26Q1",
                        ),
                    )
                ],
                numeric_facts=[
                    NumericFact(
                        raw_text="15000 WSPM",
                        value="15000",
                        unit="WSPM",
                        period="CY2025Q4",
                    )
                ],
            ),
            ProposedClaim(
                claim_id="clm-bad-scale",
                title="Micron Bad Conversion",
                statement="Micron CY2025Q4 HBM capacity was 12000 WSPM.",
                confidence=ConfidenceLevel.MEDIUM,
                citations=[
                    Citation(
                        source_id=item.source_id,
                        snapshot_id=item.snapshot_id,
                        locator="p.1",
                        text_hash="dummy",
                        quote="Micron reported FY26Q1 HBM capacity reached 15 kWSPM",
                        numeric_fact=NumericFact(
                            raw_text="15 kWSPM",
                            value="15",
                            unit="kWSPM",
                            period="FY26Q1",
                        ),
                    )
                ],
                numeric_facts=[
                    NumericFact(
                        raw_text="12000 WSPM",
                        value="12000",
                        unit="WSPM",
                        period="CY2025Q4",
                    )
                ],
            ),
        ],
        usage=ExecutionUsage(),
        simulated=False,
    )

    qa = QAEngine(ws_path)
    report = qa.evaluate(contract, pkg)
    qa.close()

    num01 = {c.target_id: c for c in report.checks if c.rule_id == "QA-NUM-01"}
    assert num01["clm-aligned-ok"].verdict is QAVerdict.PASS
    assert num01["clm-bad-scale"].verdict is QAVerdict.FAIL
    assert "expected 15000, but claim asserts 12000" in num01["clm-bad-scale"].reason


def test_qa_num02_share_conservation_across_fiscal_aligned_cohorts(
    temp_dir: Path,
) -> None:
    ws_path = temp_dir / "ws_share_conservation"
    init_workspace(ws_path, mode=WorkspaceMode.OFFLINE)

    data_dir = temp_dir / "data"
    data_dir.mkdir()
    src_text = (
        "In 2025-Q4, SK Hynix HBM market share was 52% and Samsung HBM market share was 38%. "
        "Micron reported FY26Q1 HBM market share of 14%."
    )
    (data_dir / "shares.txt").write_text(src_text, encoding="utf-8")
    manifest = {
        "manifest_id": "m-shares",
        "sources": [
            {
                "path": "shares.txt",
                "source_type": "txt",
                "publisher": "TrendForce",
                "canonical_locator": "https://example.com/hbm-shares",
                "identity_key": "tf:hbm:shares",
                "published_at": "2026-01-05",
            }
        ],
    }
    (data_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    ingest_res = ingest_manifest(ws_path, data_dir / "manifest.json")
    item = ingest_res.items[0]

    planner = ContractPlanner(ws_path)
    contract = planner.plan_contract(
        question="What were the CY2025Q4 HBM market shares?",
        question_type=QuestionType.FACTUAL,
    )

    # 52% + 38% (2025-Q4 -> CY2025Q4) + 14% (Micron FY26Q1 -> CY2025Q4) = 104% > 100.5% -> FAIL
    pkg = ResultPackage(
        contract_id=contract.contract_id,
        contract_hash=contract.compute_hash(),
        run_id=contract.run_id,
        executor_id="exec-1",
        completeness=Completeness.COMPLETE,
        requirement_manifest=dict.fromkeys(contract.requirement_ids, "MET"),
        proposed_claims=[
            ProposedClaim(
                claim_id="clm-hynix-samsung",
                title="Hynix and Samsung HBM Market Share",
                statement="In 2025-Q4, SK Hynix HBM market share was 52% and Samsung HBM market share was 38%.",
                confidence=ConfidenceLevel.MEDIUM,
                citations=[
                    Citation(
                        source_id=item.source_id,
                        snapshot_id=item.snapshot_id,
                        locator="p.1",
                        text_hash="dummy",
                        quote="In 2025-Q4, SK Hynix HBM market share was 52% and Samsung HBM market share was 38%.",
                    )
                ],
                numeric_facts=[
                    NumericFact(
                        raw_text="SK Hynix HBM market share 52%",
                        value="52",
                        unit="%",
                        period="2025-Q4",
                    ),
                    NumericFact(
                        raw_text="Samsung HBM market share 38%",
                        value="38",
                        unit="%",
                        period="2025-Q4",
                    ),
                ],
            ),
            ProposedClaim(
                claim_id="clm-micron-share",
                title="Micron HBM Market Share",
                statement="Micron reported FY26Q1 HBM market share of 14%.",
                confidence=ConfidenceLevel.MEDIUM,
                citations=[
                    Citation(
                        source_id=item.source_id,
                        snapshot_id=item.snapshot_id,
                        locator="p.1",
                        text_hash="dummy",
                        quote="Micron reported FY26Q1 HBM market share of 14%.",
                    )
                ],
                numeric_facts=[
                    NumericFact(
                        raw_text="Micron FY26Q1 HBM market share 14%",
                        value="14",
                        unit="market_share_%",
                        period="FY26Q1",
                    )
                ],
            ),
        ],
        usage=ExecutionUsage(),
        simulated=False,
    )

    qa = QAEngine(ws_path)
    report = qa.evaluate(contract, pkg)
    qa.close()

    num02 = [c for c in report.checks if c.rule_id == "QA-NUM-02"]
    assert len(num02) == 2
    assert all(c.verdict is QAVerdict.FAIL for c in num02)
    assert "sum to 104% (> 100.5%)" in num02[0].reason


def test_switching_workspace_domain_pack_toml_reconfigures_qa_without_code_changes(
    temp_dir: Path,
) -> None:
    """Acceptance check: swapping config/domain.toml & workspace.toml domain switches units/calendars."""
    ws_path = temp_dir / "ws_custom_env"
    init_workspace(ws_path, mode=WorkspaceMode.OFFLINE)

    # Switch workspace to a custom environmental/chemical domain pack (mg/kg <-> ug/kg)
    ws_toml = (ws_path / "workspace.toml").read_text(encoding="utf-8")
    (ws_path / "workspace.toml").write_text(
        ws_toml.replace('domain = "semiconductor"', 'domain = "env-testing"'),
        encoding="utf-8",
    )
    (ws_path / "config" / "domain.toml").write_text(
        """
schema_version = "irh-domain-pack.v1"
domain_id = "env-testing"
playbook_id = "env-testing-playbook"
playbook_version = "env-testing-v0.1.0"
name = "环境与工业理化检测"
analyst_role = "industrial quality and chemical testing analyst"

[normalization.units]
"ug/kg" = { group = "mass_fraction_ppb", scale = "1" }
"mg/kg" = { group = "mass_fraction_ppb", scale = "1000" }

[anomaly]
threshold_id = "env-testing-relative-change"
threshold_version = "env-testing-v0.1.0"
minimum_relative_change = "0.10"

[[checks]]
check_slug = "limit-of-detection"
category = "metric_units"
instruction = "Verify limit of detection and mass fraction units."
completion_evidence = "Lab report locator."
""",
        encoding="utf-8",
    )

    data_dir = temp_dir / "data"
    data_dir.mkdir()
    (data_dir / "lab.txt").write_text(
        "Batch B-12 residual solvent concentration measured 2.5 mg/kg.",
        encoding="utf-8",
    )
    manifest = {
        "manifest_id": "m-lab",
        "sources": [
            {
                "path": "lab.txt",
                "source_type": "txt",
                "publisher": "SGS Lab",
                "canonical_locator": "https://example.com/lab-b12",
                "identity_key": "sgs:b12",
                "published_at": "2026-02-01",
            }
        ],
    }
    (data_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    ingest_res = ingest_manifest(ws_path, data_dir / "manifest.json")
    item = ingest_res.items[0]

    planner = ContractPlanner(ws_path)
    contract = planner.plan_contract(
        question="What was the residual solvent concentration in ug/kg?",
        question_type=QuestionType.FACTUAL,
    )
    pkg = ResultPackage(
        contract_id=contract.contract_id,
        contract_hash=contract.compute_hash(),
        run_id=contract.run_id,
        executor_id="exec-1",
        completeness=Completeness.COMPLETE,
        requirement_manifest=dict.fromkeys(contract.requirement_ids, "MET"),
        proposed_claims=[
            ProposedClaim(
                claim_id="clm-lab-ok",
                title="Solvent Concentration in ug/kg",
                statement="Batch B-12 residual solvent concentration was 2500 ug/kg.",
                confidence=ConfidenceLevel.MEDIUM,
                citations=[
                    Citation(
                        source_id=item.source_id,
                        snapshot_id=item.snapshot_id,
                        locator="p.1",
                        text_hash="dummy",
                        quote="Batch B-12 residual solvent concentration measured 2.5 mg/kg.",
                        numeric_fact=NumericFact(
                            raw_text="2.5 mg/kg",
                            value="2.5",
                            unit="mg/kg",
                            period="2026-Q1",
                        ),
                    )
                ],
                numeric_facts=[
                    NumericFact(
                        raw_text="2500 ug/kg",
                        value="2500",
                        unit="ug/kg",
                        period="2026-Q1",
                    )
                ],
            )
        ],
        usage=ExecutionUsage(),
        simulated=False,
    )

    qa = QAEngine(ws_path)
    report = qa.evaluate(contract, pkg)
    qa.close()

    num01 = {c.target_id: c for c in report.checks if c.rule_id == "QA-NUM-01"}
    assert num01["clm-lab-ok"].verdict is QAVerdict.PASS
