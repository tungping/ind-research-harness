"""Unit tests for P1-1 declarative DomainPack architecture and consumer decoupling."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from irh.application.anomaly_candidates import compile_anomaly_candidates
from irh.application.batch import evaluate_batch_triage
from irh.application.domain_playbook import build_domain_playbook, compile_domain_playbook
from irh.application.triage import _evaluate_observation
from irh.application.workspace import WorkspaceInitError, init_workspace
from irh.contracts.canonical import (
    CanonicalRevision,
    EvidencePayload,
    ObjectKind,
    ValidityStatus,
)
from irh.contracts.domain_playbook import DomainCheckCategory
from irh.contracts.triage import TriageAction
from irh.contracts.watch import WatchPlanResult, WatchQueryReason, WatchResearchMode, WatchWorkItem
from irh.domain.common import NumericFact, WorkspaceMode
from irh.domain.domain_pack import (
    DomainPackError,
    DomainPackNotFoundError,
    available_domain_ids,
    load_domain_pack,
    load_domain_pack_from_file,
    load_workspace_domain_pack,
)

CUSTOM_PATENT_TOML = """
schema_version = "irh-domain-pack.v1"
domain_id = "patent-tech-dd"
playbook_id = "patent-tech-dd-claims"
playbook_version = "patent-tech-dd-v0.1.0"
name = "专利与技术尽调研究"
analyst_role = "patent litigation and prior-art technical due-diligence analyst"

[triage]
falsifier = ["prior art", "invalidated", "无效宣告", "现有技术"]
analyze = ["claim 1", "royalty rate", "权利要求", "许可费率"]
record = ["uspto", "cnipa", "ipc", "assignee", "同族专利"]

[normalization]
default_fiscal_quarter_offset = 0

[normalization.units]
"nm" = { group = "length_scale", scale = "1" }
"um" = { group = "length_scale", scale = "1000" }

[anomaly]
threshold_id = "patent-tech-dd-relative-change"
threshold_version = "patent-tech-dd-v0.1.0"
comparison = "absolute_relative_change"
minimum_relative_change = "0.20"

[anomaly.label_thresholds]
"royalty rate" = "0.05"

[[checks]]
check_slug = "claim-chart"
category = "core_specification"
instruction = "Map each independent claim element to the accused product or prior-art disclosure."
completion_evidence = "An element-by-element claim chart locator."

[[checks]]
check_slug = "priority-date"
category = "time_basis"
instruction = "Verify earliest priority date, filing date, and publication date."
completion_evidence = "A dated patent bibliographic record locator."
"""


def test_builtin_semiconductor_pack_and_category_alias() -> None:
    assert "semiconductor" in available_domain_ids()
    assert DomainCheckCategory.CORE_SPECIFICATION is DomainCheckCategory.PRODUCT_PROCESS_NODE
    assert DomainCheckCategory.CORE_SPECIFICATION.value == "product_process_node"

    pack = load_domain_pack("semiconductor")
    assert pack.domain_id == "semiconductor"
    assert pack.playbook_id == "semiconductor-research"
    assert pack.playbook_version == "semiconductor-v0.3.0"
    assert len(pack.checks) == 5

    with pytest.raises(DomainPackNotFoundError, match="No domain pack found"):
        load_domain_pack("nonexistent-sector")


def test_custom_domain_pack_drives_playbook_triage_batch_and_anomaly(tmp_path: Path) -> None:
    toml_file = tmp_path / "patent-tech-dd.toml"
    toml_file.write_text(CUSTOM_PATENT_TOML, encoding="utf-8")
    pack = load_domain_pack_from_file(toml_file)

    assert pack.domain_id == "patent-tech-dd"
    assert pack.checks[0].category is DomainCheckCategory.PRODUCT_PROCESS_NODE

    # 1. Playbook compilation uses custom pack IDs and checklist
    watch_plan = WatchPlanResult(
        status="ok",
        topic_id="patent-portfolio",
        state_version=1,
        work_items=[
            WatchWorkItem(
                work_item_id="watch-item-" + ("a" * 24),
                query="Verify US10000001B2 priority date",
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
        explanation="test",
    )
    pb_res = compile_domain_playbook(watch_plan, domain="patent-tech-dd", pack=pack)
    assert pb_res.status == "ok"
    assert pb_res.domain == "patent-tech-dd"
    assert pb_res.playbook_id == "patent-tech-dd-claims"
    assert pb_res.playbook_version == "patent-tech-dd-v0.1.0"
    assert [c.check_id for c in pb_res.items[0].checks] == [
        "patent-tech-dd-claim-chart",
        "patent-tech-dd-priority-date",
    ]

    # 2. Triage and W4 batch triage respect custom keywords AND retain base financial keywords
    d_falsifier = _evaluate_observation(
        "obs-1", "h1", "PTAB invalidated the patent due to prior art", pack=pack
    )
    assert d_falsifier.action is TriageAction.RESEARCH

    d_analyze_custom = _evaluate_observation(
        "obs-2", "h2", "Independent Claim 1 covers the optical transceiver", pack=pack
    )
    assert d_analyze_custom.action is TriageAction.ANALYZE

    d_analyze_base = _evaluate_observation(
        "obs-3", "h3", "Licensing revenue grew 15% YoY", pack=pack
    )
    assert d_analyze_base.action is TriageAction.ANALYZE

    d_record = _evaluate_observation(
        "obs-4", "h4", "Filing assigned to USPTO art unit 2800", pack=pack
    )
    assert d_record.action is TriageAction.RECORD
    assert "Contains patent-tech-dd domain context keyword 'uspto'" in d_record.reason

    b_record = evaluate_batch_triage(
        "obs-4", "h4", "Filing assigned to USPTO art unit 2800", pack=pack
    )
    assert b_record.action is TriageAction.RECORD
    assert "Contains patent-tech-dd domain context keyword 'uspto'" in b_record.reason

    # 3. Anomaly detector uses pack default threshold (0.20) and per-label override (0.05)
    assert pack.threshold_for_measurement(
        "label=patent citation count <value>|unit=count"
    ) == Decimal("0.20")
    assert pack.threshold_for_measurement("label=effective royalty rate <value>|unit=%") == Decimal(
        "0.05"
    )

    rev1 = CanonicalRevision(
        object_id="ev-royalty",
        kind=ObjectKind.EVIDENCE,
        revision=1,
        topic_id="patent-portfolio",
        validity=ValidityStatus.SUPERSEDED,
        payload=EvidencePayload(
            snapshot_id="snap-1",
            locator="p.1",
            extracted_text="Effective royalty rate 1.00%",
            numeric_facts=[
                NumericFact(
                    raw_text="Effective royalty rate 1.00%",
                    value="1.00",
                    unit="%",
                )
            ],
        ).model_dump(mode="json"),
    )
    rev2 = rev1.model_copy(
        update={
            "revision": 2,
            "validity": ValidityStatus.ACTIVE,
            "payload": EvidencePayload(
                snapshot_id="snap-2",
                locator="p.1",
                extracted_text="Effective royalty rate 1.08%",
                numeric_facts=[
                    NumericFact(
                        raw_text="Effective royalty rate 1.08%",
                        value="1.08",
                        unit="%",
                    )
                ],
            ).model_dump(mode="json"),
        }
    )
    anom_res = compile_anomaly_candidates(
        [rev2],
        {"ev-royalty": [rev1, rev2]},
        topic_id="patent-portfolio",
        state_version=2,
        pack=pack,
    )
    # 8% relative change is < 0.20 pack default, but >= 0.05 'royalty rate' label override!
    assert anom_res.status == "ok"
    assert len(anom_res.candidates) == 1
    assert anom_res.candidates[0].threshold.threshold_id == "patent-tech-dd-relative-change"
    assert anom_res.candidates[0].threshold.minimum_relative_change == "0.05"


def test_workspace_init_and_domain_mismatch_guard(tmp_path: Path) -> None:
    ws_dir = tmp_path / "ws"
    cfg = init_workspace(ws_dir, mode=WorkspaceMode.OFFLINE, domain="semiconductor")
    assert cfg.domain == "semiconductor"
    assert (ws_dir / "config" / "domain.toml").is_file()

    ws_pack = load_workspace_domain_pack(ws_dir)
    assert ws_pack.domain_id == "semiconductor"

    pb = build_domain_playbook(ws_dir)
    assert pb.domain == "semiconductor"

    # Writing a mismatched domain_id into config/domain.toml raises DomainPackError
    (ws_dir / "config" / "domain.toml").write_text(CUSTOM_PATENT_TOML, encoding="utf-8")
    with pytest.raises(DomainPackError, match="declares 'patent-tech-dd'"):
        load_workspace_domain_pack(ws_dir)

    with pytest.raises(WorkspaceInitError, match="No domain pack found"):
        init_workspace(tmp_path / "ws_bad", mode=WorkspaceMode.OFFLINE, domain="unknown-domain")
