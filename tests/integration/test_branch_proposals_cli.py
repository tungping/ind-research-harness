"""CLI integration coverage for bounded F6 branch proposals."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from irh.application.state_authority import StateAuthority
from irh.application.workspace import init_workspace
from irh.cli.main import app
from irh.contracts.canonical import CanonicalRevision, ObjectKind, QuestionPayload
from irh.contracts.diff import CreateRevisionOp, StateDiff
from irh.domain.common import ExitCode, WorkspaceMode

TOPIC = "semiconductors-chips-memory"


def _seed_question(workspace: Path) -> None:
    authority = StateAuthority(workspace)
    question = CanonicalRevision(
        object_id="question-cli-f6",
        revision=1,
        kind=ObjectKind.QUESTION,
        topic_id=TOPIC,
        payload=QuestionPayload(
            question_text="Will memory supply tighten?",
            required_evidence="Monthly capacity and shipment data",
            resolution_criteria="Supply growth remains below demand growth",
            trigger_condition="Monthly industry release",
        ).model_dump(),
    )
    outcome = authority.submit_diff(
        StateDiff(
            diff_id="diff-cli-f6",
            topic_id=TOPIC,
            base_state_version=0,
            policy_version="mvp-0.1-offline",
            idempotency_key="idemp-cli-f6",
            simulated=True,
            operations=[CreateRevisionOp(revision=question)],
        )
    )
    assert outcome.resulting_state_version == 1
    authority.close()


def test_cli_branch_proposals_is_stable_bounded_and_read_only(temp_dir: Path) -> None:
    workspace = temp_dir / "branch-proposals-workspace"
    init_workspace(workspace, mode=WorkspaceMode.FIXTURE, topic_id=TOPIC)
    _seed_question(workspace)

    authority = StateAuthority(workspace)
    before_version = authority.get_current_state_version()
    authority.close()

    runner = CliRunner()
    first = runner.invoke(app, ["-w", str(workspace), "state", "branch-proposals", "--json"])
    second = runner.invoke(app, ["-w", str(workspace), "state", "branch-proposals", "--json"])

    authority = StateAuthority(workspace)
    after_version = authority.get_current_state_version()
    authority.close()

    assert first.exit_code == ExitCode.SUCCESS, first.output
    assert second.exit_code == ExitCode.SUCCESS, second.output
    assert first.output == second.output
    assert before_version == after_version == 1

    payload = json.loads(first.output)
    assert payload["status"] == "ok"
    assert payload["state_version"] == 1
    assert len(payload["proposals"]) == 2
    assert all(item["source_object_id"] == "question-cli-f6" for item in payload["proposals"])
    assert all(item["budget_limit"] > 0 for item in payload["proposals"])
    assert all(item["depth_limit"] > 0 for item in payload["proposals"])
    assert all(item["stop_condition"] for item in payload["proposals"])
    assert all(item["expected_evidence"] for item in payload["proposals"])
