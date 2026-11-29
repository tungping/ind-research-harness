"""CLI integration coverage for the read-only v0.3 F1-F7 snapshot."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

import irh.application.v03_integration as v03_integration
from irh.application.state_authority import StateAuthority
from irh.application.v03_integration import build_v03_integration
from irh.application.workspace import init_workspace
from irh.cli.main import app
from irh.contracts.canonical import (
    CanonicalLink,
    CanonicalRevision,
    EvidencePayload,
    LinkRelation,
    ObjectKind,
    QuestionPayload,
    SnapshotPayload,
    SourcePayload,
    ThesisPayload,
)
from irh.contracts.diff import CreateRevisionOp, StateDiff
from irh.domain.common import NumericFact, WorkspaceMode

TOPIC = "semiconductors-chips-memory"


def _link(
    owner: CanonicalRevision, target: CanonicalRevision, relation: LinkRelation
) -> CanonicalLink:
    return CanonicalLink(
        owner_id=owner.object_id,
        owner_revision=owner.revision,
        target_id=target.object_id,
        target_revision=target.revision,
        relation=relation,
        rationale=f"{owner.object_id}:r{owner.revision} explicitly binds to {target.object_id}:r{target.revision}.",
    )


def _source() -> CanonicalRevision:
    return CanonicalRevision(
        object_id="source-f8-fixture",
        revision=1,
        kind=ObjectKind.SOURCE,
        topic_id=TOPIC,
        payload=SourcePayload(
            canonical_locator="https://fixture.invalid/f8-filing",
            publisher="F8 Fixture Publisher",
            source_type="filing",
            identity_key="f8-fixture-filing",
        ).model_dump(),
    )


def _snapshot(source: CanonicalRevision) -> CanonicalRevision:
    return CanonicalRevision(
        object_id="snapshot-f8-fixture",
        revision=1,
        kind=ObjectKind.SOURCE_SNAPSHOT,
        topic_id=TOPIC,
        payload=SnapshotPayload(
            source_id=source.object_id,
            raw_artifact_hash="raw-f8-fixture",
            normalized_artifact_hash="normalized-f8-fixture",
            published_at={
                "raw_text": "2026-09-20",
                "normalized_value": "2026-09-20",
                "precision": "day",
            },
            provenance="deterministic-f8-fixture",
            synthetic=True,
        ).model_dump(),
    )


def _evidence(snapshot: CanonicalRevision, revision: int, value: str) -> CanonicalRevision:
    return CanonicalRevision(
        object_id="evidence-f8-fixture",
        revision=revision,
        kind=ObjectKind.EVIDENCE,
        topic_id=TOPIC,
        payload=EvidencePayload(
            snapshot_id=snapshot.object_id,
            locator="filing#capacity",
            extracted_text=f"Reported capacity is {value} units.",
            numeric_facts=[
                NumericFact(
                    raw_text=f"capacity {value} units",
                    value=value,
                    unit="units",
                    period="2026-Q3",
                    basis="reported",
                    source_locator="filing#capacity",
                )
            ],
        ).model_dump(),
    )


def _thesis(evidence: CanonicalRevision, revision: int) -> CanonicalRevision:
    return CanonicalRevision(
        object_id="thesis-f8-fixture",
        revision=revision,
        kind=ObjectKind.THESIS,
        topic_id=TOPIC,
        payload=ThesisPayload(
            statement="Reported capacity remains a material supply signal.",
            hypothesis="The capacity trend changes the near-term supply outlook.",
            falsifiers=["Reported capacity falls below the prior period."],
        ).model_dump(),
    )


def _question(evidence: CanonicalRevision, revision: int) -> CanonicalRevision:
    return CanonicalRevision(
        object_id="question-f8-fixture",
        revision=revision,
        kind=ObjectKind.QUESTION,
        topic_id=TOPIC,
        payload=QuestionPayload(
            question_text="Will reported capacity change the near-term supply outlook?",
            required_evidence="A dated capacity measurement and prior-period comparison.",
            resolution_criteria="The current and prior reported capacity are reconciled.",
            trigger_condition="A new first-party capacity disclosure.",
        ).model_dump(),
    )


def _seed_frozen_f8_fixture(workspace: Path, *, previous_value: str = "100") -> None:
    source = _source()
    snapshot = _snapshot(source)
    evidence_v1 = _evidence(snapshot, 1, previous_value)
    thesis_v1 = _thesis(evidence_v1, 1)
    question_v1 = _question(evidence_v1, 1)

    authority = StateAuthority(workspace)
    first = authority.submit_diff(
        StateDiff(
            diff_id="diff-f8-fixture-v1",
            topic_id=TOPIC,
            base_state_version=0,
            policy_version="mvp-0.3-offline",
            idempotency_key="idemp-f8-fixture-v1",
            simulated=True,
            operations=[
                CreateRevisionOp(revision=source),
                CreateRevisionOp(
                    revision=snapshot,
                    links=[_link(snapshot, source, LinkRelation.DEPENDS_ON)],
                ),
                CreateRevisionOp(
                    revision=evidence_v1,
                    links=[_link(evidence_v1, snapshot, LinkRelation.SUPPORTS)],
                ),
                CreateRevisionOp(
                    revision=thesis_v1,
                    links=[_link(thesis_v1, evidence_v1, LinkRelation.DEPENDS_ON)],
                ),
                CreateRevisionOp(
                    revision=question_v1,
                    links=[_link(question_v1, evidence_v1, LinkRelation.SUPPORTS)],
                ),
            ],
        )
    )
    assert first.resulting_state_version == 1

    evidence_v2 = _evidence(snapshot, 2, "130")
    thesis_v2 = _thesis(evidence_v2, 2)
    question_v2 = _question(evidence_v2, 2)
    second = authority.submit_diff(
        StateDiff(
            diff_id="diff-f8-fixture-v2",
            topic_id=TOPIC,
            base_state_version=1,
            policy_version="mvp-0.3-offline",
            idempotency_key="idemp-f8-fixture-v2",
            simulated=True,
            operations=[
                CreateRevisionOp(
                    revision=evidence_v2,
                    links=[_link(evidence_v2, snapshot, LinkRelation.SUPPORTS)],
                ),
                CreateRevisionOp(
                    revision=thesis_v2,
                    links=[_link(thesis_v2, evidence_v2, LinkRelation.DEPENDS_ON)],
                ),
                CreateRevisionOp(
                    revision=question_v2,
                    links=[_link(question_v2, evidence_v2, LinkRelation.SUPPORTS)],
                ),
            ],
        )
    )
    assert second.resulting_state_version == 2
    authority.close()


def test_v03_integration_is_byte_stable_traceable_and_read_only(temp_dir: Path) -> None:
    workspace = temp_dir / "f8-integration-workspace"
    init_workspace(workspace, mode=WorkspaceMode.FIXTURE, topic_id=TOPIC)
    _seed_frozen_f8_fixture(workspace)

    runner = CliRunner()
    first = runner.invoke(app, ["-w", str(workspace), "state", "v03-integration", "--json"])
    second = runner.invoke(app, ["-w", str(workspace), "state", "v03-integration", "--json"])

    assert first.exit_code == 0, first.output
    assert second.exit_code == 0, second.output
    assert first.output == second.output

    payload = json.loads(first.output)
    assert payload["status"] == "PASS_OFFLINE_PENDING_INDEPENDENT_AUDIT"
    assert payload["fixture_id"] == "mvp-0.3-f8-frozen-fixture-v1"
    assert payload["topic_id"] == TOPIC
    assert payload["state_version"] == 2
    assert payload["frozen_state_digest"].startswith("sha256:")
    assert [stage["stage"] for stage in payload["stages"]] == [
        "F1_watch_queries",
        "F2_watch_plan",
        "F3_industry_graph",
        "F4_domain_playbook",
        "F5_anomaly_candidates",
        "F6_branch_proposals",
        "F7_state_hygiene",
    ]
    assert all(stage["status"] == "ok" for stage in payload["stages"])
    assert len(payload["summary"]["watch_query_keys"]) == 4
    assert len(payload["summary"]["work_item_ids"]) == 4
    assert payload["summary"]["anomaly_candidate_ids"]
    assert payload["summary"]["branch_proposal_ids"]
    assert payload["summary"]["binding_count"] == len(payload["bindings"])
    assert payload["summary"]["binding_count"] == 30
    assert payload["summary"]["graph_path_ids"]
    assert payload["summary"]["history_revision_keys"] == [
        "evidence-f8-fixture:r1",
        "evidence-f8-fixture:r2",
    ]
    assert any(item["binding_type"] == "graph_edge" for item in payload["bindings"])
    assert any(item["binding_type"] == "graph_path" for item in payload["bindings"])
    path_edge_sequences: list[list[tuple[str, int, str, int, str]]] = []
    for path in payload["summary"]["graph_path_ids"]:
        path_edge_bindings = sorted(
            [
                item
                for item in payload["bindings"]
                if item["binding_type"] == "graph_edge" and item["path_id"] == path
            ],
            key=lambda item: item["path_edge_index"],
        )
        assert path_edge_bindings
        original_path = next(
            item
            for item in payload["bindings"]
            if item["binding_type"] == "graph_path" and item["path_id"] == path
        )
        assert original_path["path_status"] == "observed"
        assert [item["path_edge_index"] for item in path_edge_bindings] == list(
            range(len(path_edge_bindings))
        )
        path_edge_sequences.append(
            [
                (
                    item["object_id"],
                    item["revision"],
                    item["related_object_id"],
                    item["related_revision"],
                    item["relation"],
                )
                for item in path_edge_bindings
            ]
        )
    assert sorted(path_edge_sequences, key=len) == [
        [("thesis-f8-fixture", 2, "evidence-f8-fixture", 2, "depends_on")],
        [
            ("thesis-f8-fixture", 2, "evidence-f8-fixture", 2, "depends_on"),
            ("evidence-f8-fixture", 2, "snapshot-f8-fixture", 1, "supports"),
        ],
        [
            ("thesis-f8-fixture", 2, "evidence-f8-fixture", 2, "depends_on"),
            ("evidence-f8-fixture", 2, "snapshot-f8-fixture", 1, "supports"),
            ("snapshot-f8-fixture", 1, "source-f8-fixture", 1, "depends_on"),
        ],
    ]
    branch_bindings = [
        item for item in payload["bindings"] if item["binding_type"] == "branch_proposal_source"
    ]
    assert branch_bindings
    assert all(item["work_item_id"] for item in branch_bindings)
    assert all(
        item["anomaly_candidate_id"] is None
        or item["anomaly_candidate_id"] in payload["summary"]["anomaly_candidate_ids"]
        for item in branch_bindings
    )
    assert any(item["anomaly_candidate_id"] for item in branch_bindings)
    anomaly_binding = next(
        item for item in payload["bindings"] if item["binding_type"] == "anomaly_comparison"
    )
    assert anomaly_binding["object_id"] == "evidence-f8-fixture"
    assert anomaly_binding["revision"] == 2
    assert anomaly_binding["related_revision"] == 1
    assert anomaly_binding["related_kind"] == "evidence"
    effects = payload["side_effects"]
    assert effects["state_version_before"] == effects["state_version_after"] == 2
    assert effects["state_commit_count_before"] == effects["state_commit_count_after"] == 2
    assert effects["report_build_count_before"] == effects["report_build_count_after"] == 0
    assert effects["state_write_count"] == 0
    assert effects["external_call_count_before"] == effects["external_call_count_after"] == 0
    assert effects["external_call_count"] == 0
    assert effects["counter_regressed"] is False

    authority = StateAuthority(workspace)
    assert authority.get_current_state_version() == 2
    authority.close()


def test_v03_integration_empty_workspace_is_explicit(temp_dir: Path) -> None:
    workspace = temp_dir / "empty-f8-integration-workspace"
    init_workspace(workspace, mode=WorkspaceMode.OFFLINE, topic_id=TOPIC)

    result = CliRunner().invoke(app, ["-w", str(workspace), "state", "v03-integration", "--json"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["status"] == "EMPTY"
    assert all(stage["status"] == "empty" for stage in payload["stages"])
    assert payload["summary"]["binding_count"] == 0
    assert payload["side_effects"]["state_write_count"] == 0
    assert payload["side_effects"]["report_build_count_before"] == 0


def test_v03_integration_history_changes_digest_and_anomaly_output(temp_dir: Path) -> None:
    workspace_a = temp_dir / "f8-history-a"
    workspace_b = temp_dir / "f8-history-b"
    for workspace in (workspace_a, workspace_b):
        init_workspace(workspace, mode=WorkspaceMode.FIXTURE, topic_id=TOPIC)
    _seed_frozen_f8_fixture(workspace_a, previous_value="100")
    _seed_frozen_f8_fixture(workspace_b, previous_value="110")

    runner = CliRunner()
    payload_a = json.loads(
        runner.invoke(app, ["-w", str(workspace_a), "state", "v03-integration", "--json"]).output
    )
    payload_b = json.loads(
        runner.invoke(app, ["-w", str(workspace_b), "state", "v03-integration", "--json"]).output
    )

    assert payload_a["status"] == payload_b["status"] == "PASS_OFFLINE_PENDING_INDEPENDENT_AUDIT"
    assert payload_a["state_version"] == payload_b["state_version"] == 2
    assert (
        payload_a["summary"]["history_revision_keys"]
        == payload_b["summary"]["history_revision_keys"]
    )
    assert payload_a["frozen_state_digest"] != payload_b["frozen_state_digest"]
    assert (
        payload_a["summary"]["anomaly_candidate_ids"]
        != payload_b["summary"]["anomaly_candidate_ids"]
    )


@pytest.mark.parametrize("counter", ["state_version", "report_build", "external_call"])
def test_v03_integration_fails_closed_on_observed_side_effects(
    temp_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    counter: str,
) -> None:
    workspace = temp_dir / f"f8-side-effect-{counter}"
    init_workspace(workspace, mode=WorkspaceMode.FIXTURE, topic_id=TOPIC)
    _seed_frozen_f8_fixture(workspace)

    if counter == "state_version":
        versions = iter([2, 3])
        monkeypatch.setattr(
            v03_integration.StateAuthority,
            "get_current_state_version",
            lambda _authority: next(versions),
        )
    elif counter == "report_build":
        counts = iter([0, 1])
        monkeypatch.setattr(
            v03_integration,
            "_report_build_count",
            lambda _authority: next(counts),
        )
    else:
        counts = iter([0, 1])
        monkeypatch.setattr(
            v03_integration,
            "get_real_call_ledger",
            lambda **_kwargs: SimpleNamespace(calls_count=next(counts)),
        )

    result = build_v03_integration(workspace)

    assert result.status == "BLOCKED"
    if counter == "state_version":
        assert result.side_effects.state_version_after == 3
    elif counter == "report_build":
        assert result.side_effects.report_build_count_after == 1
    else:
        assert result.side_effects.external_call_count_after == 1
        assert result.side_effects.external_call_count == 1


def test_v03_integration_freezes_snapshot_before_intervening_commit(
    temp_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = temp_dir / "f8-race-workspace"
    init_workspace(workspace, mode=WorkspaceMode.FIXTURE, topic_id=TOPIC)
    _seed_frozen_f8_fixture(workspace)
    baseline = build_v03_integration(workspace)
    original_get_version = v03_integration.StateAuthority.get_current_state_version
    raced = False

    def capture_version_then_commit(authority: StateAuthority) -> int:
        nonlocal raced
        frozen_version = original_get_version(authority)
        if not raced:
            raced = True
            snapshot = _snapshot(_source())
            evidence_v3 = _evidence(snapshot, 3, "140")
            writer = StateAuthority(workspace)
            try:
                outcome = writer.submit_diff(
                    StateDiff(
                        diff_id="diff-f8-race-v3",
                        topic_id=TOPIC,
                        base_state_version=2,
                        policy_version="mvp-0.3-offline",
                        idempotency_key="idemp-f8-race-v3",
                        simulated=True,
                        operations=[
                            CreateRevisionOp(
                                revision=evidence_v3,
                                links=[_link(evidence_v3, snapshot, LinkRelation.SUPPORTS)],
                            )
                        ],
                    )
                )
            finally:
                writer.close()
            assert outcome.resulting_state_version == 3
        return frozen_version

    monkeypatch.setattr(
        v03_integration.StateAuthority,
        "get_current_state_version",
        capture_version_then_commit,
    )

    result = build_v03_integration(workspace)

    assert result.status == "BLOCKED"
    assert result.state_version == 2
    assert result.side_effects.state_version_before == 2
    assert result.side_effects.state_version_after == 3
    assert result.frozen_state_digest == baseline.frozen_state_digest
    assert "evidence-f8-fixture:r3" not in result.summary.history_revision_keys
    assert "evidence-f8-fixture:r2" in result.summary.history_revision_keys
    anomaly_binding = next(
        item for item in result.bindings if item.binding_type.value == "anomaly_comparison"
    )
    assert anomaly_binding.revision == 2
    assert anomaly_binding.related_revision == 1
