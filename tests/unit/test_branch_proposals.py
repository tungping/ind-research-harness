"""Tests for bounded, deterministic F6 branch proposals."""

from __future__ import annotations

from irh.application.branch_proposals import compile_branch_proposals
from irh.application.domain_playbook import compile_domain_playbook
from irh.contracts.anomaly import (
    AnomalyCandidate,
    AnomalyCandidateResult,
    AnomalyDetectedChange,
    AnomalyDiagnostic,
    AnomalyDiagnosticCode,
    AnomalyMeasurement,
    AnomalyPriorComparison,
    AnomalyThreshold,
)
from irh.contracts.canonical import ObjectKind
from irh.contracts.industry_graph import (
    IndustryGraphEvidencePath,
    IndustryGraphNode,
    IndustryGraphNodeRef,
    IndustryGraphPathStatus,
    IndustryGraphResult,
    IndustryGraphSummary,
    IndustryGraphUnresolvedReason,
)
from irh.contracts.watch import (
    WatchPlanResult,
    WatchQueryReason,
    WatchResearchMode,
    WatchWorkItem,
)

TOPIC = "semiconductors-chips-memory"


def _watch_plan(*, state_version: int = 7, empty: bool = False) -> WatchPlanResult:
    if empty:
        return WatchPlanResult(
            status="empty",
            topic_id=TOPIC,
            state_version=state_version,
            work_items=[],
            explanation="empty fixture",
        )
    item = WatchWorkItem(
        work_item_id="watch-item-0000000000000000000000f6",
        query="Verify memory supply capacity.",
        reason=WatchQueryReason.UNRESOLVED_QUESTION,
        source_object_type=ObjectKind.QUESTION,
        source_object_id="question-f6",
        priority=10,
        sort_key="10|question|question-f6|unresolved_question|Verify memory supply capacity.",
        research_mode=WatchResearchMode.FACT_VERIFICATION,
        verification_steps=["F2 step"],
        completion_evidence=["F2 evidence"],
    )
    return WatchPlanResult(
        status="ok",
        topic_id=TOPIC,
        state_version=state_version,
        work_items=[item],
        explanation="fixture",
    )


def _graph(
    *,
    state_version: int = 7,
    unresolved: bool = False,
) -> IndustryGraphResult:
    node = IndustryGraphNode(
        object_id="question-f6",
        revision=3,
        kind=ObjectKind.QUESTION,
        topic_id=TOPIC,
        validity="active",
        confidence="unknown",
        display_text="Verify memory supply capacity.",
    )
    paths = []
    if unresolved:
        paths.append(
            IndustryGraphEvidencePath(
                path_id="graph-path-0000000000000000000000f6",
                start_object_id=node.object_id,
                start_revision=node.revision,
                start_kind=node.kind,
                status=IndustryGraphPathStatus.UNRESOLVED,
                unresolved_reason=IndustryGraphUnresolvedReason.NO_PROVENANCE_TERMINAL,
                nodes=[
                    IndustryGraphNodeRef(
                        object_id=node.object_id,
                        revision=node.revision,
                        kind=node.kind,
                    )
                ],
                explanation="unresolved fixture",
            )
        )
    return IndustryGraphResult(
        status="ok",
        topic_id=TOPIC,
        state_version=state_version,
        nodes=[node],
        edges=[],
        evidence_paths=paths,
        summary=IndustryGraphSummary(
            node_count=1,
            edge_count=0,
            observed_path_count=0,
            unresolved_path_count=len(paths),
            unresolved_edge_count=0,
            excluded_object_count=0,
        ),
        explanation="fixture",
    )


def _anomaly_result(status: str = "empty", *, state_version: int = 7) -> AnomalyCandidateResult:
    diagnostics = []
    if status == "insufficient":
        diagnostics.append(
            AnomalyDiagnostic(
                object_id="evidence-f6",
                revision=1,
                kind=ObjectKind.EVIDENCE,
                code=AnomalyDiagnosticCode.MISSING_HISTORY,
                explanation="missing prior revision",
            )
        )
    return AnomalyCandidateResult(
        status=status,
        topic_id=TOPIC,
        state_version=state_version,
        threshold=AnomalyThreshold(
            threshold_id="semiconductor-relative-change",
            threshold_version="semiconductor-v0.3.0",
            comparison="absolute_relative_change",
            minimum_relative_change="0.10",
        ),
        candidates=[],
        diagnostics=diagnostics,
        explanation=f"{status} fixture",
    )


def test_compile_branch_proposals_is_stable_traceable_and_bounded() -> None:
    watch_plan = _watch_plan()
    domain = compile_domain_playbook(watch_plan)
    result = compile_branch_proposals(watch_plan, _graph(), domain, _anomaly_result())
    repeated = compile_branch_proposals(watch_plan, _graph(), domain, _anomaly_result())

    assert result.status == "ok"
    assert len(result.proposals) == 1
    proposal = result.proposals[0]
    assert proposal.source_object_id == "question-f6"
    assert proposal.source_revision == 3
    assert proposal.work_item_id == watch_plan.work_items[0].work_item_id
    assert proposal.budget_limit > 0
    assert proposal.depth_limit > 0
    assert proposal.budget_limit < 100
    assert proposal.depth_limit < 20
    assert proposal.stop_condition
    assert len(proposal.expected_evidence) >= 6
    assert proposal.anomaly_candidate_ids == []
    assert result.model_dump(mode="json") == repeated.model_dump(mode="json")
    assert result.model_json_schema()["additionalProperties"] is False


def test_empty_work_plan_returns_explainable_empty_result() -> None:
    watch_plan = _watch_plan(empty=True)
    domain = compile_domain_playbook(watch_plan)
    result = compile_branch_proposals(watch_plan, _graph(), domain, _anomaly_result())

    assert result.status == "empty"
    assert result.proposals == []
    assert result.diagnostics[0].code == "empty_work_plan"


def test_insufficient_anomaly_input_blocks_without_proposals() -> None:
    watch_plan = _watch_plan()
    domain = compile_domain_playbook(watch_plan)
    result = compile_branch_proposals(
        watch_plan,
        _graph(),
        domain,
        _anomaly_result("insufficient"),
    )

    assert result.status == "blocked"
    assert result.proposals == []
    assert result.diagnostics[0].code == "insufficient_anomaly_input"


def test_unresolved_graph_and_conflicting_versions_are_explicit() -> None:
    watch_plan = _watch_plan()
    domain = compile_domain_playbook(watch_plan)
    unresolved = compile_branch_proposals(
        watch_plan,
        _graph(unresolved=True),
        domain,
        _anomaly_result(),
    )
    conflict = compile_branch_proposals(
        watch_plan,
        _graph(state_version=8),
        domain,
        _anomaly_result(),
    )

    assert unresolved.status == "blocked"
    assert unresolved.proposals == []
    assert unresolved.diagnostics[0].code == "unresolved_graph_input"
    assert conflict.status == "conflict"
    assert conflict.proposals == []
    assert conflict.diagnostics[0].code == "state_version_conflict"


def test_anomaly_candidate_is_bound_through_an_observed_graph_path() -> None:
    watch_plan = _watch_plan()
    domain = compile_domain_playbook(watch_plan)
    graph = _graph()
    evidence_node = IndustryGraphNode(
        object_id="evidence-f6",
        revision=2,
        kind=ObjectKind.EVIDENCE,
        topic_id=TOPIC,
        validity="active",
        confidence="high",
        display_text="Capacity increased.",
    )
    observed_path = IndustryGraphEvidencePath(
        path_id="graph-path-0000000000000000000000f7",
        start_object_id="question-f6",
        start_revision=3,
        start_kind=ObjectKind.QUESTION,
        terminal_object_id="evidence-f6",
        terminal_revision=2,
        terminal_kind=ObjectKind.EVIDENCE,
        status=IndustryGraphPathStatus.OBSERVED,
        nodes=[
            IndustryGraphNodeRef(
                object_id="question-f6",
                revision=3,
                kind=ObjectKind.QUESTION,
            ),
            IndustryGraphNodeRef(
                object_id="evidence-f6",
                revision=2,
                kind=ObjectKind.EVIDENCE,
            ),
        ],
        explanation="observed fixture",
    )
    graph = graph.model_copy(
        update={
            "nodes": [*graph.nodes, evidence_node],
            "evidence_paths": [observed_path],
            "summary": IndustryGraphSummary(
                node_count=2,
                edge_count=0,
                observed_path_count=1,
                unresolved_path_count=0,
                unresolved_edge_count=0,
                excluded_object_count=0,
            ),
        }
    )
    threshold = _anomaly_result().threshold
    current_measurement = AnomalyMeasurement(
        measurement_key="label=<value> units|unit=units|currency=|basis=reported|scale=",
        raw_text="125 units",
        value="125",
        unit="units",
        period="2026-Q2",
        basis="reported",
    )
    prior_measurement = current_measurement.model_copy(
        update={"raw_text": "100 units", "value": "100", "period": "2026-Q1"}
    )
    candidate = AnomalyCandidate(
        candidate_id="anomaly-candidate-0000000000000000000000f6",
        trigger_object_id="evidence-f6",
        trigger_revision=2,
        trigger_kind=ObjectKind.EVIDENCE,
        current_measurement=current_measurement,
        prior_comparison=AnomalyPriorComparison(
            object_id="evidence-f6",
            revision=1,
            kind=ObjectKind.EVIDENCE,
            measurement=prior_measurement,
        ),
        detected_change=AnomalyDetectedChange(
            measurement_key=current_measurement.measurement_key,
            prior_value="100",
            current_value="125",
            absolute_delta="25",
            relative_change="0.25",
            direction="increase",
        ),
        threshold=threshold,
        rationale="fixture",
        required_evidence=["F5 candidate evidence"],
    )
    anomalies = _anomaly_result()
    anomalies = anomalies.model_copy(
        update={
            "status": "ok",
            "candidates": [candidate],
            "explanation": "candidate fixture",
        }
    )

    result = compile_branch_proposals(watch_plan, graph, domain, anomalies)

    assert result.status == "ok"
    assert result.proposals[0].anomaly_candidate_ids == [candidate.candidate_id]
    assert "F5 candidate evidence" in result.proposals[0].expected_evidence

    bad_candidate = candidate.model_copy(update={"trigger_revision": 99})
    bad_anomalies = anomalies.model_copy(update={"candidates": [bad_candidate]})
    bad_result = compile_branch_proposals(watch_plan, graph, domain, bad_anomalies)

    assert bad_result.status == "blocked"
    assert bad_result.proposals == []
    assert bad_result.diagnostics[0].code == "unbound_anomaly"


def test_same_work_item_id_cannot_hide_rewritten_f2_identity() -> None:
    watch_plan = _watch_plan()
    domain = compile_domain_playbook(watch_plan)
    rewritten = domain.items[0].model_copy(update={"query": "A rewritten query."})
    rewritten_domain = domain.model_copy(update={"items": [rewritten]})

    result = compile_branch_proposals(watch_plan, _graph(), rewritten_domain, _anomaly_result())

    assert result.status == "blocked"
    assert result.proposals == []
    assert result.diagnostics[0].code == "domain_input_blocked"
