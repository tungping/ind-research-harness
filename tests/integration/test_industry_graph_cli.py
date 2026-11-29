"""CLI integration coverage for the read-only industry graph view."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from irh.application.state_authority import StateAuthority
from irh.application.workspace import init_workspace
from irh.cli.main import app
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
)
from irh.contracts.diff import CreateRevisionOp, StateDiff
from irh.domain.common import ExitCode, WorkspaceMode

TOPIC = "semiconductors-chips-memory"


def _seed_graph_state(workspace: Path) -> None:
    source = CanonicalRevision(
        object_id="source-cli-graph",
        revision=1,
        kind=ObjectKind.SOURCE,
        topic_id=TOPIC,
        payload=SourcePayload(
            canonical_locator="https://example.com/filing",
            publisher="Example Semiconductor",
            source_type="filing",
            identity_key="example-cli-filing",
        ).model_dump(),
    )
    snapshot = CanonicalRevision(
        object_id="snapshot-cli-graph",
        revision=1,
        kind=ObjectKind.SOURCE_SNAPSHOT,
        topic_id=TOPIC,
        payload=SnapshotPayload(
            source_id=source.object_id,
            raw_artifact_hash="raw-cli-graph",
            normalized_artifact_hash="normalized-cli-graph",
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
        object_id="observation-cli-graph",
        revision=1,
        kind=ObjectKind.OBSERVATION,
        topic_id=TOPIC,
        payload=ObservationPayload(
            snapshot_id=snapshot.object_id,
            locator="filing#capacity",
            text_hash="text-cli-graph",
            raw_text="Capacity expansion was announced.",
        ).model_dump(),
    )
    evidence = CanonicalRevision(
        object_id="evidence-cli-graph",
        revision=1,
        kind=ObjectKind.EVIDENCE,
        topic_id=TOPIC,
        payload=EvidencePayload(
            snapshot_id=snapshot.object_id,
            locator="filing#capacity",
            extracted_text="Capacity expansion was announced.",
        ).model_dump(),
    )
    claim = CanonicalRevision(
        object_id="claim-cli-graph",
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
        object_id="thesis-cli-graph",
        revision=1,
        kind=ObjectKind.THESIS,
        topic_id=TOPIC,
        payload=ThesisPayload(
            statement="Capacity expansion supports the memory supply thesis.",
            hypothesis="The announced expansion improves future supply.",
        ).model_dump(),
    )

    def link(
        owner: CanonicalRevision, target: CanonicalRevision, relation: LinkRelation
    ) -> CanonicalLink:
        return CanonicalLink(
            owner_id=owner.object_id,
            owner_revision=owner.revision,
            target_id=target.object_id,
            target_revision=target.revision,
            relation=relation,
            rationale=f"{owner.object_id} explicitly links to {target.object_id}.",
        )

    authority = StateAuthority(workspace)
    authority.submit_diff(
        StateDiff(
            diff_id="diff-cli-graph",
            topic_id=TOPIC,
            base_state_version=0,
            policy_version="mvp-0.1-offline",
            idempotency_key="idemp-cli-graph",
            simulated=True,
            operations=[
                CreateRevisionOp(revision=source),
                CreateRevisionOp(
                    revision=snapshot, links=[link(snapshot, source, LinkRelation.DEPENDS_ON)]
                ),
                CreateRevisionOp(
                    revision=observation,
                    links=[link(observation, snapshot, LinkRelation.DEPENDS_ON)],
                ),
                CreateRevisionOp(
                    revision=evidence,
                    links=[link(evidence, observation, LinkRelation.SUPPORTS)],
                ),
                CreateRevisionOp(
                    revision=claim,
                    links=[link(claim, evidence, LinkRelation.SUPPORTS)],
                ),
                CreateRevisionOp(
                    revision=thesis,
                    links=[link(thesis, claim, LinkRelation.SUPPORTS)],
                ),
            ],
        )
    )
    authority.close()


def test_cli_industry_graph_is_stable_read_only_and_traceable(temp_dir: Path) -> None:
    workspace = temp_dir / "industry-graph-workspace"
    init_workspace(workspace, mode=WorkspaceMode.FIXTURE, topic_id=TOPIC)
    _seed_graph_state(workspace)

    authority = StateAuthority(workspace)
    before_version = authority.get_current_state_version()
    authority.close()

    runner = CliRunner()
    first = runner.invoke(app, ["-w", str(workspace), "state", "industry-graph", "--json"])
    second = runner.invoke(app, ["-w", str(workspace), "state", "industry-graph", "--json"])

    authority = StateAuthority(workspace)
    after_version = authority.get_current_state_version()
    authority.close()

    assert first.exit_code == ExitCode.SUCCESS, first.output
    assert second.exit_code == ExitCode.SUCCESS, second.output
    assert first.output == second.output
    assert before_version == after_version == 1

    payload = json.loads(first.output)
    assert payload["status"] == "ok"
    assert payload["topic_id"] == TOPIC
    assert payload["state_version"] == 1
    assert len(payload["nodes"]) == 6
    assert len(payload["edges"]) == 5
    assert payload["summary"]["unresolved_edge_count"] == 0
    source_path = next(
        path
        for path in payload["evidence_paths"]
        if path["terminal_object_id"] == "source-cli-graph"
    )
    assert source_path["status"] == "observed"
    assert source_path["nodes"][0]["object_id"] == "thesis-cli-graph"
    assert source_path["nodes"][-1]["object_id"] == "source-cli-graph"
    assert [edge["relation"] for edge in source_path["edges"]] == [
        "supports",
        "supports",
        "supports",
        "depends_on",
        "depends_on",
    ]


def test_cli_industry_graph_empty_state_is_successful(temp_dir: Path) -> None:
    workspace = temp_dir / "empty-industry-graph-workspace"
    init_workspace(workspace, mode=WorkspaceMode.OFFLINE, topic_id=TOPIC)

    result = CliRunner().invoke(app, ["-w", str(workspace), "state", "industry-graph", "--json"])

    assert result.exit_code == ExitCode.SUCCESS, result.output
    payload = json.loads(result.output)
    assert payload["status"] == "empty"
    assert payload["nodes"] == []
    assert payload["edges"] == []
    assert payload["evidence_paths"] == []
    assert "No active" in payload["explanation"]
