"""Context Slice builder with relationship-first priority and omission tracking."""

from __future__ import annotations

import json
from contextlib import nullcontext
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from irh.application.state_authority import StateAuthority
from irh.application.workspace import load_workspace_config
from irh.contracts.canonical import (
    CanonicalRevision,
    ConfidenceLevel,
    LinkRelation,
    ObjectKind,
    ValidityStatus,
)
from irh.contracts.context import ContextSlice
from irh.infrastructure.persistence.models import (
    CanonicalLinkModel,
    CanonicalRevisionModel,
    CommitModel,
    WorkspaceMetaModel,
)


def build_context_slice(
    workspace_path: Path,
    topic_id: str | None = None,
    max_items: int = 50,
    *,
    as_of_version: int | None = None,
    session: Session | None = None,
) -> ContextSlice:
    """Build relationship-first context slice prioritizing theses, counter-evidence, and questions."""
    ws_config = load_workspace_config(workspace_path)
    effective_topic = topic_id or ws_config.topic_id

    auth = StateAuthority(workspace_path) if session is None else None
    try:
        scope = auth.session_factory() if auth is not None else nullcontext(session)
        with scope as read_session:
            assert read_session is not None
            meta = read_session.get(WorkspaceMetaModel, ws_config.workspace_id)
            if meta is None:
                raise ValueError("Workspace state not initialized")
            base = meta.state_version if as_of_version is None else as_of_version
            if base < 0 or base > meta.state_version:
                raise ValueError("Context base is outside available State history")
            rows = read_session.scalars(
                select(CanonicalRevisionModel)
                .join(CommitModel, CanonicalRevisionModel.commit_id == CommitModel.commit_id)
                .where(CommitModel.state_version <= base)
                .order_by(CanonicalRevisionModel.object_id, CanonicalRevisionModel.revision.desc())
            ).all()
            seen: set[str] = set()
            all_revs = []
            contradictory_ids: set[str] = set()
            for row in rows:
                if row.object_id in seen:
                    continue
                seen.add(row.object_id)
                all_revs.append(
                    CanonicalRevision(
                        object_id=row.object_id,
                        revision=row.revision,
                        kind=ObjectKind(row.kind),
                        topic_id=row.topic_id,
                        validity=ValidityStatus(row.validity),
                        confidence=ConfidenceLevel(row.confidence),
                        superseded_by=row.superseded_by,
                        retraction_reason=row.retraction_reason,
                        payload=json.loads(row.payload_json),
                        search_text=row.search_text,
                    )
                )
                if (
                    row.topic_id == effective_topic
                    and row.kind == ObjectKind.THESIS.value
                    and row.validity == ValidityStatus.ACTIVE.value
                ):
                    links = read_session.scalars(
                        select(CanonicalLinkModel).where(
                            CanonicalLinkModel.owner_id == row.object_id,
                            CanonicalLinkModel.owner_revision == row.revision,
                            CanonicalLinkModel.relation == LinkRelation.CONTRADICTS.value,
                        )
                    )
                    for link in links:
                        contradictory_ids.update((link.target_id, link.owner_id))
    finally:
        if auth is not None:
            auth.close()

    # Filter by topic
    topic_revs = [r for r in all_revs if r.topic_id == effective_topic]

    theses = [
        r for r in topic_revs if r.kind == ObjectKind.THESIS and r.validity == ValidityStatus.ACTIVE
    ]
    claims = [r for r in topic_revs if r.kind == ObjectKind.CLAIM]
    evidence = [r for r in topic_revs if r.kind == ObjectKind.EVIDENCE]
    questions = [
        r
        for r in topic_revs
        if r.kind == ObjectKind.QUESTION and r.validity == ValidityStatus.ACTIVE
    ]

    falsifiers: set[str] = set()
    competing: set[str] = set()
    for t in theses:
        falsifiers.update(t.payload.get("falsifiers", []))
        competing.update(t.payload.get("competing_hypotheses", []))

    # Identify counter-evidence and contradictory links
    contradictory_claim_ids: set[str] = set(falsifiers) | contradictory_ids

    def is_counter_claim(c: CanonicalRevision) -> bool:
        return (
            c.object_id in contradictory_claim_ids
            or c.validity == ValidityStatus.NEEDS_REVIEW
            or bool(c.payload.get("is_counter_evidence"))
            or bool(c.payload.get("counter_evidence"))
        )

    counter_claims = [c for c in claims if is_counter_claim(c)]
    neutral_claims = [c for c in claims if not is_counter_claim(c)]

    omissions: list[str] = []

    total_count = len(theses) + len(claims) + len(evidence) + len(questions)
    if total_count > max_items:
        # Guarantee theses, questions, and counter-evidence first
        budget_remaining = max_items - len(theses) - len(questions) - len(counter_claims)
        if budget_remaining < 0:
            budget_remaining = 0

        kept_neutral_claims = neutral_claims[: budget_remaining // 2]
        omitted_neutral_claims = neutral_claims[budget_remaining // 2 :]
        for oc in omitted_neutral_claims:
            omissions.append(
                f"Claim {oc.object_id} (Rev {oc.revision}) omitted due to context window limit"
            )

        ev_budget = budget_remaining - len(kept_neutral_claims)
        kept_evidence = evidence[:ev_budget]
        omitted_evidence = evidence[ev_budget:]
        for oe in omitted_evidence:
            omissions.append(
                f"Evidence {oe.object_id} (Rev {oe.revision}) omitted due to context window limit"
            )

        claims = counter_claims + kept_neutral_claims
        evidence = kept_evidence

    summary_parts = [
        f"Context for topic '{effective_topic}'",
        f"Active Theses: {len(theses)}",
        f"Claims: {len(claims)}",
        f"Evidence items: {len(evidence)}",
        f"Unresolved Questions: {len(questions)}",
    ]
    if falsifiers:
        summary_parts.append(f"Falsifiers identified: {len(falsifiers)}")
    if omissions:
        summary_parts.append(f"Omitted items: {len(omissions)}")

    return ContextSlice(
        topic_id=effective_topic,
        base_state_version=base,
        theses=theses,
        claims=claims,
        evidence=evidence,
        questions=questions,
        falsifiers=sorted(falsifiers),
        competing_hypotheses=sorted(competing),
        omissions=omissions,
        summary="; ".join(summary_parts),
    )
