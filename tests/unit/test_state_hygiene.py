"""Tests for deterministic, read-only State hygiene findings."""

from __future__ import annotations

import pytest

from irh.application.industry_graph import generate_industry_graph
from irh.application.state_hygiene import compile_state_hygiene
from irh.contracts.canonical import (
    CanonicalLink,
    CanonicalRevision,
    ClaimPayload,
    ClaimType,
    ConfidenceLevel,
    EvidencePayload,
    LinkRelation,
    ObjectKind,
    QuestionPayload,
    ValidityStatus,
)
from irh.contracts.industry_graph import IndustryGraphPathStatus
from irh.contracts.state_hygiene import StateHygieneFindingType, StateHygieneResolution

TOPIC = "semiconductors-chips-memory"


def _claim(
    object_id: str,
    *,
    confidence: ConfidenceLevel = ConfidenceLevel.MEDIUM,
    validity: ValidityStatus = ValidityStatus.ACTIVE,
) -> CanonicalRevision:
    return CanonicalRevision(
        object_id=object_id,
        revision=1,
        kind=ObjectKind.CLAIM,
        topic_id=TOPIC,
        confidence=confidence,
        validity=validity,
        payload=ClaimPayload(
            claim_type=ClaimType.FACT,
            subject=object_id,
            statement=f"Statement for {object_id}.",
        ).model_dump(),
    )


def _evidence(object_id: str, revision: int = 1) -> CanonicalRevision:
    return CanonicalRevision(
        object_id=object_id,
        revision=revision,
        kind=ObjectKind.EVIDENCE,
        topic_id=TOPIC,
        payload=EvidencePayload(
            snapshot_id="snapshot-hygiene",
            locator=f"fixture#{object_id}",
            extracted_text=f"Evidence for {object_id}.",
        ).model_dump(),
    )


def _question(object_id: str) -> CanonicalRevision:
    return CanonicalRevision(
        object_id=object_id,
        revision=1,
        kind=ObjectKind.QUESTION,
        topic_id=TOPIC,
        payload=QuestionPayload(
            question_text=f"Question {object_id}?",
            required_evidence="A dated evidence locator.",
            resolution_criteria="The requested fact is resolved.",
            trigger_condition="Next industry release.",
        ).model_dump(),
    )


def _graph(
    state: list[CanonicalRevision],
    links: list[CanonicalLink],
) -> object:
    by_owner: dict[tuple[str, int], list[CanonicalLink]] = {}
    for link in links:
        by_owner.setdefault((link.owner_id, link.owner_revision), []).append(link)
    return generate_industry_graph(
        state,
        topic_id=TOPIC,
        state_version=7,
        read_links=lambda object_id, revision: by_owner.get((object_id, revision), []),
    )


def test_high_confidence_without_provenance_is_confirmed_absence() -> None:
    claim = _claim("claim-unbacked", confidence=ConfidenceLevel.HIGH)
    result = compile_state_hygiene(
        [claim],
        _graph([claim], []),
        topic_id=TOPIC,
        state_version=7,
    )

    finding = next(
        item
        for item in result.findings
        if item.finding_type == StateHygieneFindingType.UNSUPPORTED_HIGH_CONFIDENCE
    )
    assert finding.resolution == StateHygieneResolution.CONFIRMED_ABSENCE
    assert finding.object_id == claim.object_id
    assert finding.path_ids
    assert result.repair_proposals[0].source_bindings


def test_evidence_backed_high_confidence_object_is_not_reported() -> None:
    evidence = _evidence("evidence-backed")
    claim = _claim("claim-backed", confidence=ConfidenceLevel.HIGH)
    link = CanonicalLink(
        owner_id=claim.object_id,
        owner_revision=1,
        target_id=evidence.object_id,
        target_revision=1,
        relation=LinkRelation.SUPPORTS,
        rationale="Evidence supports the claim.",
    )
    result = compile_state_hygiene(
        [evidence, claim],
        _graph([evidence, claim], [link]),
        topic_id=TOPIC,
        state_version=7,
    )

    assert not any(
        item.finding_type == StateHygieneFindingType.UNSUPPORTED_HIGH_CONFIDENCE
        and item.object_id == claim.object_id
        for item in result.findings
    )
    assert any(
        path.status == IndustryGraphPathStatus.OBSERVED
        for path in _graph([evidence, claim], [link]).evidence_paths
    )


@pytest.mark.parametrize("relation", [LinkRelation.CONTRADICTS, LinkRelation.QUALIFIES])
def test_non_supporting_observed_path_does_not_clear_high_confidence_finding(
    relation: LinkRelation,
) -> None:
    evidence = _evidence(f"evidence-{relation.value}")
    claim = _claim(f"claim-{relation.value}", confidence=ConfidenceLevel.HIGH)
    link = CanonicalLink(
        owner_id=claim.object_id,
        owner_revision=1,
        target_id=evidence.object_id,
        target_revision=1,
        relation=relation,
        rationale=f"{relation.value} path is not support.",
    )
    result = compile_state_hygiene(
        [evidence, claim],
        _graph([evidence, claim], [link]),
        topic_id=TOPIC,
        state_version=7,
    )

    finding = next(
        item
        for item in result.findings
        if item.finding_type == StateHygieneFindingType.UNSUPPORTED_HIGH_CONFIDENCE
    )
    assert finding.object_id == claim.object_id
    assert finding.resolution == StateHygieneResolution.CONFIRMED_ABSENCE
    assert relation.value in " ".join(finding.observed_facts)


def test_supporting_and_contradicting_paths_keep_high_confidence_supported() -> None:
    evidence_support = _evidence("evidence-support")
    evidence_counter = _evidence("evidence-counter")
    claim = _claim("claim-support-and-counter", confidence=ConfidenceLevel.HIGH)
    links = [
        CanonicalLink(
            owner_id=claim.object_id,
            owner_revision=1,
            target_id=evidence_support.object_id,
            target_revision=1,
            relation=LinkRelation.SUPPORTS,
            rationale="Supporting evidence exists.",
        ),
        CanonicalLink(
            owner_id=claim.object_id,
            owner_revision=1,
            target_id=evidence_counter.object_id,
            target_revision=1,
            relation=LinkRelation.CONTRADICTS,
            rationale="Counter-evidence also exists.",
        ),
    ]
    result = compile_state_hygiene(
        [evidence_support, evidence_counter, claim],
        _graph([evidence_support, evidence_counter, claim], links),
        topic_id=TOPIC,
        state_version=7,
    )

    assert not any(
        item.finding_type == StateHygieneFindingType.UNSUPPORTED_HIGH_CONFIDENCE
        and item.object_id == claim.object_id
        for item in result.findings
    )


def test_unresolved_provenance_is_not_collapsed_into_confirmed_absence() -> None:
    claim = _claim("claim-missing-provenance", confidence=ConfidenceLevel.HIGH)
    link = CanonicalLink(
        owner_id=claim.object_id,
        owner_revision=1,
        target_id="evidence-missing",
        target_revision=1,
        relation=LinkRelation.SUPPORTS,
        rationale="Expected evidence was not found.",
    )
    result = compile_state_hygiene(
        [claim],
        _graph([claim], [link]),
        topic_id=TOPIC,
        state_version=7,
    )

    finding = next(
        item
        for item in result.findings
        if item.finding_type == StateHygieneFindingType.UNSUPPORTED_HIGH_CONFIDENCE
    )
    assert finding.resolution == StateHygieneResolution.UNRESOLVED
    assert any(
        item.finding_type == StateHygieneFindingType.INVALID_DEPENDENCY for item in result.findings
    )


def test_retracted_dependency_and_stale_revision_are_separate_findings() -> None:
    retracted_claim = _claim("claim-retracted", validity=ValidityStatus.RETRACTED)
    thesis = CanonicalRevision(
        object_id="thesis-retracted-dependency",
        revision=1,
        kind=ObjectKind.THESIS,
        topic_id=TOPIC,
        payload={
            "statement": "A thesis with an invalid dependency.",
            "hypothesis": "The dependency remains valid.",
            "competing_hypotheses": [],
            "falsifiers": [],
        },
    )
    retract_link = CanonicalLink(
        owner_id=thesis.object_id,
        owner_revision=1,
        target_id=retracted_claim.object_id,
        target_revision=1,
        relation=LinkRelation.SUPPORTS,
        rationale="This dependency was retracted.",
    )
    stale_evidence_v1 = _evidence("evidence-stale", revision=1)
    stale_evidence_v2 = stale_evidence_v1.model_copy(update={"revision": 2})
    stale_claim = _claim("claim-stale")
    stale_link = CanonicalLink(
        owner_id=stale_claim.object_id,
        owner_revision=1,
        target_id=stale_evidence_v1.object_id,
        target_revision=1,
        relation=LinkRelation.SUPPORTS,
        rationale="This link points to an old evidence revision.",
    )
    state = [
        retracted_claim,
        thesis,
        stale_evidence_v2,
        stale_claim,
    ]
    result = compile_state_hygiene(
        state,
        _graph(state, [retract_link, stale_link]),
        topic_id=TOPIC,
        state_version=7,
    )

    invalid = [
        item
        for item in result.findings
        if item.finding_type == StateHygieneFindingType.INVALID_DEPENDENCY
    ]
    inconsistent = [
        item
        for item in result.findings
        if item.finding_type == StateHygieneFindingType.RELATION_REVISION_INCONSISTENCY
    ]
    assert {item.related_object_id for item in invalid} == {
        retracted_claim.object_id,
        stale_evidence_v1.object_id,
    }
    assert len(inconsistent) == 1
    assert inconsistent[0].related_revision == 1
    assert "revision 2" in " ".join(inconsistent[0].observed_facts)


def test_orphan_object_and_stale_question_are_bounded_and_source_bound() -> None:
    orphan = _claim("claim-orphan")
    question = _question("question-stale")
    result = compile_state_hygiene(
        [orphan, question],
        _graph([orphan, question], []),
        topic_id=TOPIC,
        state_version=7,
    )

    orphan_finding = next(
        item
        for item in result.findings
        if item.finding_type == StateHygieneFindingType.ORPHAN_OBJECT
    )
    question_finding = next(
        item
        for item in result.findings
        if item.finding_type == StateHygieneFindingType.STALE_OPEN_QUESTION
    )
    assert orphan_finding.object_id == orphan.object_id
    assert question_finding.object_id == question.object_id
    assert result.summary.finding_count == result.summary.repair_proposal_count
    assert all(proposal.source_bindings for proposal in result.repair_proposals)
