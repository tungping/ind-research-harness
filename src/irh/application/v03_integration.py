"""Compose one deterministic, read-only v0.3 F1-F7 integration snapshot."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from pathlib import Path

from sqlalchemy import func, select

from irh.application.anomaly_candidates import compile_anomaly_candidates
from irh.application.branch_proposals import compile_branch_proposals
from irh.application.domain_playbook import compile_domain_playbook
from irh.application.industry_graph import generate_industry_graph
from irh.application.state_authority import StateAuthority
from irh.application.state_hygiene import compile_state_hygiene
from irh.application.watch_plan import compile_watch_plan
from irh.application.watch_queries import generate_watch_queries
from irh.application.workspace import load_workspace_config
from irh.contracts.anomaly import AnomalyCandidateResult
from irh.contracts.branch_proposals import BranchProposalResult
from irh.contracts.canonical import CanonicalLink, CanonicalRevision, ObjectKind, ValidityStatus
from irh.contracts.domain_playbook import DomainPlaybookResult
from irh.contracts.industry_graph import IndustryGraphEdge, IndustryGraphResult
from irh.contracts.state_hygiene import StateHygieneResult
from irh.contracts.v03_integration import (
    V03IntegrationBinding,
    V03IntegrationBindingType,
    V03IntegrationResult,
    V03IntegrationSideEffects,
    V03IntegrationStage,
    V03IntegrationStageStatus,
    V03IntegrationStatus,
    V03IntegrationSummary,
)
from irh.contracts.watch import WatchPlanResult, WatchQueryResult
from irh.infrastructure.executors.call_ledger import get_real_call_ledger
from irh.infrastructure.persistence.models import CommitModel, ReportBuildModel

F8_FIXTURE_ID = "mvp-0.3-f8-frozen-fixture-v1"

LinkSnapshot = Mapping[tuple[str, int], Sequence[CanonicalLink]]
HistorySnapshot = Mapping[str, Sequence[CanonicalRevision]]


def _stable_id(prefix: str, identity: object) -> str:
    encoded = json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return f"{prefix}-{hashlib.sha256(encoded.encode('utf-8')).hexdigest()[:24]}"


def _sha256(value: object) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return f"sha256:{hashlib.sha256(encoded.encode('utf-8')).hexdigest()}"


def _stage_status(raw_status: str) -> V03IntegrationStageStatus:
    if raw_status == "ok":
        return V03IntegrationStageStatus.OK
    if raw_status == "empty":
        return V03IntegrationStageStatus.EMPTY
    if raw_status == "conflict":
        return V03IntegrationStageStatus.CONFLICT
    return V03IntegrationStageStatus.BLOCKED


def _stage(
    stage: str,
    raw_status: str,
    item_count: int,
    explanation: str,
) -> V03IntegrationStage:
    return V03IntegrationStage(
        stage=stage,
        status=_stage_status(raw_status),
        item_count=item_count,
        explanation=explanation,
    )


def _sort_bindings(bindings: Sequence[V03IntegrationBinding]) -> list[V03IntegrationBinding]:
    return sorted(
        bindings,
        key=lambda binding: json.dumps(
            binding.model_dump(mode="json"), ensure_ascii=False, sort_keys=True
        ),
    )


def _current_revision(
    current_by_key: Mapping[tuple[str, int], CanonicalRevision],
    current_by_id: Mapping[str, CanonicalRevision],
    object_id: str,
    revision: int,
) -> CanonicalRevision | None:
    return current_by_key.get((object_id, revision)) or current_by_id.get(object_id)


def _snapshot_digest(
    *,
    fixture_id: str,
    topic_id: str,
    state_version: int,
    state: Sequence[CanonicalRevision],
    link_snapshot: LinkSnapshot,
    histories: HistorySnapshot,
) -> str:
    revisions = sorted(
        (revision.model_dump(mode="json") for revision in state),
        key=lambda item: (item["object_id"], item["revision"], item["kind"]),
    )
    links = sorted(
        (link.model_dump(mode="json") for values in link_snapshot.values() for link in values),
        key=lambda item: (
            item["owner_id"],
            item["owner_revision"],
            item["target_id"],
            item["target_revision"],
            item["relation"],
            item["rationale"],
            item["qa_record_id"] or "",
        ),
    )
    history_revisions = sorted(
        (revision.model_dump(mode="json") for values in histories.values() for revision in values),
        key=lambda item: (item["object_id"], item["revision"], item["kind"]),
    )
    return _sha256(
        {
            "fixture_id": fixture_id,
            "topic_id": topic_id,
            "state_version": state_version,
            "revisions": revisions,
            "links": links,
            "histories": history_revisions,
        }
    )


def _graph_edge_id(edge: IndustryGraphEdge) -> str:
    return _stable_id("graph-edge", edge.model_dump(mode="json"))


def _build_bindings(
    *,
    current_state: Sequence[CanonicalRevision],
    watch_queries: WatchQueryResult,
    watch_plan: WatchPlanResult,
    graph: IndustryGraphResult,
    domain_playbook: DomainPlaybookResult,
    anomalies: AnomalyCandidateResult,
    branch_proposals: BranchProposalResult,
    hygiene: StateHygieneResult,
) -> list[V03IntegrationBinding]:
    current_by_id = {revision.object_id: revision for revision in current_state}
    current_by_key = {
        (revision.object_id, revision.revision): revision for revision in current_state
    }
    bindings: list[V03IntegrationBinding] = []

    for query in watch_queries.queries:
        source = current_by_id[query.source_object_id]
        bindings.append(
            V03IntegrationBinding(
                binding_type=V03IntegrationBindingType.WATCH_QUERY_SOURCE,
                artifact_id=_stable_id("watch-query", query.model_dump(mode="json")),
                object_id=source.object_id,
                revision=source.revision,
                kind=source.kind,
                rationale=query.reason.value,
            )
        )

    for item in domain_playbook.items:
        source = current_by_id[item.source_object_id]
        bindings.append(
            V03IntegrationBinding(
                binding_type=V03IntegrationBindingType.DOMAIN_WORK_ITEM,
                artifact_id=item.work_item_id,
                object_id=source.object_id,
                revision=source.revision,
                kind=source.kind,
                rationale=f"{item.playbook_id}@{item.playbook_version}",
            )
        )

    for edge in graph.edges:
        owner = current_by_key[(edge.owner_id, edge.owner_revision)]
        target = current_by_id.get(edge.target_id)
        bindings.append(
            V03IntegrationBinding(
                binding_type=V03IntegrationBindingType.GRAPH_EDGE,
                artifact_id=_graph_edge_id(edge),
                object_id=owner.object_id,
                revision=owner.revision,
                kind=owner.kind,
                related_object_id=edge.target_id,
                related_revision=edge.target_revision,
                related_kind=target.kind if target is not None else None,
                relation=edge.relation,
                rationale=edge.rationale,
                qa_record_id=edge.qa_record_id,
                target_status=edge.target_status.value,
                unresolved_reason=(
                    edge.unresolved_reason.value if edge.unresolved_reason is not None else None
                ),
            )
        )

    for path in graph.evidence_paths:
        start = current_by_key[(path.start_object_id, path.start_revision)]
        related_object_id = path.terminal_object_id or path.unresolved_target_id
        related_revision = path.terminal_revision or path.unresolved_target_revision
        related = current_by_id.get(related_object_id) if related_object_id else None
        bindings.append(
            V03IntegrationBinding(
                binding_type=V03IntegrationBindingType.GRAPH_PATH,
                artifact_id=path.path_id,
                object_id=start.object_id,
                revision=start.revision,
                kind=start.kind,
                related_object_id=related_object_id,
                related_revision=related_revision,
                related_kind=related.kind if related is not None else path.terminal_kind,
                path_id=path.path_id,
                rationale=path.explanation,
                path_status=path.status.value,
                unresolved_reason=(
                    path.unresolved_reason.value if path.unresolved_reason is not None else None
                ),
            )
        )
        for edge_index, edge in enumerate(path.edges):
            owner = current_by_key[(edge.owner_id, edge.owner_revision)]
            target = current_by_id.get(edge.target_id)
            bindings.append(
                V03IntegrationBinding(
                    binding_type=V03IntegrationBindingType.GRAPH_EDGE,
                    artifact_id=_stable_id(
                        "graph-path-edge",
                        {
                            "edge": edge.model_dump(mode="json"),
                            "edge_index": edge_index,
                            "path_id": path.path_id,
                        },
                    ),
                    object_id=owner.object_id,
                    revision=owner.revision,
                    kind=owner.kind,
                    related_object_id=edge.target_id,
                    related_revision=edge.target_revision,
                    related_kind=target.kind if target is not None else None,
                    relation=edge.relation,
                    path_id=path.path_id,
                    path_edge_index=edge_index,
                    rationale=edge.rationale,
                    qa_record_id=edge.qa_record_id,
                    target_status=edge.target_status.value,
                    unresolved_reason=(
                        edge.unresolved_reason.value if edge.unresolved_reason is not None else None
                    ),
                )
            )

    for candidate in anomalies.candidates:
        current = current_by_key[(candidate.trigger_object_id, candidate.trigger_revision)]
        prior = current_by_key.get(
            (candidate.prior_comparison.object_id, candidate.prior_comparison.revision)
        )
        bindings.append(
            V03IntegrationBinding(
                binding_type=V03IntegrationBindingType.ANOMALY_COMPARISON,
                artifact_id=candidate.candidate_id,
                object_id=current.object_id,
                revision=current.revision,
                kind=current.kind,
                related_object_id=candidate.prior_comparison.object_id,
                related_revision=candidate.prior_comparison.revision,
                related_kind=prior.kind if prior is not None else candidate.prior_comparison.kind,
                rationale=candidate.rationale,
            )
        )

    for branch_proposal in branch_proposals.proposals:
        source = current_by_key[(branch_proposal.source_object_id, branch_proposal.source_revision)]
        path_ids: list[str | None] = list(branch_proposal.graph_binding.observed_path_ids)
        if not path_ids:
            path_ids.append(None)
        anomaly_ids: list[str | None] = list(branch_proposal.anomaly_candidate_ids)
        if not anomaly_ids:
            anomaly_ids.append(None)
        for path_id in path_ids:
            for anomaly_candidate_id in anomaly_ids:
                bindings.append(
                    V03IntegrationBinding(
                        binding_type=V03IntegrationBindingType.BRANCH_PROPOSAL_SOURCE,
                        artifact_id=branch_proposal.proposal_id,
                        object_id=source.object_id,
                        revision=source.revision,
                        kind=source.kind,
                        path_id=path_id,
                        work_item_id=branch_proposal.work_item_id,
                        anomaly_candidate_id=anomaly_candidate_id,
                        rationale=branch_proposal.objective,
                    )
                )

    for finding in hygiene.findings:
        target = current_by_key.get((finding.object_id, finding.object_revision))
        if target is None:
            target = current_by_id[finding.object_id]
        bindings.append(
            V03IntegrationBinding(
                binding_type=V03IntegrationBindingType.HYGIENE_TARGET,
                artifact_id=finding.finding_id,
                object_id=target.object_id,
                revision=target.revision,
                kind=target.kind,
                related_object_id=finding.related_object_id,
                related_revision=finding.related_revision,
                related_kind=finding.related_kind,
                path_id=finding.path_ids[0] if finding.path_ids else None,
                rationale=finding.reason,
            )
        )

    for hygiene_proposal in hygiene.repair_proposals:
        for source_binding in hygiene_proposal.source_bindings:
            source_revision = _current_revision(
                current_by_key,
                current_by_id,
                source_binding.object_id,
                source_binding.revision,
            )
            if source_revision is None:
                continue
            bindings.append(
                V03IntegrationBinding(
                    binding_type=V03IntegrationBindingType.HYGIENE_SOURCE,
                    artifact_id=hygiene_proposal.repair_proposal_id,
                    object_id=source_binding.object_id,
                    revision=source_binding.revision,
                    kind=source_binding.kind or source_revision.kind,
                    relation=source_binding.relation,
                    path_id=source_binding.path_id,
                    rationale=hygiene_proposal.reason,
                )
            )

    return _sort_bindings(bindings)


def compile_v03_integration(
    *,
    current_state: Sequence[CanonicalRevision],
    topic_id: str,
    state_version: int,
    link_snapshot: LinkSnapshot,
    watch_queries: WatchQueryResult,
    watch_plan: WatchPlanResult,
    graph: IndustryGraphResult,
    domain_playbook: DomainPlaybookResult,
    anomalies: AnomalyCandidateResult,
    histories: HistorySnapshot,
    branch_proposals: BranchProposalResult,
    hygiene: StateHygieneResult,
    state_version_after: int,
    state_commit_count_before: int,
    state_commit_count_after: int,
    report_build_count_before: int,
    report_build_count_after: int,
    external_call_count_before: int,
    external_call_count_after: int,
    fixture_id: str = F8_FIXTURE_ID,
) -> V03IntegrationResult:
    """Compile one integrated result from already-materialized read-only stage outputs."""
    stages = [
        _stage(
            "F1_watch_queries",
            watch_queries.status,
            len(watch_queries.queries),
            watch_queries.explanation,
        ),
        _stage(
            "F2_watch_plan", watch_plan.status, len(watch_plan.work_items), watch_plan.explanation
        ),
        _stage(
            "F3_industry_graph",
            graph.status,
            graph.summary.node_count + graph.summary.edge_count + len(graph.evidence_paths),
            graph.explanation,
        ),
        _stage(
            "F4_domain_playbook",
            domain_playbook.status,
            len(domain_playbook.items),
            domain_playbook.explanation,
        ),
        _stage(
            "F5_anomaly_candidates",
            anomalies.status,
            len(anomalies.candidates),
            anomalies.explanation,
        ),
        _stage(
            "F6_branch_proposals",
            branch_proposals.status,
            len(branch_proposals.proposals),
            branch_proposals.explanation,
        ),
        _stage(
            "F7_state_hygiene",
            hygiene.status,
            len(hygiene.findings) + len(hygiene.repair_proposals),
            hygiene.explanation,
        ),
    ]
    bindings = _build_bindings(
        current_state=current_state,
        watch_queries=watch_queries,
        watch_plan=watch_plan,
        graph=graph,
        domain_playbook=domain_playbook,
        anomalies=anomalies,
        branch_proposals=branch_proposals,
        hygiene=hygiene,
    )
    watch_query_keys = sorted(
        _stable_id("watch-query", query.model_dump(mode="json")) for query in watch_queries.queries
    )
    graph_edge_ids = sorted(_graph_edge_id(edge) for edge in graph.edges)
    graph_path_ids = sorted(path.path_id for path in graph.evidence_paths)
    summary = V03IntegrationSummary(
        current_object_count=len(current_state),
        graph_node_count=graph.summary.node_count,
        graph_edge_count=graph.summary.edge_count,
        graph_observed_path_count=graph.summary.observed_path_count,
        graph_unresolved_path_count=graph.summary.unresolved_path_count,
        history_revision_keys=sorted(
            f"{revision.object_id}:r{revision.revision}"
            for values in histories.values()
            for revision in values
        ),
        watch_query_keys=watch_query_keys,
        work_item_ids=sorted(item.work_item_id for item in watch_plan.work_items),
        domain_work_item_ids=sorted(item.work_item_id for item in domain_playbook.items),
        graph_edge_ids=graph_edge_ids,
        graph_path_ids=graph_path_ids,
        anomaly_candidate_ids=sorted(item.candidate_id for item in anomalies.candidates),
        branch_proposal_ids=sorted(item.proposal_id for item in branch_proposals.proposals),
        hygiene_finding_ids=sorted(item.finding_id for item in hygiene.findings),
        repair_proposal_ids=sorted(item.repair_proposal_id for item in hygiene.repair_proposals),
        binding_count=len(bindings),
    )
    counter_regressed = any(
        after < before
        for before, after in (
            (state_commit_count_before, state_commit_count_after),
            (report_build_count_before, report_build_count_after),
            (external_call_count_before, external_call_count_after),
        )
    )
    side_effects = V03IntegrationSideEffects(
        state_version_before=state_version,
        state_version_after=state_version_after,
        state_commit_count_before=state_commit_count_before,
        state_commit_count_after=state_commit_count_after,
        report_build_count_before=report_build_count_before,
        report_build_count_after=report_build_count_after,
        state_write_count=max(0, state_commit_count_after - state_commit_count_before),
        external_call_count_before=external_call_count_before,
        external_call_count_after=external_call_count_after,
        external_call_count=max(0, external_call_count_after - external_call_count_before),
        counter_regressed=counter_regressed,
        counter_scope=(
            "State CommitModel, ReportBuildModel and workspace RealCallLedger counts "
            "observed before and after the single StateAuthority read-only path"
        ),
    )

    stage_statuses = {stage.status for stage in stages}
    if (
        counter_regressed
        or side_effects.state_write_count
        or state_version_after != state_version
        or report_build_count_after != report_build_count_before
        or side_effects.external_call_count
    ):
        status = V03IntegrationStatus.BLOCKED
        explanation = "The integration snapshot observed a State or report-build side effect during its read-only run."
    elif V03IntegrationStageStatus.CONFLICT in stage_statuses:
        status = V03IntegrationStatus.CONFLICT
        explanation = "The integration snapshot contains a conflicting F1-F7 stage result."
    elif V03IntegrationStageStatus.BLOCKED in stage_statuses:
        status = V03IntegrationStatus.BLOCKED
        explanation = "The integration snapshot is blocked by one or more F1-F7 contracts."
    elif not watch_queries.queries or not watch_plan.work_items or not branch_proposals.proposals:
        status = V03IntegrationStatus.EMPTY
        explanation = "The workspace does not contain a complete F1-F7 work chain; the integrated result is empty."
    else:
        status = V03IntegrationStatus.PASS_OFFLINE_PENDING_INDEPENDENT_AUDIT
        explanation = (
            "One frozen canonical State snapshot completed the deterministic F1-F7 chain with "
            "stable IDs, revision-qualified bindings, and unchanged read-only side-effect counters."
        )

    return V03IntegrationResult(
        status=status,
        fixture_id=fixture_id,
        topic_id=topic_id,
        state_version=state_version,
        frozen_state_digest=_snapshot_digest(
            fixture_id=fixture_id,
            topic_id=topic_id,
            state_version=state_version,
            state=current_state,
            link_snapshot=link_snapshot,
            histories=histories,
        ),
        stages=stages,
        summary=summary,
        bindings=bindings,
        side_effects=side_effects,
        explanation=explanation,
        acceptance_note=(
            "This is an offline machine-gate result only. Independent review and any separately "
            "authorized bounded real sample remain required; historical real-run FAIL/BLOCKED/UNVERIFIED "
            "evidence is unchanged."
        ),
    )


def _report_build_count(authority: StateAuthority) -> int:
    with authority.session_factory() as session:
        return int(session.scalar(select(func.count()).select_from(ReportBuildModel)) or 0)


def _state_commit_count(authority: StateAuthority) -> int:
    with authority.session_factory() as session:
        return int(session.scalar(select(func.count()).select_from(CommitModel)) or 0)


def _external_call_count(workspace_path: Path) -> int:
    return get_real_call_ledger(workspace_path=workspace_path).calls_count


def build_v03_integration(
    workspace_path: Path,
    *,
    fixture_id: str = F8_FIXTURE_ID,
) -> V03IntegrationResult:
    """Read one State snapshot and compose F1-F7 without external calls or writes."""
    workspace_config = load_workspace_config(workspace_path)
    authority = StateAuthority(workspace_path)
    try:
        state_version = authority.get_current_state_version()
        state_commit_count_before = _state_commit_count(authority)
        report_build_count_before = _report_build_count(authority)
        external_call_count_before = _external_call_count(workspace_path)
        current_state = authority.get_current_state(as_of_version=state_version)
        link_cache: dict[tuple[str, int], list[CanonicalLink]] = {}

        def read_links(owner_id: str, owner_revision: int) -> Sequence[CanonicalLink]:
            key = (owner_id, owner_revision)
            if key not in link_cache:
                link_cache[key] = authority.get_links_for_revision(owner_id, owner_revision)
            return link_cache[key]

        watch_queries = generate_watch_queries(
            current_state,
            topic_id=workspace_config.topic_id,
            state_version=state_version,
            read_links=read_links,
        )
        watch_plan = compile_watch_plan(watch_queries)
        graph = generate_industry_graph(
            current_state,
            topic_id=workspace_config.topic_id,
            state_version=state_version,
            read_links=read_links,
        )
        domain_playbook = compile_domain_playbook(watch_plan)
        histories = {
            revision.object_id: authority.get_object_history(
                revision.object_id,
                as_of_version=state_version,
            )
            for revision in current_state
            if revision.topic_id == workspace_config.topic_id
            and revision.validity == ValidityStatus.ACTIVE
            and revision.kind in {ObjectKind.OBSERVATION, ObjectKind.EVIDENCE, ObjectKind.CLAIM}
        }
        anomalies = compile_anomaly_candidates(
            current_state,
            histories,
            topic_id=workspace_config.topic_id,
            state_version=state_version,
        )
        branch_proposals = compile_branch_proposals(
            watch_plan,
            graph,
            domain_playbook,
            anomalies,
        )
        hygiene = compile_state_hygiene(
            current_state,
            graph,
            topic_id=workspace_config.topic_id,
            state_version=state_version,
        )

        for revision in current_state:
            read_links(revision.object_id, revision.revision)
        link_snapshot = {key: tuple(values) for key, values in link_cache.items()}
        state_version_after = authority.get_current_state_version()
        state_commit_count_after = _state_commit_count(authority)
        report_build_count_after = _report_build_count(authority)
        external_call_count_after = _external_call_count(workspace_path)
        return compile_v03_integration(
            current_state=current_state,
            topic_id=workspace_config.topic_id,
            state_version=state_version,
            link_snapshot=link_snapshot,
            watch_queries=watch_queries,
            watch_plan=watch_plan,
            graph=graph,
            domain_playbook=domain_playbook,
            anomalies=anomalies,
            histories=histories,
            branch_proposals=branch_proposals,
            hygiene=hygiene,
            state_version_after=state_version_after,
            state_commit_count_before=state_commit_count_before,
            state_commit_count_after=state_commit_count_after,
            report_build_count_before=report_build_count_before,
            report_build_count_after=report_build_count_after,
            external_call_count_before=external_call_count_before,
            external_call_count_after=external_call_count_after,
            fixture_id=fixture_id,
        )
    finally:
        authority.close()
