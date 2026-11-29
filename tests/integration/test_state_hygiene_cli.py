"""Workspace and CLI coverage for the read-only State hygiene report."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from irh.application.state_authority import StateAuthority
from irh.application.workspace import init_workspace
from irh.cli.main import app
from irh.contracts.canonical import (
    CanonicalRevision,
    ClaimPayload,
    ClaimType,
    ConfidenceLevel,
    ObjectKind,
    QuestionPayload,
)
from irh.contracts.diff import CreateRevisionOp, StateDiff
from irh.domain.common import WorkspaceMode

TOPIC = "semiconductors-chips-memory"


def _seed_hygiene_state(workspace: Path) -> None:
    authority = StateAuthority(workspace)
    authority.submit_diff(
        StateDiff(
            diff_id="diff-hygiene-cli",
            topic_id=TOPIC,
            base_state_version=0,
            policy_version="mvp-0.3-offline",
            idempotency_key="idemp-hygiene-cli",
            simulated=True,
            operations=[
                CreateRevisionOp(
                    revision=CanonicalRevision(
                        object_id="claim-cli-hygiene",
                        revision=1,
                        kind=ObjectKind.CLAIM,
                        topic_id=TOPIC,
                        confidence=ConfidenceLevel.HIGH,
                        payload=ClaimPayload(
                            claim_type=ClaimType.FACT,
                            subject="Unbacked CLI claim",
                            statement="This high-confidence claim has no evidence.",
                        ).model_dump(),
                    )
                ),
                CreateRevisionOp(
                    revision=CanonicalRevision(
                        object_id="question-cli-hygiene",
                        revision=1,
                        kind=ObjectKind.QUESTION,
                        topic_id=TOPIC,
                        payload=QuestionPayload(
                            question_text="Which current evidence resolves this question?",
                            required_evidence="A dated evidence locator.",
                            resolution_criteria="The requested fact is resolved.",
                            trigger_condition="Next industry release.",
                        ).model_dump(),
                    )
                ),
            ],
        )
    )
    authority.close()


def test_cli_hygiene_is_byte_stable_read_only_and_source_bound(temp_dir: Path) -> None:
    workspace = temp_dir / "hygiene-cli-workspace"
    init_workspace(workspace, mode=WorkspaceMode.FIXTURE, topic_id=TOPIC)
    _seed_hygiene_state(workspace)

    before_authority = StateAuthority(workspace)
    before = before_authority.get_current_state_version()
    before_authority.close()
    first = CliRunner().invoke(app, ["-w", str(workspace), "state", "hygiene", "--json"])
    second = CliRunner().invoke(app, ["-w", str(workspace), "state", "hygiene", "--json"])
    after_authority = StateAuthority(workspace)
    after = after_authority.get_current_state_version()
    after_authority.close()

    assert first.exit_code == 0, first.output
    assert second.exit_code == 0, second.output
    assert first.output == second.output
    assert before == after == 1

    payload = json.loads(first.output)
    assert payload["status"] == "ok"
    assert payload["state_version"] == 1
    assert payload["summary"]["finding_count"] == payload["summary"]["repair_proposal_count"]
    assert {item["finding_type"] for item in payload["findings"]} == {
        "orphan_object",
        "stale_open_question",
        "unsupported_high_confidence",
    }
    assert all(item["source_bindings"] for item in payload["repair_proposals"])
    assert all(item["finding_type"] for item in payload["repair_proposals"])
    assert all(item["observed_facts"] and item["reason"] for item in payload["repair_proposals"])
    assert all(item["required_qa_gate"] for item in payload["repair_proposals"])


def test_cli_hygiene_explains_empty_state(temp_dir: Path) -> None:
    workspace = temp_dir / "empty-hygiene-workspace"
    init_workspace(workspace, mode=WorkspaceMode.OFFLINE, topic_id=TOPIC)

    result = CliRunner().invoke(app, ["-w", str(workspace), "state", "hygiene", "--json"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["status"] == "empty"
    assert payload["findings"] == []
    assert payload["repair_proposals"] == []
    assert "No active canonical objects" in payload["explanation"]
