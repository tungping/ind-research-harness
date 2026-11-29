"""Build a deterministic, read-only graph view from canonical State."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from collections.abc import Callable, Sequence
from pathlib import Path

from irh.application.state_authority import StateAuthority
from irh.application.workspace import load_workspace_config
from irh.contracts.canonical import (
    CanonicalLink,
    CanonicalRevision,
    ObjectKind,
    ValidityStatus,
)
from irh.contracts.industry_graph import (
    IndustryGraphEdge,
    IndustryGraphEvidencePath,
    IndustryGraphNode,
    IndustryGraphNodeRef,
    IndustryGraphPathStatus,
    IndustryGraphResult,
    IndustryGraphSummary,
    IndustryGraphTargetStatus,
    IndustryGraphUnresolvedReason,
)

LinkReader = Callable[[str, int], Sequence[CanonicalLink]]
NodeKey = tuple[str, int]

_PROVENANCE_KINDS = {
    ObjectKind.SOURCE,
    ObjectKind.SOURCE_SNAPSHOT,
    ObjectKind.OBSERVATION,
    ObjectKind.EVIDENCE,
}
_PATH_START_KINDS = {ObjectKind.CLAIM, ObjectKind.THESIS}


def _clean_text(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())


def _temporal_text(value: object) -> str:
    if not isinstance(value, dict):
        return _clean_text(value)
    return _clean_text(value.get("normalized_value") or value.get("raw_text"))


def _display_text(revision: CanonicalRevision) -> str:
    payload = revision.payload
    if revision.kind == ObjectKind.SOURCE:
        parts = [
            _clean_text(payload.get("publisher")),
            _clean_text(payload.get("source_type")),
            _clean_text(payload.get("canonical_locator")),
        ]
    elif revision.kind == ObjectKind.SOURCE_SNAPSHOT:
        parts = [
            f"Snapshot of {_clean_text(payload.get('source_id'))}",
            _temporal_text(payload.get("published_at")),
            _clean_text(payload.get("data_period")),
        ]
    elif revision.kind == ObjectKind.OBSERVATION:
        parts = [_clean_text(payload.get("raw_text")), _clean_text(payload.get("locator"))]
    elif revision.kind == ObjectKind.EVIDENCE:
        parts = [_clean_text(payload.get("extracted_text")), _clean_text(payload.get("locator"))]
    elif revision.kind == ObjectKind.CLAIM:
        parts = [_clean_text(payload.get("statement")), _clean_text(payload.get("subject"))]
    elif revision.kind == ObjectKind.THESIS:
        parts = [_clean_text(payload.get("statement")), _clean_text(payload.get("hypothesis"))]
    else:
        parts = [
            _clean_text(payload.get("question_text")),
            _clean_text(payload.get("required_evidence")),
        ]

    text = " — ".join(part for part in parts if part)
    return text or revision.object_id


def _node_ref(revision: CanonicalRevision | IndustryGraphNode) -> IndustryGraphNodeRef:
    return IndustryGraphNodeRef(
        object_id=revision.object_id,
        revision=revision.revision,
        kind=revision.kind,
    )


def _edge_sort_key(link: CanonicalLink) -> tuple[str, int, str, int, str, str, str]:
    return (
        link.owner_id,
        link.owner_revision,
        link.target_id,
        link.target_revision,
        link.relation.value,
        _clean_text(link.rationale),
        link.qa_record_id or "",
    )


def _resolve_target(
    link: CanonicalLink,
    current_by_id: dict[str, CanonicalRevision],
    topic_id: str,
) -> tuple[IndustryGraphTargetStatus, IndustryGraphUnresolvedReason | None]:
    target = current_by_id.get(link.target_id)
    if target is None:
        return IndustryGraphTargetStatus.UNRESOLVED, IndustryGraphUnresolvedReason.MISSING_OBJECT
    if target.revision != link.target_revision:
        return IndustryGraphTargetStatus.UNRESOLVED, IndustryGraphUnresolvedReason.STALE_REVISION
    if target.topic_id != topic_id:
        return (
            IndustryGraphTargetStatus.UNRESOLVED,
            IndustryGraphUnresolvedReason.CROSS_TOPIC_OBJECT,
        )
    if target.validity != ValidityStatus.ACTIVE:
        return IndustryGraphTargetStatus.UNRESOLVED, IndustryGraphUnresolvedReason.INACTIVE_OBJECT
    return IndustryGraphTargetStatus.PRESENT, None


def _path_id(
    *,
    nodes: Sequence[IndustryGraphNodeRef],
    edges: Sequence[IndustryGraphEdge],
    status: IndustryGraphPathStatus,
    unresolved_reason: IndustryGraphUnresolvedReason | None,
    unresolved_target_id: str | None,
    unresolved_target_revision: int | None,
) -> str:
    identity = {
        "nodes": [node.model_dump(mode="json") for node in nodes],
        "edges": [edge.model_dump(mode="json") for edge in edges],
        "status": status.value,
        "unresolved_reason": unresolved_reason.value if unresolved_reason else None,
        "unresolved_target_id": unresolved_target_id,
        "unresolved_target_revision": unresolved_target_revision,
    }
    encoded = json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:24]
    return f"graph-path-{digest}"


def _make_path(
    *,
    nodes: Sequence[IndustryGraphNodeRef],
    edges: Sequence[IndustryGraphEdge],
    status: IndustryGraphPathStatus,
    unresolved_reason: IndustryGraphUnresolvedReason | None = None,
    unresolved_target_id: str | None = None,
    unresolved_target_revision: int | None = None,
) -> IndustryGraphEvidencePath:
    start = nodes[0]
    terminal = nodes[-1] if status == IndustryGraphPathStatus.OBSERVED else None
    if status == IndustryGraphPathStatus.OBSERVED:
        assert terminal is not None
        explanation = (
            f"Explicit links trace {start.object_id}:r{start.revision} to "
            f"{terminal.object_id}:r{terminal.revision} ({terminal.kind.value})."
        )
    elif unresolved_reason == IndustryGraphUnresolvedReason.NO_PROVENANCE_TERMINAL:
        explanation = f"No explicit link from {start.object_id}:r{start.revision} reaches a provenance object."
    elif unresolved_reason == IndustryGraphUnresolvedReason.CYCLE_DETECTED:
        explanation = (
            f"Explicit link traversal from {start.object_id}:r{start.revision} returns to "
            f"{unresolved_target_id}:r{unresolved_target_revision}; cycle detected before a "
            "provenance terminal."
        )
    else:
        explanation = (
            f"Explicit link traversal from {start.object_id}:r{start.revision} is unresolved at "
            f"{unresolved_target_id}:r{unresolved_target_revision}."
        )

    return IndustryGraphEvidencePath(
        path_id=_path_id(
            nodes=nodes,
            edges=edges,
            status=status,
            unresolved_reason=unresolved_reason,
            unresolved_target_id=unresolved_target_id,
            unresolved_target_revision=unresolved_target_revision,
        ),
        start_object_id=start.object_id,
        start_revision=start.revision,
        start_kind=start.kind,
        terminal_object_id=terminal.object_id if terminal else None,
        terminal_revision=terminal.revision if terminal else None,
        terminal_kind=terminal.kind if terminal else None,
        status=status,
        unresolved_reason=unresolved_reason,
        unresolved_target_id=unresolved_target_id,
        unresolved_target_revision=unresolved_target_revision,
        nodes=list(nodes),
        edges=list(edges),
        explanation=explanation,
    )


def _build_evidence_paths(
    nodes: Sequence[IndustryGraphNode],
    edges: Sequence[IndustryGraphEdge],
) -> list[IndustryGraphEvidencePath]:
    node_by_key = {(node.object_id, node.revision): node for node in nodes}
    present_by_owner: dict[NodeKey, list[IndustryGraphEdge]] = defaultdict(list)
    unresolved_by_owner: dict[NodeKey, list[IndustryGraphEdge]] = defaultdict(list)
    for edge in edges:
        owner_key = (edge.owner_id, edge.owner_revision)
        if edge.target_status == IndustryGraphTargetStatus.PRESENT:
            present_by_owner[owner_key].append(edge)
        else:
            unresolved_by_owner[owner_key].append(edge)

    for items in present_by_owner.values():
        items.sort(
            key=lambda item: (
                item.target_id,
                item.target_revision,
                item.relation.value,
                item.rationale,
                item.qa_record_id or "",
            )
        )
    for items in unresolved_by_owner.values():
        items.sort(
            key=lambda item: (
                item.target_id,
                item.target_revision,
                item.relation.value,
                item.rationale,
                item.qa_record_id or "",
            )
        )

    paths: list[IndustryGraphEvidencePath] = []

    def walk(
        current: IndustryGraphNode,
        path_nodes: list[IndustryGraphNodeRef],
        path_edges: list[IndustryGraphEdge],
        visited: set[NodeKey],
    ) -> None:
        current_key = (current.object_id, current.revision)
        unresolved_edges = unresolved_by_owner.get(current_key, [])
        for edge in unresolved_edges:
            paths.append(
                _make_path(
                    nodes=path_nodes,
                    edges=[*path_edges, edge],
                    status=IndustryGraphPathStatus.UNRESOLVED,
                    unresolved_reason=edge.unresolved_reason,
                    unresolved_target_id=edge.target_id,
                    unresolved_target_revision=edge.target_revision,
                )
            )

        if current.kind in _PROVENANCE_KINDS and path_edges:
            paths.append(
                _make_path(
                    nodes=path_nodes,
                    edges=path_edges,
                    status=IndustryGraphPathStatus.OBSERVED,
                )
            )

        present_edges = present_by_owner.get(current_key, [])
        if not present_edges:
            if not unresolved_edges and current.kind not in _PROVENANCE_KINDS:
                paths.append(
                    _make_path(
                        nodes=path_nodes,
                        edges=path_edges,
                        status=IndustryGraphPathStatus.UNRESOLVED,
                        unresolved_reason=IndustryGraphUnresolvedReason.NO_PROVENANCE_TERMINAL,
                    )
                )
            return

        for edge in present_edges:
            target_key = (edge.target_id, edge.target_revision)
            target = node_by_key.get(target_key)
            if target_key in visited:
                paths.append(
                    _make_path(
                        nodes=path_nodes,
                        edges=[*path_edges, edge],
                        status=IndustryGraphPathStatus.UNRESOLVED,
                        unresolved_reason=IndustryGraphUnresolvedReason.CYCLE_DETECTED,
                        unresolved_target_id=edge.target_id,
                        unresolved_target_revision=edge.target_revision,
                    )
                )
                continue
            if target is None:
                continue
            walk(
                target,
                [*path_nodes, _node_ref(target)],
                [*path_edges, edge],
                {*visited, target_key},
            )

    for start in sorted(
        (node for node in nodes if node.kind in _PATH_START_KINDS),
        key=lambda item: (item.object_id, item.revision, item.kind.value),
    ):
        start_key = (start.object_id, start.revision)
        walk(start, [_node_ref(start)], [], {start_key})

    return sorted(paths, key=lambda item: item.path_id)


def generate_industry_graph(
    state: Sequence[CanonicalRevision],
    *,
    topic_id: str,
    state_version: int,
    read_links: LinkReader,
) -> IndustryGraphResult:
    """Generate a stable graph from current State and explicit links only."""
    current_by_id: dict[str, CanonicalRevision] = {}
    for revision in state:
        existing = current_by_id.get(revision.object_id)
        if existing is None or revision.revision > existing.revision:
            current_by_id[revision.object_id] = revision

    included_revisions = sorted(
        (
            revision
            for revision in current_by_id.values()
            if revision.topic_id == topic_id and revision.validity == ValidityStatus.ACTIVE
        ),
        key=lambda item: (item.object_id, item.revision, item.kind.value),
    )
    nodes = [
        IndustryGraphNode(
            object_id=revision.object_id,
            revision=revision.revision,
            kind=revision.kind,
            topic_id=revision.topic_id,
            validity=revision.validity,
            confidence=revision.confidence,
            display_text=_display_text(revision),
        )
        for revision in included_revisions
    ]

    edges: list[IndustryGraphEdge] = []
    for owner in included_revisions:
        for link in sorted(read_links(owner.object_id, owner.revision), key=_edge_sort_key):
            target_status, unresolved_reason = _resolve_target(link, current_by_id, topic_id)
            edges.append(
                IndustryGraphEdge(
                    owner_id=link.owner_id,
                    owner_revision=link.owner_revision,
                    target_id=link.target_id,
                    target_revision=link.target_revision,
                    relation=link.relation,
                    rationale=link.rationale,
                    qa_record_id=link.qa_record_id,
                    target_status=target_status,
                    unresolved_reason=unresolved_reason,
                )
            )
    edges.sort(
        key=lambda item: (
            item.owner_id,
            item.owner_revision,
            item.target_id,
            item.target_revision,
            item.relation.value,
            item.rationale,
            item.qa_record_id or "",
        )
    )

    evidence_paths = _build_evidence_paths(nodes, edges)
    observed_path_count = sum(
        path.status == IndustryGraphPathStatus.OBSERVED for path in evidence_paths
    )
    unresolved_path_count = len(evidence_paths) - observed_path_count
    unresolved_edge_count = sum(
        edge.target_status == IndustryGraphTargetStatus.UNRESOLVED for edge in edges
    )
    summary = IndustryGraphSummary(
        node_count=len(nodes),
        edge_count=len(edges),
        observed_path_count=observed_path_count,
        unresolved_path_count=unresolved_path_count,
        unresolved_edge_count=unresolved_edge_count,
        excluded_object_count=len(current_by_id) - len(included_revisions),
    )
    if not nodes:
        explanation = (
            "No active objects exist for the configured topic in the current canonical State; "
            "the graph is empty."
        )
        status = "empty"
    else:
        explanation = (
            f"Graph contains {summary.node_count} active nodes and {summary.edge_count} explicit "
            f"edges; {summary.observed_path_count} evidence paths are observed and "
            f"{summary.unresolved_path_count} are unresolved."
        )
        status = "ok"

    return IndustryGraphResult(
        status=status,
        topic_id=topic_id,
        state_version=state_version,
        nodes=nodes,
        edges=edges,
        evidence_paths=evidence_paths,
        summary=summary,
        explanation=explanation,
    )


def build_industry_graph(workspace_path: Path) -> IndustryGraphResult:
    """Read current workspace State and build the graph without mutation."""
    workspace_config = load_workspace_config(workspace_path)
    authority = StateAuthority(workspace_path)
    try:
        state = authority.get_current_state()
        state_version = authority.get_current_state_version()
        return generate_industry_graph(
            state,
            topic_id=workspace_config.topic_id,
            state_version=state_version,
            read_links=authority.get_links_for_revision,
        )
    finally:
        authority.close()
