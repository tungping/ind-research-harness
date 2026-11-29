"""Compose deterministic F2–F5 outputs into bounded research proposals."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from pathlib import Path

from irh.application.anomaly_candidates import compile_anomaly_candidates
from irh.application.domain_playbook import compile_domain_playbook
from irh.application.industry_graph import generate_industry_graph
from irh.application.state_authority import StateAuthority
from irh.application.watch_plan import compile_watch_plan
from irh.application.watch_queries import generate_watch_queries
from irh.application.workspace import load_workspace_config
from irh.contracts.anomaly import AnomalyCandidateResult
from irh.contracts.branch_proposals import (
    BranchGraphBinding,
    BranchProposal,
    BranchProposalDiagnostic,
    BranchProposalDiagnosticCode,
    BranchProposalResult,
)
from irh.contracts.canonical import CanonicalLink, ObjectKind, ValidityStatus
from irh.contracts.domain_playbook import DomainPlaybookItem, DomainPlaybookResult
from irh.contracts.industry_graph import IndustryGraphPathStatus, IndustryGraphResult
from irh.contracts.watch import WatchPlanResult, WatchResearchMode, WatchWorkItem

_BUDGETS: dict[WatchResearchMode, tuple[int, int, str]] = {
    WatchResearchMode.FACT_VERIFICATION: (
        4,
        2,
        "Stop after the question's resolution criteria are checked or after the bounded evidence budget is exhausted.",
    ),
    WatchResearchMode.EVIDENCE_COMPLETION: (
        4,
        2,
        "Stop when the named evidence gap is closed or an explicit unresolved disposition is recorded.",
    ),
    WatchResearchMode.FALSIFIER_SEARCH: (
        6,
        3,
        "Stop after the falsifier search boundary is exhausted or material counter-evidence is found.",
    ),
    WatchResearchMode.DEPENDENCY_REVIEW: (
        4,
        2,
        "Stop after the linked dependency's validity and impact are checked or the bounded evidence budget is exhausted.",
    ),
}


def _diagnostic(
    code: BranchProposalDiagnosticCode,
    component: str,
    explanation: str,
    object_id: str | None = None,
) -> BranchProposalDiagnostic:
    return BranchProposalDiagnostic(
        code=code,
        component=component,
        object_id=object_id,
        explanation=explanation,
    )


def _result(
    *,
    status: str,
    watch_plan: WatchPlanResult,
    proposals: list[BranchProposal],
    diagnostics: list[BranchProposalDiagnostic],
    explanation: str,
) -> BranchProposalResult:
    return BranchProposalResult(
        status=status,
        topic_id=watch_plan.topic_id,
        state_version=watch_plan.state_version,
        proposals=proposals,
        diagnostics=diagnostics,
        explanation=explanation,
    )


def _proposal_id(proposal_identity: dict[str, object]) -> str:
    encoded = json.dumps(
        proposal_identity,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:24]
    return f"branch-proposal-{digest}"


def _append_unique(target: list[str], values: Sequence[str]) -> None:
    for value in values:
        if value not in target:
            target.append(value)


def _matching_anomaly_ids(
    *,
    source_object_id: str,
    source_revision: int,
    source_kind: ObjectKind,
    graph: IndustryGraphResult,
    anomalies: AnomalyCandidateResult,
) -> list[str]:
    relevant_paths = [
        path
        for path in graph.evidence_paths
        if path.start_object_id == source_object_id and path.start_revision == source_revision
    ]
    observed_paths = [
        path for path in relevant_paths if path.status == IndustryGraphPathStatus.OBSERVED
    ]
    matched: list[str] = []
    for candidate in anomalies.candidates:
        trigger = (candidate.trigger_object_id, candidate.trigger_revision, candidate.trigger_kind)
        source = (source_object_id, source_revision, source_kind)
        path_nodes = [
            (node.object_id, node.revision, node.kind)
            for path in observed_paths
            for node in path.nodes
        ]
        if trigger == source or trigger in path_nodes:
            matched.append(candidate.candidate_id)
    return sorted(matched)


def _f2_identity_matches(work_item: WatchWorkItem, domain_item: DomainPlaybookItem) -> bool:
    """Verify that F4 did not rewrite any inherited F2 boundary field."""
    return all(
        [
            work_item.work_item_id == domain_item.work_item_id,
            work_item.query == domain_item.query,
            work_item.reason == domain_item.reason,
            work_item.source_object_type == domain_item.source_object_type,
            work_item.source_object_id == domain_item.source_object_id,
            work_item.priority == domain_item.priority,
            work_item.sort_key == domain_item.sort_key,
            work_item.research_mode == domain_item.research_mode,
            work_item.verification_steps == domain_item.verification_steps,
            work_item.completion_evidence == domain_item.completion_evidence,
        ]
    )


def _unmatched_anomaly_ids(
    *,
    matched_ids: set[str],
    anomalies: AnomalyCandidateResult,
) -> list[str]:
    return sorted(
        candidate.candidate_id
        for candidate in anomalies.candidates
        if candidate.candidate_id not in matched_ids
    )


def compile_branch_proposals(
    watch_plan: WatchPlanResult,
    graph: IndustryGraphResult,
    domain_playbook: DomainPlaybookResult,
    anomalies: AnomalyCandidateResult,
) -> BranchProposalResult:
    """Compose F2–F5 contracts without reading or mutating canonical State."""
    topics = {
        watch_plan.topic_id,
        graph.topic_id,
        domain_playbook.topic_id,
        anomalies.topic_id,
    }
    if len(topics) != 1:
        return _result(
            status="conflict",
            watch_plan=watch_plan,
            proposals=[],
            diagnostics=[
                _diagnostic(
                    BranchProposalDiagnosticCode.TOPIC_CONFLICT,
                    "f2-f5-inputs",
                    f"F2–F5 inputs disagree on topic IDs: {sorted(topics)}.",
                )
            ],
            explanation="Branch proposals are blocked because F2–F5 topic bindings conflict.",
        )

    versions = {
        watch_plan.state_version,
        graph.state_version,
        domain_playbook.state_version,
        anomalies.state_version,
    }
    if len(versions) != 1:
        return _result(
            status="conflict",
            watch_plan=watch_plan,
            proposals=[],
            diagnostics=[
                _diagnostic(
                    BranchProposalDiagnosticCode.STATE_VERSION_CONFLICT,
                    "f2-f5-inputs",
                    f"F2–F5 inputs disagree on State versions: {sorted(versions)}.",
                )
            ],
            explanation="Branch proposals are blocked because F2–F5 State versions conflict.",
        )

    if watch_plan.status == "empty" or not watch_plan.work_items:
        return _result(
            status="empty",
            watch_plan=watch_plan,
            proposals=[],
            diagnostics=[
                _diagnostic(
                    BranchProposalDiagnosticCode.EMPTY_WORK_PLAN,
                    "watch-plan",
                    "No F2 work items exist, so no bounded branch can be proposed.",
                )
            ],
            explanation="No F2 work items exist; branch proposal generation is empty.",
        )

    if domain_playbook.status != "ok":
        return _result(
            status="blocked",
            watch_plan=watch_plan,
            proposals=[],
            diagnostics=[
                _diagnostic(
                    BranchProposalDiagnosticCode.DOMAIN_INPUT_BLOCKED,
                    "domain-playbook",
                    f"Domain playbook status is '{domain_playbook.status}', so domain constraints are not complete.",
                )
            ],
            explanation="Branch proposals are blocked until the domain playbook is available.",
        )

    if graph.status != "ok":
        return _result(
            status="blocked",
            watch_plan=watch_plan,
            proposals=[],
            diagnostics=[
                _diagnostic(
                    BranchProposalDiagnosticCode.UNRESOLVED_GRAPH_INPUT,
                    "industry-graph",
                    f"Industry graph status is '{graph.status}', so source bindings cannot be verified.",
                )
            ],
            explanation="Branch proposals are blocked until the graph source bindings resolve.",
        )

    if anomalies.status == "insufficient":
        return _result(
            status="blocked",
            watch_plan=watch_plan,
            proposals=[],
            diagnostics=[
                _diagnostic(
                    BranchProposalDiagnosticCode.INSUFFICIENT_ANOMALY_INPUT,
                    "anomaly-candidates",
                    "Anomaly candidate input is insufficient; branch generation will not treat missing history or measurements as no change.",
                )
            ],
            explanation="Branch proposals are blocked by insufficient anomaly input.",
        )

    domain_by_work_item = {item.work_item_id: item for item in domain_playbook.items}
    work_item_ids = {item.work_item_id for item in watch_plan.work_items}
    if set(domain_by_work_item) != work_item_ids:
        return _result(
            status="blocked",
            watch_plan=watch_plan,
            proposals=[],
            diagnostics=[
                _diagnostic(
                    BranchProposalDiagnosticCode.DOMAIN_INPUT_BLOCKED,
                    "domain-playbook",
                    "Domain playbook item IDs do not exactly match the F2 work-item IDs; no work item is silently dropped or invented.",
                )
            ],
            explanation="Branch proposals are blocked by a domain-playbook binding mismatch.",
        )

    for work_item in watch_plan.work_items:
        bound_domain_item = domain_by_work_item[work_item.work_item_id]
        if not _f2_identity_matches(work_item, bound_domain_item):
            return _result(
                status="blocked",
                watch_plan=watch_plan,
                proposals=[],
                diagnostics=[
                    _diagnostic(
                        BranchProposalDiagnosticCode.DOMAIN_INPUT_BLOCKED,
                        "domain-playbook",
                        f"Domain playbook item {work_item.work_item_id} does not preserve the complete F2 identity and completion boundary.",
                        work_item.source_object_id,
                    )
                ],
                explanation="Branch proposals are blocked by rewritten F2 inherited fields.",
            )

    graph_nodes = {node.object_id: node for node in graph.nodes}
    proposals: list[BranchProposal] = []
    diagnostics: list[BranchProposalDiagnostic] = []
    matched_anomaly_ids: set[str] = set()

    for work_item in sorted(watch_plan.work_items, key=lambda item: item.sort_key):
        domain_item = domain_by_work_item.get(work_item.work_item_id)
        if domain_item is None:
            diagnostics.append(
                _diagnostic(
                    BranchProposalDiagnosticCode.DOMAIN_INPUT_BLOCKED,
                    "domain-playbook",
                    f"No domain playbook item is bound to F2 work item {work_item.work_item_id}.",
                    work_item.source_object_id,
                )
            )
            continue

        source_node = graph_nodes.get(work_item.source_object_id)
        if source_node is None or source_node.kind != work_item.source_object_type:
            diagnostics.append(
                _diagnostic(
                    BranchProposalDiagnosticCode.MISSING_SOURCE_BINDING,
                    "industry-graph",
                    f"F2 source {work_item.source_object_type.value}:{work_item.source_object_id} has no matching graph node.",
                    work_item.source_object_id,
                )
            )
            continue

        relevant_paths = [
            path
            for path in graph.evidence_paths
            if path.start_object_id == source_node.object_id
            and path.start_revision == source_node.revision
        ]
        unresolved_path_ids = sorted(
            path.path_id
            for path in relevant_paths
            if path.status == IndustryGraphPathStatus.UNRESOLVED
        )
        if unresolved_path_ids:
            diagnostics.append(
                _diagnostic(
                    BranchProposalDiagnosticCode.UNRESOLVED_GRAPH_INPUT,
                    "industry-graph",
                    f"Source {source_node.object_id}:r{source_node.revision} has unresolved graph paths: {unresolved_path_ids}.",
                    source_node.object_id,
                )
            )
            continue

        observed_path_ids = sorted(
            path.path_id
            for path in relevant_paths
            if path.status == IndustryGraphPathStatus.OBSERVED
        )
        anomaly_ids = _matching_anomaly_ids(
            source_object_id=source_node.object_id,
            source_revision=source_node.revision,
            source_kind=source_node.kind,
            graph=graph,
            anomalies=anomalies,
        )
        matched_anomaly_ids.update(anomaly_ids)
        budget_limit, depth_limit, stop_condition = _BUDGETS[work_item.research_mode]
        expected_evidence: list[str] = []
        _append_unique(expected_evidence, work_item.completion_evidence)
        _append_unique(
            expected_evidence,
            [check.completion_evidence for check in domain_item.checks],
        )
        for candidate in anomalies.candidates:
            if candidate.candidate_id in anomaly_ids:
                _append_unique(expected_evidence, candidate.required_evidence)

        identity = {
            "anomaly_candidate_ids": anomaly_ids,
            "depth_limit": depth_limit,
            "domain_playbook_id": domain_item.playbook_id,
            "domain_playbook_version": domain_item.playbook_version,
            "graph_observed_path_ids": observed_path_ids,
            "query": work_item.query,
            "research_mode": work_item.research_mode.value,
            "source_object_id": source_node.object_id,
            "source_revision": source_node.revision,
            "state_version": watch_plan.state_version,
            "work_item_id": work_item.work_item_id,
        }
        proposals.append(
            BranchProposal(
                proposal_id=_proposal_id(identity),
                work_item_id=work_item.work_item_id,
                query=work_item.query,
                research_mode=work_item.research_mode,
                source_object_type=work_item.source_object_type,
                source_object_id=source_node.object_id,
                source_revision=source_node.revision,
                anomaly_candidate_ids=anomaly_ids,
                graph_binding=BranchGraphBinding(
                    source_object_id=source_node.object_id,
                    source_revision=source_node.revision,
                    source_kind=source_node.kind,
                    observed_path_ids=observed_path_ids,
                    unresolved_path_ids=[],
                ),
                objective=(
                    f"Investigate '{work_item.query}' within the bounded "
                    f"{work_item.research_mode.value} branch."
                ),
                budget_limit=budget_limit,
                depth_limit=depth_limit,
                stop_condition=stop_condition,
                expected_evidence=expected_evidence,
                domain_playbook_id=domain_item.playbook_id,
                domain_playbook_version=domain_item.playbook_version,
                state_version=watch_plan.state_version,
            )
        )

    unmatched_anomalies = _unmatched_anomaly_ids(
        matched_ids=matched_anomaly_ids,
        anomalies=anomalies,
    )
    if unmatched_anomalies:
        diagnostics.append(
            _diagnostic(
                BranchProposalDiagnosticCode.UNBOUND_ANOMALY,
                "anomaly-candidates",
                f"Anomaly candidates are not bound to any resolved F2 source graph path: {unmatched_anomalies}.",
            )
        )

    if diagnostics:
        diagnostics.sort(key=lambda item: (item.component, item.object_id or "", item.code.value))
        return _result(
            status="blocked",
            watch_plan=watch_plan,
            proposals=[],
            diagnostics=diagnostics,
            explanation="Branch proposal generation is blocked by unresolved or conflicting inputs.",
        )

    proposals.sort(key=lambda item: item.proposal_id)
    return _result(
        status="ok",
        watch_plan=watch_plan,
        proposals=proposals,
        diagnostics=[],
        explanation=f"Generated {len(proposals)} bounded, non-executable branch proposal(s).",
    )


def build_branch_proposals(workspace_path: Path) -> BranchProposalResult:
    """Build F2–F5 inputs through one read-only StateAuthority session."""
    workspace_config = load_workspace_config(workspace_path)
    authority = StateAuthority(workspace_path)
    try:
        state = authority.get_current_state()
        state_version = authority.get_current_state_version()
        link_cache: dict[tuple[str, int], list[CanonicalLink]] = {}

        def read_links(owner_id: str, owner_revision: int) -> list[CanonicalLink]:
            key = (owner_id, owner_revision)
            if key not in link_cache:
                link_cache[key] = authority.get_links_for_revision(owner_id, owner_revision)
            return link_cache[key]

        watch_queries = generate_watch_queries(
            state,
            topic_id=workspace_config.topic_id,
            state_version=state_version,
            read_links=read_links,
        )
        watch_plan = compile_watch_plan(watch_queries)
        graph = generate_industry_graph(
            state,
            topic_id=workspace_config.topic_id,
            state_version=state_version,
            read_links=read_links,
        )
        domain_playbook = compile_domain_playbook(watch_plan)
        histories = {
            revision.object_id: authority.get_object_history(revision.object_id)
            for revision in state
            if revision.topic_id == workspace_config.topic_id
            and revision.validity == ValidityStatus.ACTIVE
            and revision.kind in {ObjectKind.OBSERVATION, ObjectKind.EVIDENCE, ObjectKind.CLAIM}
        }
        anomalies = compile_anomaly_candidates(
            state,
            histories,
            topic_id=workspace_config.topic_id,
            state_version=state_version,
        )
        return compile_branch_proposals(watch_plan, graph, domain_playbook, anomalies)
    finally:
        authority.close()
