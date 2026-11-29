"""Tests for deterministic state-driven watch query generation."""

from __future__ import annotations

from irh.application.watch_queries import generate_watch_queries
from irh.contracts.canonical import (
    CanonicalLink,
    CanonicalRevision,
    ClaimPayload,
    ClaimType,
    LinkRelation,
    ObjectKind,
    QuestionPayload,
    ThesisPayload,
    ValidityStatus,
)

TOPIC = "semiconductors-chips-memory"


def test_watch_queries_cover_question_gap_falsifier_and_dependency() -> None:
    question = CanonicalRevision(
        object_id="question-watch-1",
        revision=1,
        kind=ObjectKind.QUESTION,
        topic_id=TOPIC,
        payload=QuestionPayload(
            question_text="Will HBM3e yield reach 85% by Q3?",
            required_evidence="Monthly foundry yield report",
            resolution_criteria="Yield is at least 85%",
            trigger_condition="Quarterly earnings release",
        ).model_dump(),
    )
    dependency = CanonicalRevision(
        object_id="claim-watch-1",
        revision=1,
        kind=ObjectKind.CLAIM,
        topic_id=TOPIC,
        payload=ClaimPayload(
            claim_type=ClaimType.FACT,
            subject="HBM3e capacity",
            statement="HBM3e packaging capacity expands in the second half.",
        ).model_dump(),
    )
    thesis = CanonicalRevision(
        object_id="thesis-watch-1",
        revision=1,
        kind=ObjectKind.THESIS,
        topic_id=TOPIC,
        payload=ThesisPayload(
            statement="HBM allocation remains constrained.",
            hypothesis="Accelerator demand continues to outpace packaging capacity.",
            falsifiers=["HBM contract prices fall for two consecutive quarters."],
        ).model_dump(),
    )
    dependency_link = CanonicalLink(
        owner_id=thesis.object_id,
        owner_revision=thesis.revision,
        target_id=dependency.object_id,
        target_revision=dependency.revision,
        relation=LinkRelation.DEPENDS_ON,
        rationale="Capacity expansion is a key dependency for the thesis.",
    )
    links = {(thesis.object_id, thesis.revision): [dependency_link]}

    def read_links(object_id: str, revision: int) -> list[CanonicalLink]:
        return links.get((object_id, revision), [])

    state = [thesis, question, dependency]
    result = generate_watch_queries(
        state,
        topic_id=TOPIC,
        state_version=7,
        read_links=read_links,
    )
    repeated = generate_watch_queries(
        state,
        topic_id=TOPIC,
        state_version=7,
        read_links=read_links,
    )

    assert result.status == "ok"
    assert len(result.queries) == 4
    assert {item.reason.value for item in result.queries} == {
        "unresolved_question",
        "evidence_gap",
        "thesis_falsifier",
        "key_dependency",
    }
    assert {item.source_object_id for item in result.queries} == {
        question.object_id,
        thesis.object_id,
    }
    assert [item.sort_key for item in result.queries] == sorted(
        item.sort_key for item in result.queries
    )
    assert result.model_dump(mode="json") == repeated.model_dump(mode="json")


def test_watch_queries_ignore_inactive_and_out_of_topic_objects() -> None:
    retracted_question = CanonicalRevision(
        object_id="question-retracted",
        revision=1,
        kind=ObjectKind.QUESTION,
        topic_id=TOPIC,
        validity=ValidityStatus.RETRACTED,
        payload=QuestionPayload(
            question_text="Should not be watched",
            required_evidence="Retracted evidence",
            resolution_criteria="Never",
            trigger_condition="Never",
        ).model_dump(),
    )
    other_topic_thesis = CanonicalRevision(
        object_id="thesis-other-topic",
        revision=1,
        kind=ObjectKind.THESIS,
        topic_id="other-topic",
        payload=ThesisPayload(
            statement="Other topic",
            hypothesis="Other topic hypothesis",
            falsifiers=["Other topic falsifier"],
        ).model_dump(),
    )

    result = generate_watch_queries(
        [retracted_question, other_topic_thesis],
        topic_id=TOPIC,
        state_version=2,
        read_links=lambda _object_id, _revision: [],
    )

    assert result.status == "empty"
    assert result.queries == []
    assert result.explanation
