"""Build deterministic, read-only State hygiene findings and proposals."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path

from irh.application.industry_graph import generate_industry_graph
from irh.application.state_authority import StateAuthority
from irh.application.workspace import load_workspace_config
from irh.contracts.canonical import (
    CanonicalLink,
    CanonicalRevision,
    ConfidenceLevel,
    LinkRelation,
    ObjectKind,
)
from irh.contracts.industry_graph import (
    IndustryGraphEdge,
    IndustryGraphEvidencePath,
    IndustryGraphNode,
    IndustryGraphPathStatus,
    IndustryGraphResult,
    IndustryGraphTargetStatus,
    IndustryGraphUnresolvedReason,
)
from irh.contracts.state_hygiene import (
    StateHygieneFinding,
    StateHygieneFindingType,
    StateHygieneRepairProposal,
    StateHygieneResolution,
    StateHygieneResult,
    StateHygieneSourceBinding,
    StateHygieneSummary,
)

NodeKey = tuple[str, int]
_HIGH_CONFIDENCE_KINDS = {ObjectKind.CLAIM, ObjectKind.THESIS}
_QUESTION_RESOLUTION_KINDS = {
    ObjectKind.OBSERVATION,
    ObjectKind.EVIDENCE,
    ObjectKind.CLAIM,
    ObjectKind.THESIS,
}
_SUPPORTING_RELATIONS = {LinkRelation.SUPPORTS, LinkRelation.DEPENDS_ON}
_NO_PROVENANCE = IndustryGraphUnresolvedReason.NO_PROVENANCE_TERMINAL


def _stable_id(prefix: str, identity: object) -> str:
    encoded = json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:24]
    return f"{prefix}-{digest}"


def _kind_text(kind: ObjectKind | None) -> str:
    return kind.value if kind is not None else "unknown"


def _binding_sort_key(binding: StateHygieneSourceBinding) -> tuple[str, int, str, str, str]:
    return (
        binding.object_id,
        binding.revision,
        _kind_text(binding.kind),
        binding.relation.value if binding.relation is not None else "",
        binding.path_id or "",
    )


def _deduplicate_bindings(
    bindings: Sequence[StateHygieneSourceBinding],
) -> list[StateHygieneSourceBinding]:
    unique: dict[tuple[object, ...], StateHygieneSourceBinding] = {}
    for binding in bindings:
        identity = (
            binding.object_id,
            binding.revision,
            binding.kind.value if binding.kind is not None else None,
            binding.relation.value if binding.relation is not None else None,
            binding.path_id,
        )
        unique[identity] = binding
    return sorted(unique.values(), key=_binding_sort_key)


def _node_binding(
    node: IndustryGraphNode,
    *,
    relation: LinkRelation | None = None,
    path_id: str | None = None,
) -> StateHygieneSourceBinding:
    return StateHygieneSourceBinding(
        object_id=node.object_id,
        revision=node.revision,
        kind=node.kind,
        relation=relation,
        path_id=path_id,
    )


def _revision_binding(
    revision: CanonicalRevision,
    *,
    path_id: str | None = None,
) -> StateHygieneSourceBinding:
    return StateHygieneSourceBinding(
        object_id=revision.object_id,
        revision=revision.revision,
        kind=revision.kind,
        path_id=path_id,
    )


def _edge_bindings(
    edge: IndustryGraphEdge,
    *,
    node_by_key: dict[NodeKey, IndustryGraphNode],
    current_by_id: dict[str, CanonicalRevision],
) -> list[StateHygieneSourceBinding]:
    owner = node_by_key.get((edge.owner_id, edge.owner_revision))
    target = current_by_id.get(edge.target_id)
    bindings: list[StateHygieneSourceBinding] = []
    if owner is not None:
        bindings.append(_node_binding(owner, relation=edge.relation))
    if target is not None:
        bindings.append(_revision_binding(target, path_id=None))
    return bindings


def _path_bindings(
    paths: Sequence[IndustryGraphEvidencePath],
    *,
    node_by_key: dict[NodeKey, IndustryGraphNode],
) -> list[StateHygieneSourceBinding]:
    bindings: list[StateHygieneSourceBinding] = []
    for path in paths:
        for node_ref in path.nodes:
            node = node_by_key.get((node_ref.object_id, node_ref.revision))
            if node is not None:
                bindings.append(_node_binding(node, path_id=path.path_id))
        if path.unresolved_target_id is not None and path.unresolved_target_revision is not None:
            bindings.append(
                StateHygieneSourceBinding(
                    object_id=path.unresolved_target_id,
                    revision=path.unresolved_target_revision,
                    path_id=path.path_id,
                )
            )
    return bindings


def _current_revisions(state: Sequence[CanonicalRevision]) -> dict[str, CanonicalRevision]:
    current: dict[str, CanonicalRevision] = {}
    for revision in state:
        previous = current.get(revision.object_id)
        if previous is None or revision.revision > previous.revision:
            current[revision.object_id] = revision
    return current


def _unresolved_resolution(paths: Sequence[IndustryGraphEvidencePath]) -> StateHygieneResolution:
    if not paths or all(path.unresolved_reason == _NO_PROVENANCE for path in paths):
        return StateHygieneResolution.CONFIRMED_ABSENCE
    return StateHygieneResolution.UNRESOLVED


def _first_unresolved_path(
    paths: Sequence[IndustryGraphEvidencePath],
) -> IndustryGraphEvidencePath | None:
    unresolved = [path for path in paths if path.status == IndustryGraphPathStatus.UNRESOLVED]
    return sorted(unresolved, key=lambda path: path.path_id)[0] if unresolved else None


def _is_supporting_observed_path(path: IndustryGraphEvidencePath) -> bool:
    """Only support/dependency edges can clear a high-confidence support finding."""
    return (
        path.status == IndustryGraphPathStatus.OBSERVED
        and bool(path.edges)
        and all(edge.relation in _SUPPORTING_RELATIONS for edge in path.edges)
    )


def _append_issue(
    findings: list[StateHygieneFinding],
    proposals: list[StateHygieneRepairProposal],
    *,
    finding_type: StateHygieneFindingType,
    resolution: StateHygieneResolution,
    object_id: str,
    object_revision: int,
    object_kind: ObjectKind,
    related_object_id: str | None,
    related_revision: int | None,
    related_kind: ObjectKind | None,
    path_ids: Sequence[str],
    observed_facts: Sequence[str],
    reason: str,
    proposed_diff_scope: Sequence[str],
    required_qa_gate: Sequence[str],
    source_bindings: Sequence[StateHygieneSourceBinding],
) -> None:
    normalized_paths = sorted(set(path_ids))
    facts = list(dict.fromkeys(observed_facts))
    scope = list(dict.fromkeys(proposed_diff_scope))
    gates = list(dict.fromkeys(required_qa_gate))
    bindings = _deduplicate_bindings(source_bindings)
    finding_identity = {
        "finding_type": finding_type.value,
        "resolution": resolution.value,
        "object_id": object_id,
        "object_revision": object_revision,
        "object_kind": object_kind.value,
        "related_object_id": related_object_id,
        "related_revision": related_revision,
        "related_kind": related_kind.value if related_kind is not None else None,
        "path_ids": normalized_paths,
        "observed_facts": facts,
        "reason": reason,
        "proposed_diff_scope": scope,
        "required_qa_gate": gates,
    }
    finding_id = _stable_id("state-hygiene-finding", finding_identity)
    finding = StateHygieneFinding(
        finding_id=finding_id,
        finding_type=finding_type,
        resolution=resolution,
        object_id=object_id,
        object_revision=object_revision,
        object_kind=object_kind,
        related_object_id=related_object_id,
        related_revision=related_revision,
        related_kind=related_kind,
        path_ids=normalized_paths,
        observed_facts=facts,
        reason=reason,
        proposed_diff_scope=scope,
        required_qa_gate=gates,
    )
    proposal_identity = {
        "finding_id": finding_id,
        "target_object_id": object_id,
        "target_revision": object_revision,
        "source_bindings": [binding.model_dump(mode="json") for binding in bindings],
        "proposed_diff_scope": scope,
        "required_qa_gate": gates,
    }
    proposal = StateHygieneRepairProposal(
        repair_proposal_id=_stable_id("state-hygiene-repair", proposal_identity),
        finding_id=finding_id,
        finding_type=finding_type,
        resolution=resolution,
        target_object_id=object_id,
        target_revision=object_revision,
        source_bindings=bindings,
        observed_facts=facts,
        reason=reason,
        proposed_diff_scope=scope,
        required_qa_gate=gates,
    )
    findings.append(finding)
    proposals.append(proposal)


def _issue_sort_key(finding: StateHygieneFinding) -> tuple[str, str, int, str, int, str]:
    return (
        finding.finding_type.value,
        finding.object_id,
        finding.object_revision,
        finding.related_object_id or "",
        finding.related_revision or 0,
        finding.finding_id,
    )


def compile_state_hygiene(
    state: Sequence[CanonicalRevision],
    graph: IndustryGraphResult,
    *,
    topic_id: str,
    state_version: int,
) -> StateHygieneResult:
    """Inspect current State and graph evidence without creating a State diff."""
    current_by_id = _current_revisions(state)
    active_nodes = sorted(
        graph.nodes, key=lambda node: (node.object_id, node.revision, node.kind.value)
    )
    if not active_nodes:
        return StateHygieneResult(
            status="empty",
            topic_id=topic_id,
            state_version=state_version,
            findings=[],
            repair_proposals=[],
            summary=StateHygieneSummary(
                active_object_count=0,
                finding_count=0,
                repair_proposal_count=0,
                confirmed_absence_count=0,
                unresolved_count=0,
            ),
            explanation=(
                "No active canonical objects exist for the configured topic, so State hygiene "
                "has no objects to inspect."
            ),
        )

    node_by_key = {(node.object_id, node.revision): node for node in active_nodes}
    edges_by_owner: dict[NodeKey, list[IndustryGraphEdge]] = defaultdict(list)
    incident_object_ids: dict[str, set[str]] = defaultdict(set)
    for edge in graph.edges:
        edges_by_owner[(edge.owner_id, edge.owner_revision)].append(edge)
        incident_object_ids[edge.owner_id].add(edge.target_id)
        incident_object_ids[edge.target_id].add(edge.owner_id)
    for edges in edges_by_owner.values():
        edges.sort(
            key=lambda edge: (
                edge.target_id,
                edge.target_revision,
                edge.relation.value,
                edge.rationale,
                edge.qa_record_id or "",
            )
        )

    paths_by_start: dict[NodeKey, list[IndustryGraphEvidencePath]] = defaultdict(list)
    for path in graph.evidence_paths:
        paths_by_start[(path.start_object_id, path.start_revision)].append(path)
    for paths in paths_by_start.values():
        paths.sort(key=lambda path: path.path_id)

    findings: list[StateHygieneFinding] = []
    proposals: list[StateHygieneRepairProposal] = []

    for node in active_nodes:
        if node.kind not in _HIGH_CONFIDENCE_KINDS or node.confidence != ConfidenceLevel.HIGH:
            continue
        paths = paths_by_start.get((node.object_id, node.revision), [])
        supporting_paths = [path for path in paths if _is_supporting_observed_path(path)]
        if supporting_paths:
            continue
        unresolved_paths = [
            path for path in paths if path.status == IndustryGraphPathStatus.UNRESOLVED
        ]
        non_supporting_observed_paths = [
            path
            for path in paths
            if path.status == IndustryGraphPathStatus.OBSERVED
            and not _is_supporting_observed_path(path)
        ]
        resolution = _unresolved_resolution(unresolved_paths)
        unresolved_path = _first_unresolved_path(unresolved_paths)
        related_object_id = unresolved_path.unresolved_target_id if unresolved_path else None
        related_revision = unresolved_path.unresolved_target_revision if unresolved_path else None
        related_kind = (
            current_by_id[related_object_id].kind
            if related_object_id is not None and related_object_id in current_by_id
            else None
        )
        if non_supporting_observed_paths:
            non_supporting_relations = sorted(
                {
                    edge.relation.value
                    for path in non_supporting_observed_paths
                    for edge in path.edges
                }
            )
            facts = [
                f"Observed provenance path(s) exist for {node.object_id}:r{node.revision}, "
                "but none use only supporting relations.",
                "Observed path relations: " + ", ".join(non_supporting_relations) + ".",
            ]
            reason = (
                "The high-confidence object has provenance paths, but CONTRADICTS/QUALIFIES "
                "relations do not establish supporting provenance."
            )
            if unresolved_path is not None:
                facts.append(
                    "At least one additional explicit path remains unresolved: "
                    + (
                        unresolved_path.unresolved_reason.value
                        if unresolved_path.unresolved_reason is not None
                        else "unknown"
                    )
                    + "."
                )
        elif resolution == StateHygieneResolution.UNRESOLVED and unresolved_path is not None:
            unresolved_reason = (
                unresolved_path.unresolved_reason.value
                if unresolved_path.unresolved_reason is not None
                else "unknown"
            )
            facts = [
                f"No observed provenance path reaches {node.object_id}:r{node.revision}.",
                f"At least one explicit path is unresolved ({unresolved_reason}).",
            ]
            reason = (
                "The high-confidence object lacks an observed provenance path and its current "
                "provenance cannot be resolved from explicit links."
            )
        else:
            facts = [
                f"No observed provenance path reaches {node.object_id}:r{node.revision}.",
                "All evaluated paths terminate without an explicit provenance object.",
            ]
            reason = (
                "The high-confidence object has no explicit evidence/provenance support in the "
                "current State graph."
            )
        scope = [
            f"review-confidence:{node.object_id}:r{node.revision}",
            "attach-observed-provenance-or-lower-confidence",
        ]
        gates = ["evidence-review", "qa-record", "state-diff-commit-authority"]
        _append_issue(
            findings,
            proposals,
            finding_type=StateHygieneFindingType.UNSUPPORTED_HIGH_CONFIDENCE,
            resolution=resolution,
            object_id=node.object_id,
            object_revision=node.revision,
            object_kind=node.kind,
            related_object_id=related_object_id,
            related_revision=related_revision,
            related_kind=related_kind,
            path_ids=[path.path_id for path in paths],
            observed_facts=facts,
            reason=reason,
            proposed_diff_scope=scope,
            required_qa_gate=gates,
            source_bindings=[
                _node_binding(node),
                *_path_bindings(paths, node_by_key=node_by_key),
            ],
        )

    for edge in sorted(
        (
            edge
            for edge in graph.edges
            if edge.target_status == IndustryGraphTargetStatus.UNRESOLVED
        ),
        key=lambda item: (
            item.owner_id,
            item.owner_revision,
            item.target_id,
            item.target_revision,
            item.relation.value,
        ),
    ):
        target = current_by_id.get(edge.target_id)
        target_kind = target.kind if target is not None else None
        edge_reason = (
            edge.unresolved_reason.value if edge.unresolved_reason is not None else "unknown"
        )
        facts = [
            f"Explicit {edge.relation.value} link {edge.owner_id}:r{edge.owner_revision} -> "
            f"{edge.target_id}:r{edge.target_revision} resolves as {edge_reason}.",
        ]
        if target is not None:
            facts.append(
                f"Current target revision is {target.revision} with validity {target.validity.value}."
            )
        _append_issue(
            findings,
            proposals,
            finding_type=StateHygieneFindingType.INVALID_DEPENDENCY,
            resolution=StateHygieneResolution.UNRESOLVED,
            object_id=edge.owner_id,
            object_revision=edge.owner_revision,
            object_kind=node_by_key[(edge.owner_id, edge.owner_revision)].kind,
            related_object_id=edge.target_id,
            related_revision=edge.target_revision,
            related_kind=target_kind,
            path_ids=[],
            observed_facts=facts,
            reason="An explicit dependency does not resolve to the requested current target revision.",
            proposed_diff_scope=[
                f"review-link:{edge.owner_id}:r{edge.owner_revision}->{edge.target_id}:r{edge.target_revision}",
                "remove-or-replace-invalid-dependency-through-reviewed-diff",
            ],
            required_qa_gate=["dependency-review", "qa-record", "state-diff-commit-authority"],
            source_bindings=_edge_bindings(
                edge,
                node_by_key=node_by_key,
                current_by_id=current_by_id,
            ),
        )

        if edge.unresolved_reason == IndustryGraphUnresolvedReason.STALE_REVISION:
            current_revision = target.revision if target is not None else None
            stale_facts = [
                *facts,
                f"The stored target revision is stale relative to current revision {current_revision}.",
            ]
            _append_issue(
                findings,
                proposals,
                finding_type=StateHygieneFindingType.RELATION_REVISION_INCONSISTENCY,
                resolution=StateHygieneResolution.UNRESOLVED,
                object_id=edge.owner_id,
                object_revision=edge.owner_revision,
                object_kind=node_by_key[(edge.owner_id, edge.owner_revision)].kind,
                related_object_id=edge.target_id,
                related_revision=edge.target_revision,
                related_kind=target_kind,
                path_ids=[],
                observed_facts=stale_facts,
                reason="The explicit relation points to a superseded target revision.",
                proposed_diff_scope=[
                    f"review-target-revision:{edge.owner_id}:r{edge.owner_revision}->{edge.target_id}:r{edge.target_revision}",
                    "replace-stale-target-only-through-reviewed-diff",
                ],
                required_qa_gate=["relation-review", "qa-record", "state-diff-commit-authority"],
                source_bindings=_edge_bindings(
                    edge,
                    node_by_key=node_by_key,
                    current_by_id=current_by_id,
                ),
            )

    for node in active_nodes:
        if node.kind == ObjectKind.QUESTION:
            continue
        if incident_object_ids.get(node.object_id):
            continue
        _append_issue(
            findings,
            proposals,
            finding_type=StateHygieneFindingType.ORPHAN_OBJECT,
            resolution=StateHygieneResolution.CONFIRMED_ABSENCE,
            object_id=node.object_id,
            object_revision=node.revision,
            object_kind=node.kind,
            related_object_id=None,
            related_revision=None,
            related_kind=None,
            path_ids=[],
            observed_facts=[
                f"Active object {node.object_id}:r{node.revision} has no explicit incoming or outgoing link.",
            ],
            reason="The active object is disconnected from every explicit State relation.",
            proposed_diff_scope=[
                f"review-orphan:{node.object_id}:r{node.revision}",
                "link-to-canonical-dependency-or-close-object-through-reviewed-diff",
            ],
            required_qa_gate=["object-review", "qa-record", "state-diff-commit-authority"],
            source_bindings=[_node_binding(node)],
        )

    for node in active_nodes:
        if node.kind != ObjectKind.QUESTION:
            continue
        owner_edges = edges_by_owner.get((node.object_id, node.revision), [])
        has_current_resolution = any(
            edge.target_status == IndustryGraphTargetStatus.PRESENT
            and current_by_id.get(edge.target_id) is not None
            and current_by_id[edge.target_id].kind in _QUESTION_RESOLUTION_KINDS
            for edge in owner_edges
        )
        if has_current_resolution:
            continue
        unresolved_edges = [
            edge
            for edge in owner_edges
            if edge.target_status == IndustryGraphTargetStatus.UNRESOLVED
        ]
        resolution = (
            StateHygieneResolution.UNRESOLVED
            if unresolved_edges
            else StateHygieneResolution.CONFIRMED_ABSENCE
        )
        facts = [
            f"Question {node.object_id}:r{node.revision} has no current evidence, claim, observation, or thesis dependency.",
        ]
        if unresolved_edges:
            facts.append(
                f"{len(unresolved_edges)} explicit question dependency link(s) remain unresolved."
            )
        _append_issue(
            findings,
            proposals,
            finding_type=StateHygieneFindingType.STALE_OPEN_QUESTION,
            resolution=resolution,
            object_id=node.object_id,
            object_revision=node.revision,
            object_kind=node.kind,
            related_object_id=unresolved_edges[0].target_id if unresolved_edges else None,
            related_revision=unresolved_edges[0].target_revision if unresolved_edges else None,
            related_kind=(
                current_by_id[unresolved_edges[0].target_id].kind
                if unresolved_edges and unresolved_edges[0].target_id in current_by_id
                else None
            ),
            path_ids=[],
            observed_facts=facts,
            reason="The active question has no explicit current resolution dependency.",
            proposed_diff_scope=[
                f"review-question:{node.object_id}:r{node.revision}",
                "bind-current-evidence-or-close-question-through-reviewed-diff",
            ],
            required_qa_gate=["question-review", "qa-record", "state-diff-commit-authority"],
            source_bindings=[
                _node_binding(node),
                *[
                    binding
                    for edge in unresolved_edges
                    for binding in _edge_bindings(
                        edge,
                        node_by_key=node_by_key,
                        current_by_id=current_by_id,
                    )
                ],
            ],
        )

    findings.sort(key=_issue_sort_key)
    proposal_by_finding = {proposal.finding_id: proposal for proposal in proposals}
    proposals = [proposal_by_finding[finding.finding_id] for finding in findings]
    summary = StateHygieneSummary(
        active_object_count=len(active_nodes),
        finding_count=len(findings),
        repair_proposal_count=len(proposals),
        confirmed_absence_count=sum(
            finding.resolution == StateHygieneResolution.CONFIRMED_ABSENCE for finding in findings
        ),
        unresolved_count=sum(
            finding.resolution == StateHygieneResolution.UNRESOLVED for finding in findings
        ),
    )
    if findings:
        explanation = (
            f"State hygiene found {summary.finding_count} bounded issue(s) across "
            f"{summary.active_object_count} active object(s); no State changes were proposed or committed."
        )
    else:
        explanation = (
            f"No State hygiene findings were detected across {summary.active_object_count} active "
            "object(s); no State changes were proposed or committed."
        )
    return StateHygieneResult(
        status="ok",
        topic_id=topic_id,
        state_version=state_version,
        findings=findings,
        repair_proposals=proposals,
        summary=summary,
        explanation=explanation,
    )


def build_state_hygiene(workspace_path: Path) -> StateHygieneResult:
    """Read current State once and build the read-only hygiene report."""
    workspace_config = load_workspace_config(workspace_path)
    authority = StateAuthority(workspace_path)
    try:
        state = authority.get_current_state()
        state_version = authority.get_current_state_version()
        link_cache: dict[NodeKey, list[CanonicalLink]] = {}

        def read_links(owner_id: str, owner_revision: int) -> Sequence[CanonicalLink]:
            key = (owner_id, owner_revision)
            if key not in link_cache:
                link_cache[key] = authority.get_links_for_revision(owner_id, owner_revision)
            return link_cache[key]

        graph = generate_industry_graph(
            state,
            topic_id=workspace_config.topic_id,
            state_version=state_version,
            read_links=read_links,
        )
        return compile_state_hygiene(
            state,
            graph,
            topic_id=workspace_config.topic_id,
            state_version=state_version,
        )
    finally:
        authority.close()
