"""Generate deterministic watch queries from the current canonical State."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from pathlib import Path

from irh.application.state_authority import StateAuthority
from irh.application.workspace import load_workspace_config
from irh.contracts.canonical import (
    CanonicalLink,
    CanonicalRevision,
    LinkRelation,
    ObjectKind,
    ValidityStatus,
)
from irh.contracts.watch import WatchQuery, WatchQueryReason, WatchQueryResult

LinkReader = Callable[[str, int], Sequence[CanonicalLink]]

_PRIORITY: dict[WatchQueryReason, int] = {
    WatchQueryReason.UNRESOLVED_QUESTION: 10,
    WatchQueryReason.EVIDENCE_GAP: 20,
    WatchQueryReason.THESIS_FALSIFIER: 30,
    WatchQueryReason.KEY_DEPENDENCY: 40,
}


def _clean_text(value: object) -> str:
    """Return deterministic single-space text, or an empty string for non-text values."""
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())


def _payload_text(revision: CanonicalRevision) -> str:
    """Select the first meaningful text field from a typed canonical payload."""
    for field_name in (
        "statement",
        "question_text",
        "hypothesis",
        "extracted_text",
        "raw_text",
        "required_evidence",
        "canonical_locator",
        "locator",
        "subject",
        "publisher",
        "identity_key",
    ):
        text = _clean_text(revision.payload.get(field_name))
        if text:
            return text
    return ""


def _sort_key(
    priority: int,
    source_object_type: ObjectKind,
    source_object_id: str,
    reason: WatchQueryReason,
    query: str,
) -> str:
    """Build the explicit stable ordering basis exposed in the result."""
    return f"{priority:02d}|{source_object_type.value}|{source_object_id}|{reason.value}|{query}"


def _make_query(
    *,
    query: object,
    reason: WatchQueryReason,
    source: CanonicalRevision,
) -> WatchQuery | None:
    cleaned_query = _clean_text(query)
    if not cleaned_query:
        return None
    priority = _PRIORITY[reason]
    return WatchQuery(
        query=cleaned_query,
        reason=reason,
        source_object_type=source.kind,
        source_object_id=source.object_id,
        priority=priority,
        sort_key=_sort_key(priority, source.kind, source.object_id, reason, cleaned_query),
    )


def _active_topic_objects(
    state: Iterable[CanonicalRevision], topic_id: str
) -> list[CanonicalRevision]:
    return [
        revision
        for revision in state
        if revision.topic_id == topic_id and revision.validity == ValidityStatus.ACTIVE
    ]


def generate_watch_queries(
    state: Sequence[CanonicalRevision],
    *,
    topic_id: str,
    state_version: int,
    read_links: LinkReader,
) -> WatchQueryResult:
    """Generate stable watch queries using only canonical State and explicit links."""
    active_objects = _active_topic_objects(state, topic_id)
    by_id = {revision.object_id: revision for revision in active_objects}
    generated: list[WatchQuery] = []

    for revision in active_objects:
        if revision.kind == ObjectKind.QUESTION:
            question_text = _clean_text(revision.payload.get("question_text"))
            question_query = _make_query(
                query=question_text,
                reason=WatchQueryReason.UNRESOLVED_QUESTION,
                source=revision,
            )
            if question_query is not None:
                generated.append(question_query)

            evidence_gap = _make_query(
                query=revision.payload.get("required_evidence"),
                reason=WatchQueryReason.EVIDENCE_GAP,
                source=revision,
            )
            if evidence_gap is not None:
                generated.append(evidence_gap)

        if revision.kind != ObjectKind.THESIS:
            continue

        for falsifier in revision.payload.get("falsifiers", []):
            falsifier_query = _make_query(
                query=falsifier,
                reason=WatchQueryReason.THESIS_FALSIFIER,
                source=revision,
            )
            if falsifier_query is not None:
                generated.append(falsifier_query)

        links = sorted(
            read_links(revision.object_id, revision.revision),
            key=lambda link: (
                link.relation.value,
                link.target_id,
                link.target_revision,
                _clean_text(link.rationale),
            ),
        )
        for link in links:
            if link.relation != LinkRelation.DEPENDS_ON:
                continue
            target = by_id.get(link.target_id)
            if target is None or target.revision != link.target_revision:
                continue
            dependency_text = _payload_text(target) or _clean_text(link.rationale)
            dependency_query = _make_query(
                query=dependency_text,
                reason=WatchQueryReason.KEY_DEPENDENCY,
                source=revision,
            )
            if dependency_query is not None:
                generated.append(dependency_query)

    unique: dict[tuple[str, str, str, str], WatchQuery] = {}
    for item in generated:
        key = (
            item.reason.value,
            item.source_object_type.value,
            item.source_object_id,
            item.query,
        )
        unique.setdefault(key, item)

    queries = sorted(unique.values(), key=lambda item: item.sort_key)
    if queries:
        return WatchQueryResult(
            status="ok",
            topic_id=topic_id,
            state_version=state_version,
            queries=queries,
            explanation=(
                "Generated deterministic watch queries from active Questions, explicit evidence "
                "gaps, Thesis falsifiers, and Thesis dependencies in canonical State."
            ),
        )

    return WatchQueryResult(
        status="empty",
        topic_id=topic_id,
        state_version=state_version,
        queries=[],
        explanation=(
            "No active Question, explicit evidence gap, Thesis falsifier, or Thesis dependency "
            "exists in the current canonical State."
        ),
    )


def build_watch_queries(workspace_path: Path) -> WatchQueryResult:
    """Read an existing workspace and generate its current watch query result."""
    workspace_config = load_workspace_config(workspace_path)
    authority = StateAuthority(workspace_path)
    try:
        state = authority.get_current_state()
        state_version = authority.get_current_state_version()
        return generate_watch_queries(
            state,
            topic_id=workspace_config.topic_id,
            state_version=state_version,
            read_links=authority.get_links_for_revision,
        )
    finally:
        authority.close()
