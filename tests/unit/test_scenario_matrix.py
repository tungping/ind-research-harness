"""Unit and integration tests for P2-3 competing scenarios (Bull/Base/Bear) and cross-period metric matrix."""

from __future__ import annotations

from pathlib import Path

from irh.application.html_visualizer import (
    build_workspace_visualization_bundle,
    export_workspace_html_report,
)
from irh.application.scenario_matrix import (
    build_competing_scenarios_view,
    build_cross_period_metric_matrix,
    classify_scenario_branch,
    diff_competing_scenarios,
)
from irh.application.state_authority import StateAuthority
from irh.application.workspace import init_workspace
from irh.contracts.canonical import (
    CanonicalLink,
    CanonicalRevision,
    ClaimPayload,
    ClaimType,
    ConfidenceLevel,
    EvidencePayload,
    LinkRelation,
    ObjectKind,
    ThesisPayload,
    ValidityStatus,
)
from irh.contracts.diff import CreateRevisionOp, StateDiff
from irh.domain.common import NumericFact, WorkspaceMode
from irh.domain.domain_pack import load_domain_pack
from irh.ports.clock import SimulatedClock


def test_classify_scenario_branch_recognizes_bull_base_bear_and_variants() -> None:
    bull_obj = {
        "object_id": "ths-bull-hbm",
        "kind": "thesis",
        "payload": {
            "statement": "[BULL] HBM4 adoption accelerates to 60% penetration.",
            "hypothesis": "Bull Case: Accelerated HBM4 ramp",
        },
    }
    base_obj = {
        "object_id": "clm-base-demand",
        "kind": "claim",
        "payload": {
            "claim_type": "scenario",
            "applicable_scope": "scenario:base",
            "subject": "HBM Demand",
            "statement": "Base scenario assumes 35% bit growth.",
        },
    }
    bear_obj = {
        "object_id": "ths-bear-asic",
        "kind": "thesis",
        "payload": {
            "statement": "看空情景：ASIC 自研导致商业 GPU HBM 采购下调。",
            "hypothesis": "Bear Case",
        },
    }
    variant_obj = {
        "object_id": "clm-custom-scen",
        "kind": "claim",
        "payload": {
            "claim_type": "scenario",
            "applicable_scope": "scenario:supply-shock",
            "subject": "Fab Outage",
            "statement": "Earthquake disrupts wafer output for 2 weeks.",
        },
    }
    regular_claim = {
        "object_id": "clm-fact-1",
        "kind": "claim",
        "payload": {
            "claim_type": "fact",
            "applicable_scope": "general",
            "subject": "Revenue",
            "statement": "Q1 revenue was $10B.",
        },
    }

    assert classify_scenario_branch(bull_obj) == "BULL"
    assert classify_scenario_branch(base_obj) == "BASE"
    assert classify_scenario_branch(bear_obj) == "BEAR"
    assert classify_scenario_branch(variant_obj) == "VARIANT"
    assert classify_scenario_branch(regular_claim) is None


def test_competing_scenarios_coexistence_and_cross_period_metric_matrix_in_html_bundle(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws_scenarios"
    clock = SimulatedClock("2026-10-01T00:00:00Z")
    init_workspace(ws, mode=WorkspaceMode.OFFLINE, topic_id="hbm-scenarios", clock=clock)

    auth = StateAuthority(ws, clock=clock)
    try:
        # Commit v1: Bull, Base, and Bear scenarios coexisting ACTIVE with multi-period Micron & SK Hynix metrics
        diff1 = StateDiff(
            diff_id="diff-scen-v1",
            topic_id="hbm-scenarios",
            base_state_version=0,
            policy_version="mvp-0.1-offline",
            idempotency_key="scen-v1",
            operations=[
                CreateRevisionOp(
                    revision=CanonicalRevision(
                        object_id="evi-micron-q1",
                        revision=1,
                        kind=ObjectKind.EVIDENCE,
                        topic_id="hbm-scenarios",
                        validity=ValidityStatus.ACTIVE,
                        confidence=ConfidenceLevel.HIGH,
                        payload=EvidencePayload(
                            snapshot_id="snap-1",
                            locator="p.1",
                            extracted_text="Micron HBM capacity reached 20 kWSPM in FY26Q1.",
                            numeric_facts=[
                                NumericFact(
                                    raw_text="Micron: HBM capacity 20 kWSPM",
                                    value="20",
                                    unit="kWSPM",
                                    period="FY26Q1",
                                )
                            ],
                        ).model_dump(mode="json"),
                    )
                ),
                CreateRevisionOp(
                    revision=CanonicalRevision(
                        object_id="evi-micron-q2",
                        revision=1,
                        kind=ObjectKind.EVIDENCE,
                        topic_id="hbm-scenarios",
                        validity=ValidityStatus.ACTIVE,
                        confidence=ConfidenceLevel.HIGH,
                        payload=EvidencePayload(
                            snapshot_id="snap-2",
                            locator="p.2",
                            extracted_text="Micron HBM capacity reached 30 kWSPM in FY26Q2.",
                            numeric_facts=[
                                NumericFact(
                                    raw_text="Micron: HBM capacity 30 kWSPM",
                                    value="30",
                                    unit="kWSPM",
                                    period="FY26Q2",
                                )
                            ],
                        ).model_dump(mode="json"),
                    )
                ),
                CreateRevisionOp(
                    revision=CanonicalRevision(
                        object_id="ths-bull",
                        revision=1,
                        kind=ObjectKind.THESIS,
                        topic_id="hbm-scenarios",
                        validity=ValidityStatus.ACTIVE,
                        confidence=ConfidenceLevel.MEDIUM,
                        payload=ThesisPayload(
                            statement="[BULL] AI training clusters drive 50% QoQ HBM capacity expansion.",
                            hypothesis="Bull Case: Supply tightness persists through CY2026",
                            competing_hypotheses=["ths-base", "ths-bear"],
                            falsifiers=["CoWoS utilization drops below 80%"],
                        ).model_dump(mode="json"),
                    ),
                    links=[
                        CanonicalLink(
                            owner_id="ths-bull",
                            owner_revision=1,
                            target_id="evi-micron-q1",
                            target_revision=1,
                            relation=LinkRelation.SUPPORTS,
                            rationale="Initial ramp",
                        ),
                        CanonicalLink(
                            owner_id="ths-bull",
                            owner_revision=1,
                            target_id="evi-micron-q2",
                            target_revision=1,
                            relation=LinkRelation.SUPPORTS,
                            rationale="50% QoQ expansion confirmed",
                        ),
                    ],
                ),
                CreateRevisionOp(
                    revision=CanonicalRevision(
                        object_id="ths-base",
                        revision=1,
                        kind=ObjectKind.THESIS,
                        topic_id="hbm-scenarios",
                        validity=ValidityStatus.ACTIVE,
                        confidence=ConfidenceLevel.MEDIUM,
                        payload=ThesisPayload(
                            statement="[BASE] Steady HBM bit growth matches hyperscaler capex guidance.",
                            hypothesis="Base Case: Balanced supply-demand in CY2026",
                            competing_hypotheses=["ths-bull", "ths-bear"],
                            falsifiers=["ASP declines >10% QoQ"],
                        ).model_dump(mode="json"),
                    ),
                    links=[
                        CanonicalLink(
                            owner_id="ths-base",
                            owner_revision=1,
                            target_id="evi-micron-q1",
                            target_revision=1,
                            relation=LinkRelation.SUPPORTS,
                            rationale="Baseline capacity",
                        ),
                    ],
                ),
                CreateRevisionOp(
                    revision=CanonicalRevision(
                        object_id="clm-bear",
                        revision=1,
                        kind=ObjectKind.CLAIM,
                        topic_id="hbm-scenarios",
                        validity=ValidityStatus.ACTIVE,
                        confidence=ConfidenceLevel.LOW,
                        payload=ClaimPayload(
                            claim_type=ClaimType.SCENARIO,
                            subject="HBM Oversupply Risk",
                            statement="Bear Case: Customer inventory digestion triggers order cuts.",
                            applicable_scope="scenario:bear",
                        ).model_dump(mode="json"),
                    ),
                    links=[
                        CanonicalLink(
                            owner_id="clm-bear",
                            owner_revision=1,
                            target_id="evi-micron-q2",
                            target_revision=1,
                            relation=LinkRelation.CONTRADICTS,
                            rationale="Strong Q2 ramp contradicts immediate order cut",
                        ),
                    ],
                ),
            ],
        )
        auth.submit_diff(diff1, run_id="run-scen-1")

        # Commit v2: Retract Bear scenario while Bull and Base continue coexisting
        diff2 = auth.compute_retraction_closure(
            target_object_id="clm-bear",
            reason="Q2 shipments beat guidance with zero order cancellations",
        )
        auth.submit_diff(diff2, run_id="run-scen-2")
    finally:
        auth.close()

    bundle = build_workspace_visualization_bundle(ws)
    v1_snap = bundle["version_snapshots"]["1"]
    v2_snap = bundle["version_snapshots"]["2"]

    v1_scen = build_competing_scenarios_view(v1_snap)
    assert v1_scen["active_branch_count"] == 3
    assert v1_scen["retracted_branch_count"] == 0
    assert v1_scen["coexisting_active_scenarios"] is True
    assert [b["branch_role"] for b in v1_scen["branches"]] == ["BULL", "BASE", "BEAR"]
    assert v1_scen["branches"][0]["net_support_score"] == 2
    assert v1_scen["branches"][2]["net_support_score"] == -1

    v2_scen = bundle["competing_scenarios"]
    assert v2_scen["active_branch_count"] == 2
    assert v2_scen["retracted_branch_count"] == 1
    assert v2_scen["coexisting_active_scenarios"] is True

    scen_diff = diff_competing_scenarios(v1_snap, v2_snap)
    assert scen_diff["from_active_branch_count"] == 3
    assert scen_diff["to_active_branch_count"] == 2
    assert any(
        t["object_id"] == "clm-bear" and t["transition"] == "retracted"
        for t in scen_diff["transitions"]
    )

    # Verify cross-period metric matrix aligns Micron FY26Q1 -> CY2025Q4 and FY26Q2 -> CY2026Q1
    semi_pack = load_domain_pack("semiconductor")
    matrix = build_cross_period_metric_matrix(v2_snap, domain_pack=semi_pack)
    assert matrix["periods"] == ["CY2025Q4", "CY2026Q1"]
    assert matrix["row_count"] == 1
    assert matrix["multi_period_row_count"] == 1
    row = matrix["rows"][0]
    assert row["entity"] == "Micron"
    assert row["unit"] == "kWSPM"
    assert row["prior_period"] == "CY2025Q4"
    assert row["prior_value"] == "20"
    assert row["latest_period"] == "CY2026Q1"
    assert row["latest_value"] == "30"
    assert row["delta_pct"] == "50"

    out_html = tmp_path / "scenarios_report.html"
    rep = export_workspace_html_report(ws, out_path=out_html)
    assert rep["status"] == "OK"
    html_text = out_html.read_text(encoding="utf-8")
    assert "competing-scenarios-container" in html_text
    assert "metric-matrix-container" in html_text


def test_cross_period_metric_matrix_excludes_unspecified_from_latest_and_flags_conflicts() -> None:
    semi_pack = load_domain_pack("semiconductor")
    snapshot = {
        "state_version": 3,
        "links": [],
        "objects": {
            "evi-unspecified": {
                "object_id": "evi-unspecified",
                "kind": "evidence",
                "revision": 1,
                "validity": "active",
                "payload": {
                    "snapshot_id": "s-0",
                    "locator": "p.1",
                    "numeric_facts": [
                        {
                            "raw_text": "Micron: HBM capacity 10 kWSPM",
                            "value": "10",
                            "unit": "kWSPM",
                            "period": "",
                        }
                    ],
                },
            },
            "evi-q4-a": {
                "object_id": "evi-q4-a",
                "kind": "evidence",
                "revision": 1,
                "validity": "active",
                "payload": {
                    "snapshot_id": "s-1",
                    "locator": "p.2",
                    "numeric_facts": [
                        {
                            "raw_text": "Micron: HBM capacity 20 kWSPM",
                            "value": "20",
                            "unit": "kWSPM",
                            "period": "FY26Q1",
                        }
                    ],
                },
            },
            "evi-q4-b": {
                "object_id": "evi-q4-b",
                "kind": "evidence",
                "revision": 1,
                "validity": "active",
                "payload": {
                    "snapshot_id": "s-2",
                    "locator": "p.3",
                    "numeric_facts": [
                        {
                            "raw_text": "Micron: HBM capacity 25 kWSPM",
                            "value": "25",
                            "unit": "kWSPM",
                            "period": "2025-Q4",
                        }
                    ],
                },
            },
            "evi-q1-next": {
                "object_id": "evi-q1-next",
                "kind": "evidence",
                "revision": 1,
                "validity": "active",
                "payload": {
                    "snapshot_id": "s-3",
                    "locator": "p.4",
                    "numeric_facts": [
                        {
                            "raw_text": "Micron: HBM capacity 30 kWSPM",
                            "value": "30",
                            "unit": "kWSPM",
                            "period": "FY26Q2",
                        }
                    ],
                },
            },
            "evi-q1-retracted": {
                "object_id": "evi-q1-retracted",
                "kind": "evidence",
                "revision": 1,
                "validity": "retracted",
                "payload": {
                    "snapshot_id": "s-4",
                    "locator": "p.5",
                    "numeric_facts": [
                        {
                            "raw_text": "Micron: HBM capacity 99 kWSPM",
                            "value": "99",
                            "unit": "kWSPM",
                            "period": "FY26Q2",
                        }
                    ],
                },
            },
            "evi-only-one-dated": {
                "object_id": "evi-only-one-dated",
                "kind": "evidence",
                "revision": 1,
                "validity": "active",
                "payload": {
                    "snapshot_id": "s-5",
                    "locator": "p.6",
                    "numeric_facts": [
                        {
                            "raw_text": "Samsung: HBM capacity 70 kWSPM",
                            "value": "70",
                            "unit": "kWSPM",
                            "period": "2025-Q4",
                        }
                    ],
                },
            },
            "evi-samsung-unspec": {
                "object_id": "evi-samsung-unspec",
                "kind": "evidence",
                "revision": 1,
                "validity": "active",
                "payload": {
                    "snapshot_id": "s-6",
                    "locator": "p.7",
                    "numeric_facts": [
                        {
                            "raw_text": "Samsung: HBM capacity 50 kWSPM",
                            "value": "50",
                            "unit": "kWSPM",
                            "period": "",
                        }
                    ],
                },
            },
        },
    }

    matrix = build_cross_period_metric_matrix(snapshot, domain_pack=semi_pack)
    assert matrix["periods"] == ["UNSPECIFIED", "CY2025Q4", "CY2026Q1"]
    rows_by_entity = {r["entity"]: r for r in matrix["rows"]}

    micron_row = rows_by_entity["Micron"]
    assert micron_row["latest_period"] == "CY2026Q1"
    assert micron_row["prior_period"] == "CY2025Q4"
    assert micron_row["latest_value"] == "30"
    assert micron_row["prior_value"] == "20"
    assert micron_row["delta_pct"] == "50"
    assert micron_row["cells_by_period"]["CY2025Q4"]["has_conflict"] is True
    assert micron_row["cells_by_period"]["CY2025Q4"]["conflicting_values"] == [
        {"object_id": "evi-q4-a", "value": "20"},
        {"object_id": "evi-q4-b", "value": "25"},
    ]
    assert micron_row["cells_by_period"]["CY2026Q1"]["has_conflict"] is False
    assert micron_row["cells_by_period"]["CY2026Q1"]["conflicting_values"] == []

    samsung_row = rows_by_entity["Samsung"]
    assert samsung_row["latest_period"] == "CY2025Q4"
    assert samsung_row["latest_value"] == "70"
    assert samsung_row["prior_period"] is None
    assert samsung_row["prior_value"] is None
    assert samsung_row["delta_pct"] is None
