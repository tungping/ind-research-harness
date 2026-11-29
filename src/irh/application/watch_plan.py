"""Compile F1 watch queries into a deterministic research work plan."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

from irh.application.watch_queries import build_watch_queries
from irh.contracts.watch import (
    WatchPlanResult,
    WatchQuery,
    WatchQueryReason,
    WatchQueryResult,
    WatchResearchMode,
    WatchWorkItem,
)


@dataclass(frozen=True)
class _Playbook:
    """Static, user-visible instructions for one F2 research mode."""

    research_mode: WatchResearchMode
    verification_steps: tuple[str, ...]
    completion_evidence: tuple[str, ...]


_PLAYBOOKS: dict[WatchQueryReason, _Playbook] = {
    WatchQueryReason.UNRESOLVED_QUESTION: _Playbook(
        research_mode=WatchResearchMode.FACT_VERIFICATION,
        verification_steps=(
            "Identify the subject, time window, metric, and scope in the question.",
            "Check a primary source and preserve its exact locator and quotation.",
            "Compare the source definition and date with the question's resolution criteria.",
            "Record whether the question is answered, remains open, or is contradicted.",
        ),
        completion_evidence=(
            "A dated primary-source locator and exact supporting quotation.",
            "A determination against the question's resolution criteria.",
            "A record of remaining uncertainty or contradictory evidence.",
        ),
    ),
    WatchQueryReason.EVIDENCE_GAP: _Playbook(
        research_mode=WatchResearchMode.EVIDENCE_COMPLETION,
        verification_steps=(
            "State the missing evidence and its required subject, period, scope, or units.",
            "Prioritize a first-party source that directly covers the missing fact.",
            "Verify the source definition, publication date, scope, and exact value or statement.",
            "Record whether the gap is closed or remains unresolved with an explicit reason.",
        ),
        completion_evidence=(
            "A primary-source citation for the previously missing fact.",
            "An exact quotation with subject, time, scope, and units where applicable.",
            "A closed-gap decision or a documented unresolved-gap disposition.",
        ),
    ),
    WatchQueryReason.THESIS_FALSIFIER: _Playbook(
        research_mode=WatchResearchMode.FALSIFIER_SEARCH,
        verification_steps=(
            "Translate the falsifier into observable search criteria without weakening it.",
            "Search for primary or independent material that could weaken or disprove the Thesis.",
            "Check publication time, subject, scope, and the counter-evidence relationship.",
            "Record positive, negative, and inconclusive findings with their locators.",
        ),
        completion_evidence=(
            "A bounded search record and the candidate sources reviewed.",
            "Exact counter-evidence quotations or a documented no-material-falsifier result.",
            "An impact assessment for the Thesis with supporting citations.",
        ),
    ),
    WatchQueryReason.KEY_DEPENDENCY: _Playbook(
        research_mode=WatchResearchMode.DEPENDENCY_REVIEW,
        verification_steps=(
            "Verify the dependency object's current validity and revision against the Thesis link.",
            "Check whether the dependency changed, was retracted, or was superseded.",
            "Reassess whether the dependency still supports the Thesis's stated scope.",
            "Record the linked object, revision, evidence, and impact assessment.",
        ),
        completion_evidence=(
            "The owner and target object IDs and revisions that were checked.",
            "A validity, retraction, and supersession check for the dependency.",
            "An impact assessment with source locators and exact supporting text.",
        ),
    ),
}


def _work_item_id(query: WatchQuery, playbook: _Playbook) -> str:
    """Build a stable ID from the complete deterministic input identity."""
    identity = {
        "query": query.query,
        "reason": query.reason.value,
        "source_object_type": query.source_object_type.value,
        "source_object_id": query.source_object_id,
        "priority": query.priority,
        "sort_key": query.sort_key,
        "research_mode": playbook.research_mode.value,
    }
    encoded = json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:24]
    return f"watch-item-{digest}"


def compile_watch_plan(watch_queries: WatchQueryResult) -> WatchPlanResult:
    """Compile an existing F1 result without reading or mutating canonical State."""
    work_items: list[WatchWorkItem] = []
    for query in sorted(watch_queries.queries, key=lambda item: item.sort_key):
        playbook = _PLAYBOOKS[query.reason]
        work_items.append(
            WatchWorkItem(
                work_item_id=_work_item_id(query, playbook),
                query=query.query,
                reason=query.reason,
                source_object_type=query.source_object_type,
                source_object_id=query.source_object_id,
                priority=query.priority,
                sort_key=query.sort_key,
                research_mode=playbook.research_mode,
                verification_steps=list(playbook.verification_steps),
                completion_evidence=list(playbook.completion_evidence),
            )
        )

    if not work_items:
        return WatchPlanResult(
            status="empty",
            topic_id=watch_queries.topic_id,
            state_version=watch_queries.state_version,
            work_items=[],
            explanation=(
                "No F1 watch queries exist in the current canonical State, so there is no "
                "research work to plan."
            ),
        )

    return WatchPlanResult(
        status="ok",
        topic_id=watch_queries.topic_id,
        state_version=watch_queries.state_version,
        work_items=work_items,
        explanation=(
            "Compiled a deterministic research work plan from the current F1 watch queries; "
            "each item names its source, playbook, verification steps, and completion evidence."
        ),
    )


def build_watch_plan(workspace_path: Path) -> WatchPlanResult:
    """Read current State through the F1 generator and compile its work plan."""
    return compile_watch_plan(build_watch_queries(workspace_path))


_SECOND_HOP_REASONS: frozenset[WatchQueryReason] = frozenset(
    {
        WatchQueryReason.EVIDENCE_GAP,
        WatchQueryReason.THESIS_FALSIFIER,
    }
)


def select_second_hop_work_items(
    watch_plan: WatchPlanResult,
    *,
    max_items: int = 2,
) -> list[WatchWorkItem]:
    """Select the top-priority EVIDENCE_GAP and THESIS_FALSIFIER items for 2nd-hop retrieval."""
    if max_items <= 0 or not watch_plan.work_items:
        return []
    eligible = [item for item in watch_plan.work_items if item.reason in _SECOND_HOP_REASONS]
    eligible.sort(key=lambda item: (item.priority, item.sort_key))
    return eligible[:max_items]


def build_second_hop_work_items(
    workspace_path: Path,
    *,
    max_items: int = 2,
) -> list[WatchWorkItem]:
    """Build the current F2 watch plan and return top-priority 2nd-hop work items."""
    return select_second_hop_work_items(
        build_watch_plan(workspace_path),
        max_items=max_items,
    )
