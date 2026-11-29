"""Unit tests for P2-1 built-in multi-industry DomainPacks and patent priority-date cutoff rule."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest
from typer.testing import CliRunner

from irh.application.domain_playbook import build_domain_playbook, compile_domain_playbook
from irh.application.ingest import ingest_manifest
from irh.application.planner import ContractPlanner
from irh.application.qa import QAEngine, QAVerdict
from irh.cli.main import app
from irh.contracts.canonical import ConfidenceLevel, ObjectKind
from irh.contracts.domain_playbook import DomainCheckCategory
from irh.contracts.research import QuestionType
from irh.contracts.result import (
    Citation,
    Completeness,
    ExecutionUsage,
    ProposedClaim,
    ResultPackage,
)
from irh.contracts.watch import WatchPlanResult, WatchQueryReason, WatchResearchMode, WatchWorkItem
from irh.domain.common import ExitCode, NumericFact
from irh.domain.domain_normalization import convert_unit_value
from irh.domain.domain_pack import (
    available_domain_ids,
    load_domain_pack,
    load_workspace_domain_pack,
)

runner = CliRunner()


def test_available_builtin_domain_packs_and_schema_compliance() -> None:
    builtin_ids = set(available_domain_ids())
    assert {"semiconductor", "macro-policy", "patent-tech-dd", "failure-rca-qa"} <= builtin_ids

    for domain_id in ("macro-policy", "patent-tech-dd", "failure-rca-qa"):
        pack = load_domain_pack(domain_id)
        assert pack.domain_id == domain_id
        assert len(pack.checks) == 5
        assert {c.category for c in pack.checks} == set(DomainCheckCategory)
        assert pack.triage.falsifier
        assert pack.triage.analyze
        assert pack.triage.record
        assert pack.normalization.share is not None


@pytest.mark.parametrize("domain_id", ["macro-policy", "patent-tech-dd", "failure-rca-qa"])
def test_cli_init_and_domain_playbook_for_builtin_packs(tmp_path: Path, domain_id: str) -> None:
    ws_dir = tmp_path / f"ws_{domain_id}"
    res = runner.invoke(
        app,
        [
            "init",
            str(ws_dir),
            "--mode",
            "offline",
            "--topic",
            f"topic-{domain_id}",
            "--domain",
            domain_id,
        ],
    )
    assert res.exit_code == ExitCode.SUCCESS, res.output

    ws_pack = load_workspace_domain_pack(ws_dir)
    assert ws_pack.domain_id == domain_id

    playbook_empty = build_domain_playbook(ws_dir)
    assert playbook_empty.status == "empty"
    assert playbook_empty.domain == domain_id
    assert playbook_empty.playbook_id == ws_pack.playbook_id
    assert playbook_empty.playbook_version == ws_pack.playbook_version

    watch_plan = WatchPlanResult(
        status="ok",
        topic_id=f"topic-{domain_id}",
        state_version=1,
        work_items=[
            WatchWorkItem(
                work_item_id="watch-item-" + ("1" * 24),
                query=f"Verify {domain_id} primary evidence",
                reason=WatchQueryReason.UNRESOLVED_QUESTION,
                source_object_type=ObjectKind.QUESTION,
                source_object_id="q-1",
                priority=1,
                sort_key="01|question|q-1|fact_verification|Verify",
                research_mode=WatchResearchMode.FACT_VERIFICATION,
                verification_steps=["Step 1"],
                completion_evidence=["Evidence 1"],
            )
        ],
        explanation="fixture",
    )
    compiled = compile_domain_playbook(watch_plan, domain=domain_id)
    assert compiled.status == "ok"
    assert compiled.domain == domain_id
    assert len(compiled.items) == 1
    assert len(compiled.items[0].checks) == 5
    assert {c.category for c in compiled.items[0].checks} == set(DomainCheckCategory)


def test_unit_conversion_across_builtin_domain_packs() -> None:
    rca_pack = load_domain_pack("failure-rca-qa")
    assert convert_unit_value(rca_pack, Decimal("10000"), "dppm", "%") == Decimal("1")
    assert convert_unit_value(rca_pack, Decimal("1"), "%", "dppm") == Decimal("10000")
    assert convert_unit_value(rca_pack, Decimal("500"), "mohm", "ohm") == Decimal("0.5")

    patent_pack = load_domain_pack("patent-tech-dd")
    assert convert_unit_value(patent_pack, Decimal("1.5"), "um", "nm") == Decimal("1500")
    assert convert_unit_value(patent_pack, Decimal("2.4"), "ghz", "mhz") == Decimal("2400")

    macro_pack = load_domain_pack("macro-policy")
    assert convert_unit_value(macro_pack, Decimal("25"), "bps", "%") == Decimal("0.25")
    assert convert_unit_value(macro_pack, Decimal("1.5"), "busd", "musd") == Decimal("1500")
    assert convert_unit_value(macro_pack, Decimal("2"), "ycny", "wcny") == Decimal("20000")


def test_qa_engine_patent_priority_date_cutoff_rule(tmp_path: Path) -> None:
    ws_path = tmp_path / "ws_patent_dd"
    res = runner.invoke(
        app,
        [
            "init",
            str(ws_path),
            "--mode",
            "offline",
            "--topic",
            "patent-invalidity-dd",
            "--domain",
            "patent-tech-dd",
        ],
    )
    assert res.exit_code == ExitCode.SUCCESS, res.output

    data_dir = tmp_path / "patent_refs"
    data_dir.mkdir(parents=True, exist_ok=True)
    prior_doc = data_dir / "us_prior_2023.txt"
    prior_doc.write_text(
        "Prior art reference D1 discloses a 1500 nm acoustic waveguide cavity.",
        encoding="utf-8",
    )
    post_doc = data_dir / "ieee_post_2025.txt"
    post_doc.write_text(
        "Post-filing paper D2 discloses a 1500 nm acoustic waveguide cavity.",
        encoding="utf-8",
    )
    manifest_path = data_dir / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "manifest_id": "m-patent-refs",
                "sources": [
                    {
                        "path": "us_prior_2023.txt",
                        "source_type": "txt",
                        "publisher": "USPTO",
                        "canonical_locator": "https://example.com/US-2023-0100001-A1",
                        "identity_key": "uspto:d1:2023",
                        "published_at": "2023-11-20",
                    },
                    {
                        "path": "ieee_post_2025.txt",
                        "source_type": "txt",
                        "publisher": "IEEE",
                        "canonical_locator": "https://example.com/IEEE-2025-WAVEGUIDE",
                        "identity_key": "ieee:d2:2025",
                        "published_at": "2025-01-15",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    ingest_res = ingest_manifest(ws_path, manifest_path)
    item_d1 = ingest_res.items[0]
    item_d2 = ingest_res.items[1]
    snap_d1 = item_d1.snapshot_id
    snap_d2 = item_d2.snapshot_id

    planner = ContractPlanner(ws_path)
    contract = planner.plan_contract(
        question="Does prior art anticipate Claim 1 (priority date 2024-06-01)?",
        question_type=QuestionType.FACTUAL,
    )

    # Case 1: Citing post-filing reference D2 (2025-01-15 > 2024-06-01) -> FAIL (QA-SRC-08)
    bad_pkg = ResultPackage(
        run_id=contract.run_id,
        contract_id=contract.contract_id,
        contract_hash=contract.compute_hash(),
        executor_id="exec-1",
        completeness=Completeness.COMPLETE,
        requirement_manifest=dict.fromkeys(contract.requirement_ids, "ADDRESSED"),
        proposed_claims=[
            ProposedClaim(
                claim_id="clm-invalid-prior-art",
                title="Prior art D2 anticipates Claim 1",
                statement="Post-filing paper D2 discloses a 1500 nm acoustic waveguide cavity.",
                confidence=ConfidenceLevel.MEDIUM,
                valid_from="2024-06-01",
                citations=[
                    Citation(
                        source_id=item_d2.source_id,
                        snapshot_id=snap_d2,
                        locator="p.1",
                        text_hash="dummy",
                        quote="Post-filing paper D2 discloses a 1500 nm acoustic waveguide cavity.",
                    )
                ],
            )
        ],
        usage=ExecutionUsage(external_calls=0),
    )

    # Case 2: Citing valid pre-filing reference D1 (2023-11-20 <= 2024-06-01) with 1.5 um == 1500 nm -> PASS
    good_pkg = ResultPackage(
        run_id=contract.run_id,
        contract_id=contract.contract_id,
        contract_hash=contract.compute_hash(),
        executor_id="exec-1",
        completeness=Completeness.COMPLETE,
        requirement_manifest=dict.fromkeys(contract.requirement_ids, "ADDRESSED"),
        proposed_claims=[
            ProposedClaim(
                claim_id="clm-valid-prior-art",
                title="Prior art D1 anticipates Claim 1",
                statement="Prior art reference D1 discloses a 1.5 um acoustic waveguide cavity.",
                confidence=ConfidenceLevel.MEDIUM,
                valid_from="2024-06-01",
                numeric_facts=[
                    NumericFact(
                        value="1.5",
                        unit="um",
                        period="2023",
                        raw_text="1500 nm",
                    )
                ],
                citations=[
                    Citation(
                        source_id=item_d1.source_id,
                        snapshot_id=snap_d1,
                        locator="p.1",
                        text_hash="dummy",
                        quote="Prior art reference D1 discloses a 1500 nm acoustic waveguide cavity.",
                        numeric_fact=NumericFact(
                            value="1500",
                            unit="nm",
                            period="2023",
                            raw_text="1500 nm",
                        ),
                    )
                ],
            )
        ],
        usage=ExecutionUsage(external_calls=0),
    )

    qa = QAEngine(ws_path)
    try:
        bad_report = qa.evaluate(contract, bad_pkg, persist=False)
        good_report = qa.evaluate(contract, good_pkg, persist=False)
    finally:
        qa.close()

    assert bad_report.overall_verdict is QAVerdict.FAIL
    src08_checks = [c for c in bad_report.checks if c.rule_id == "QA-SRC-08"]
    assert len(src08_checks) == 1
    assert src08_checks[0].verdict is QAVerdict.FAIL
    assert src08_checks[0].stage == "SOURCE_AND_QUOTE_VALIDATION"
    assert snap_d2 in src08_checks[0].reason
    assert "2024-06-01" in src08_checks[0].reason

    assert good_report.overall_verdict is QAVerdict.PASS
    assert not [c for c in good_report.checks if c.verdict is QAVerdict.FAIL]
