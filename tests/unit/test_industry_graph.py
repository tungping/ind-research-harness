"""Tests for the deterministic, read-only industry graph view."""

from __future__ import annotations

from irh.application.industry_graph import generate_industry_graph
from irh.contracts.canonical import (
    CanonicalLink,
    CanonicalRevision,
    ClaimPayload,
    ClaimType,
    EvidencePayload,
    LinkRelation,
    ObjectKind,
    ObservationPayload,
    SnapshotPayload,
    SourcePayload,
    ThesisPayload,
    ValidityStatus,
)
from irh.contracts.industry_graph import (
    IndustryGraphPathStatus,
    IndustryGraphTargetStatus,
    IndustryGraphUnresolvedReason,
)

TOPIC = "semiconductors-chips-memory"


def _chain_fixture() -> tuple[list[CanonicalRevision], dict[tuple[str, int], list[CanonicalLink]]]:
    source = CanonicalRevision(
        object_id="source-graph",
        revision=1,
        kind=ObjectKind.SOURCE,
        topic_id=TOPIC,
        payload=SourcePayload(
            canonical_locator="https://example.com/filing",
            publisher="Example Semiconductor",
            source_type="filing",
            identity_key="example-filing-2026",
        ).model_dump(),
    )
    snapshot = CanonicalRevision(
        object_id="snapshot-graph",
        revision=1,
        kind=ObjectKind.SOURCE_SNAPSHOT,
        topic_id=TOPIC,
        payload=SnapshotPayload(
            source_id=source.object_id,
            raw_artifact_hash="raw-graph",
            normalized_artifact_hash="normalized-graph",
            published_at={
                "raw_text": "2026-09-21",
                "normalized_value": "2026-09-21",
                "precision": "day",
            },
            provenance="fixture",
            synthetic=True,
        ).model_dump(),
    )
    observation = CanonicalRevision(
        object_id="observation-graph",
        revision=1,
        kind=ObjectKind.OBSERVATION,
        topic_id=TOPIC,
        payload=ObservationPayload(
            snapshot_id=snapshot.object_id,
            locator="filing#capacity",
            text_hash="text-graph",
            raw_text="Capacity expansion was announced.",
        ).model_dump(),
    )
    evidence = CanonicalRevision(
        object_id="evidence-graph",
        revision=1,
        kind=ObjectKind.EVIDENCE,
        topic_id=TOPIC,
        payload=EvidencePayload(
            snapshot_id=snapshot.object_id,
            locator="filing#capacity",
            extracted_text="Capacity expansion was announced for the next node.",
        ).model_dump(),
    )
    claim = CanonicalRevision(
        object_id="claim-graph",
        revision=1,
        kind=ObjectKind.CLAIM,
        topic_id=TOPIC,
        payload=ClaimPayload(
            claim_type=ClaimType.FACT,
            subject="Example capacity",
            statement="Example capacity expansion was announced.",
        ).model_dump(),
    )
    thesis = CanonicalRevision(
        object_id="thesis-graph",
        revision=1,
        kind=ObjectKind.THESIS,
        topic_id=TOPIC,
        payload=ThesisPayload(
            statement="Capacity expansion supports the memory supply thesis.",
            hypothesis="The announced expansion improves future supply.",
        ).model_dump(),
    )
    links = {
        (snapshot.object_id, snapshot.revision): [
            CanonicalLink(
                owner_id=snapshot.object_id,
                owner_revision=snapshot.revision,
                target_id=source.object_id,
                target_revision=source.revision,
                relation=LinkRelation.DEPENDS_ON,
                rationale="Snapshot is from this source.",
            )
        ],
        (observation.object_id, observation.revision): [
            CanonicalLink(
                owner_id=observation.object_id,
                owner_revision=observation.revision,
                target_id=snapshot.object_id,
                target_revision=snapshot.revision,
                relation=LinkRelation.DEPENDS_ON,
                rationale="Observation is located in the snapshot.",
            )
        ],
        (evidence.object_id, evidence.revision): [
            CanonicalLink(
                owner_id=evidence.object_id,
                owner_revision=evidence.revision,
                target_id=observation.object_id,
                target_revision=observation.revision,
                relation=LinkRelation.SUPPORTS,
                rationale="Observation supports extracted evidence.",
            )
        ],
        (claim.object_id, claim.revision): [
            CanonicalLink(
                owner_id=claim.object_id,
                owner_revision=claim.revision,
                target_id=evidence.object_id,
                target_revision=evidence.revision,
                relation=LinkRelation.SUPPORTS,
                rationale="Evidence supports the claim.",
                qa_record_id="qa-graph-claim",
            )
        ],
        (thesis.object_id, thesis.revision): [
            CanonicalLink(
                owner_id=thesis.object_id,
                owner_revision=thesis.revision,
                target_id=claim.object_id,
                target_revision=claim.revision,
                relation=LinkRelation.SUPPORTS,
                rationale="Claim supports the thesis.",
            )
        ],
    }
    return [source, snapshot, observation, evidence, claim, thesis], links


def test_industry_graph_preserves_explicit_chain_and_evidence_paths() -> None:
    state, links = _chain_fixture()

    result = generate_industry_graph(
        state,
        topic_id=TOPIC,
        state_version=9,
        read_links=lambda object_id, revision: links.get((object_id, revision), []),
    )
    repeated = generate_industry_graph(
        state,
        topic_id=TOPIC,
        state_version=9,
        read_links=lambda object_id, revision: links.get((object_id, revision), []),
    )

    assert result.status == "ok"
    assert result.topic_id == TOPIC
    assert result.state_version == 9
    assert {node.object_id for node in result.nodes} == {item.object_id for item in state}
    assert len(result.edges) == 5
    assert all(edge.target_status == IndustryGraphTargetStatus.PRESENT for edge in result.edges)
    claim_edge = next(edge for edge in result.edges if edge.owner_id == "claim-graph")
    assert claim_edge.qa_record_id == "qa-graph-claim"
    assert claim_edge.relation == LinkRelation.SUPPORTS

    source_path = next(
        path for path in result.evidence_paths if path.terminal_object_id == "source-graph"
    )
    assert source_path.status == IndustryGraphPathStatus.OBSERVED
    assert [node.object_id for node in source_path.nodes] == [
        "thesis-graph",
        "claim-graph",
        "evidence-graph",
        "observation-graph",
        "snapshot-graph",
        "source-graph",
    ]
    assert [(edge.owner_id, edge.target_id, edge.relation.value) for edge in source_path.edges] == [
        ("thesis-graph", "claim-graph", "supports"),
        ("claim-graph", "evidence-graph", "supports"),
        ("evidence-graph", "observation-graph", "supports"),
        ("observation-graph", "snapshot-graph", "depends_on"),
        ("snapshot-graph", "source-graph", "depends_on"),
    ]
    assert result.model_dump(mode="json") == repeated.model_dump(mode="json")


def test_industry_graph_marks_dangling_and_stale_targets_unresolved() -> None:
    claim = CanonicalRevision(
        object_id="claim-unresolved",
        revision=1,
        kind=ObjectKind.CLAIM,
        topic_id=TOPIC,
        payload=ClaimPayload(
            claim_type=ClaimType.FACT,
            subject="Unresolved subject",
            statement="Unresolved statement.",
        ).model_dump(),
    )
    stale_evidence = CanonicalRevision(
        object_id="evidence-stale",
        revision=2,
        kind=ObjectKind.EVIDENCE,
        topic_id=TOPIC,
        payload=EvidencePayload(
            snapshot_id="snapshot-missing",
            locator="filing#stale",
            extracted_text="Current evidence revision.",
        ).model_dump(),
    )
    links = {
        (claim.object_id, claim.revision): [
            CanonicalLink(
                owner_id=claim.object_id,
                owner_revision=claim.revision,
                target_id="evidence-missing",
                target_revision=1,
                relation=LinkRelation.SUPPORTS,
                rationale="Dangling evidence.",
            ),
            CanonicalLink(
                owner_id=claim.object_id,
                owner_revision=claim.revision,
                target_id=stale_evidence.object_id,
                target_revision=1,
                relation=LinkRelation.SUPPORTS,
                rationale="Stale evidence revision.",
            ),
        ]
    }

    result = generate_industry_graph(
        [claim, stale_evidence],
        topic_id=TOPIC,
        state_version=3,
        read_links=lambda object_id, revision: links.get((object_id, revision), []),
    )

    assert len(result.edges) == 2
    assert {edge.target_status for edge in result.edges} == {IndustryGraphTargetStatus.UNRESOLVED}
    assert {edge.unresolved_reason for edge in result.edges} == {
        IndustryGraphUnresolvedReason.MISSING_OBJECT,
        IndustryGraphUnresolvedReason.STALE_REVISION,
    }
    assert result.summary.unresolved_edge_count == 2
    assert all(path.status == IndustryGraphPathStatus.UNRESOLVED for path in result.evidence_paths)
    assert all(path.terminal_object_id is None for path in result.evidence_paths)


def test_industry_graph_reports_cycles_without_reclassifying_edges() -> None:
    claim = CanonicalRevision(
        object_id="claim-cycle",
        revision=1,
        kind=ObjectKind.CLAIM,
        topic_id=TOPIC,
        payload=ClaimPayload(
            claim_type=ClaimType.INTERPRETATION,
            subject="Cycle subject",
            statement="Cycle claim.",
        ).model_dump(),
    )
    thesis = CanonicalRevision(
        object_id="thesis-cycle",
        revision=1,
        kind=ObjectKind.THESIS,
        topic_id=TOPIC,
        payload=ThesisPayload(
            statement="Cycle thesis.",
            hypothesis="Cycle hypothesis.",
        ).model_dump(),
    )
    links = {
        (claim.object_id, claim.revision): [
            CanonicalLink(
                owner_id=claim.object_id,
                owner_revision=claim.revision,
                target_id=thesis.object_id,
                target_revision=thesis.revision,
                relation=LinkRelation.DEPENDS_ON,
                rationale="Claim depends on thesis.",
            )
        ],
        (thesis.object_id, thesis.revision): [
            CanonicalLink(
                owner_id=thesis.object_id,
                owner_revision=thesis.revision,
                target_id=claim.object_id,
                target_revision=claim.revision,
                relation=LinkRelation.DEPENDS_ON,
                rationale="Thesis depends on claim.",
            )
        ],
    }

    result = generate_industry_graph(
        [claim, thesis],
        topic_id=TOPIC,
        state_version=5,
        read_links=lambda object_id, revision: links.get((object_id, revision), []),
    )
    repeated = generate_industry_graph(
        [claim, thesis],
        topic_id=TOPIC,
        state_version=5,
        read_links=lambda object_id, revision: links.get((object_id, revision), []),
    )

    assert len(result.nodes) == 2
    assert len(result.edges) == 2
    assert all(edge.target_status == IndustryGraphTargetStatus.PRESENT for edge in result.edges)
    assert result.summary.observed_path_count == 0
    assert result.summary.unresolved_path_count == 2
    assert {path.unresolved_reason for path in result.evidence_paths} == {
        IndustryGraphUnresolvedReason.CYCLE_DETECTED
    }
    assert all(path.terminal_object_id is None for path in result.evidence_paths)
    assert all(len(path.edges) == 2 for path in result.evidence_paths)
    assert result.model_dump(mode="json") == repeated.model_dump(mode="json")


def test_industry_graph_excludes_inactive_and_cross_topic_objects() -> None:
    state, links = _chain_fixture()
    state[0] = state[0].model_copy(update={"validity": ValidityStatus.RETRACTED})
    state.append(state[1].model_copy(update={"object_id": "snapshot-other", "topic_id": "other"}))

    result = generate_industry_graph(
        state,
        topic_id=TOPIC,
        state_version=4,
        read_links=lambda object_id, revision: links.get((object_id, revision), []),
    )

    assert "source-graph" not in {node.object_id for node in result.nodes}
    assert "snapshot-other" not in {node.object_id for node in result.nodes}
    assert result.summary.excluded_object_count == 2


def test_industry_graph_empty_state_is_explainable() -> None:
    result = generate_industry_graph(
        [],
        topic_id=TOPIC,
        state_version=0,
        read_links=lambda _object_id, _revision: [],
    )

    assert result.status == "empty"
    assert result.nodes == []
    assert result.edges == []
    assert result.evidence_paths == []
    assert result.explanation
    assert result.model_json_schema()["additionalProperties"] is False
