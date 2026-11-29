"""Workspace and CLI coverage for the v0.3 F1 watch query slice."""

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
    LinkRelation,
    ObjectKind,
    QuestionPayload,
    ThesisPayload,
)
from irh.contracts.diff import CreateRevisionOp, StateDiff
from irh.domain.common import ExitCode, WorkspaceMode


def _seed_watch_state(workspace: Path) -> None:
    authority = StateAuthority(workspace)
    question = CanonicalRevision(
        object_id="question-cli-watch",
        revision=1,
        kind=ObjectKind.QUESTION,
        topic_id="semiconductors-chips-memory",
        payload=QuestionPayload(
            question_text="Will memory demand exceed supply?",
            required_evidence="Monthly shipment and inventory data",
            resolution_criteria="Demand exceeds supply",
            trigger_condition="Monthly industry release",
        ).model_dump(),
    )
    claim = CanonicalRevision(
        object_id="claim-cli-watch",
        revision=1,
        kind=ObjectKind.CLAIM,
        topic_id="semiconductors-chips-memory",
        payload=ClaimPayload(
            claim_type=ClaimType.FACT,
            subject="Memory supply",
            statement="Supplier capacity additions remain limited.",
        ).model_dump(),
    )
    thesis = CanonicalRevision(
        object_id="thesis-cli-watch",
        revision=1,
        kind=ObjectKind.THESIS,
        topic_id="semiconductors-chips-memory",
        payload=ThesisPayload(
            statement="Memory pricing remains firm.",
            hypothesis="Limited supply supports pricing.",
            falsifiers=["Contract pricing declines materially."],
        ).model_dump(),
    )
    link = CanonicalLink(
        owner_id=thesis.object_id,
        owner_revision=1,
        target_id=claim.object_id,
        target_revision=1,
        relation=LinkRelation.DEPENDS_ON,
        rationale="Supply capacity is a key dependency.",
    )
    authority.submit_diff(
        StateDiff(
            diff_id="diff-cli-watch",
            topic_id="semiconductors-chips-memory",
            base_state_version=0,
            policy_version="mvp-0.1-offline",
            idempotency_key="idemp-cli-watch",
            simulated=True,
            operations=[
                CreateRevisionOp(revision=question),
                CreateRevisionOp(revision=claim),
                CreateRevisionOp(revision=thesis, links=[link]),
            ],
        )
    )
    authority.close()


def test_cli_watch_queries_uses_current_state_and_is_byte_stable(temp_dir: Path) -> None:
    workspace = temp_dir / "watch-cli-workspace"
    init_workspace(workspace, mode=WorkspaceMode.FIXTURE)
    _seed_watch_state(workspace)

    runner = CliRunner()
    first = runner.invoke(app, ["-w", str(workspace), "state", "watch-queries", "--json"])
    second = runner.invoke(app, ["-w", str(workspace), "state", "watch-queries", "--json"])

    assert first.exit_code == ExitCode.SUCCESS, first.output
    assert second.exit_code == ExitCode.SUCCESS, second.output
    assert first.output == second.output
    payload = json.loads(first.output)
    assert payload["status"] == "ok"
    assert payload["state_version"] == 1
    assert len(payload["queries"]) == 4
    assert {item["reason"] for item in payload["queries"]} == {
        "unresolved_question",
        "evidence_gap",
        "thesis_falsifier",
        "key_dependency",
    }


def test_cli_watch_queries_explains_empty_state(temp_dir: Path) -> None:
    workspace = temp_dir / "empty-watch-workspace"
    init_workspace(workspace, mode=WorkspaceMode.OFFLINE)

    result = CliRunner().invoke(app, ["-w", str(workspace), "state", "watch-queries", "--json"])

    assert result.exit_code == ExitCode.SUCCESS, result.output
    payload = json.loads(result.output)
    assert payload["status"] == "empty"
    assert payload["queries"] == []
    assert "No active" in payload["explanation"]


def test_cli_watch_plan_compiles_f1_queries_without_mutating_state(temp_dir: Path) -> None:
    workspace = temp_dir / "watch-plan-workspace"
    init_workspace(workspace, mode=WorkspaceMode.FIXTURE)
    _seed_watch_state(workspace)

    authority = StateAuthority(workspace)
    before_version = authority.get_current_state_version()
    authority.close()

    first = CliRunner().invoke(app, ["-w", str(workspace), "state", "watch-plan", "--json"])
    second = CliRunner().invoke(app, ["-w", str(workspace), "state", "watch-plan", "--json"])

    authority = StateAuthority(workspace)
    after_version = authority.get_current_state_version()
    authority.close()

    assert first.exit_code == ExitCode.SUCCESS, first.output
    assert second.exit_code == ExitCode.SUCCESS, second.output
    assert first.output == second.output
    assert before_version == after_version == 1

    payload = json.loads(first.output)
    assert payload["status"] == "ok"
    assert payload["topic_id"] == "semiconductors-chips-memory"
    assert payload["state_version"] == 1
    assert len(payload["work_items"]) == 4
    assert {item["reason"] for item in payload["work_items"]} == {
        "unresolved_question",
        "evidence_gap",
        "thesis_falsifier",
        "key_dependency",
    }
    assert {item["research_mode"] for item in payload["work_items"]} == {
        "fact_verification",
        "evidence_completion",
        "falsifier_search",
        "dependency_review",
    }
    assert {
        (item["reason"], item["source_object_type"], item["source_object_id"])
        for item in payload["work_items"]
    } == {
        ("unresolved_question", "question", "question-cli-watch"),
        ("evidence_gap", "question", "question-cli-watch"),
        ("thesis_falsifier", "thesis", "thesis-cli-watch"),
        ("key_dependency", "thesis", "thesis-cli-watch"),
    }
    assert len({item["work_item_id"] for item in payload["work_items"]}) == 4
    assert all(item["verification_steps"] for item in payload["work_items"])
    assert all(item["completion_evidence"] for item in payload["work_items"])


def test_cli_watch_plan_explains_empty_state(temp_dir: Path) -> None:
    workspace = temp_dir / "empty-watch-plan-workspace"
    init_workspace(workspace, mode=WorkspaceMode.OFFLINE)

    result = CliRunner().invoke(app, ["-w", str(workspace), "state", "watch-plan", "--json"])

    assert result.exit_code == ExitCode.SUCCESS, result.output
    payload = json.loads(result.output)
    assert payload["status"] == "empty"
    assert payload["work_items"] == []
    assert "No F1 watch queries" in payload["explanation"]
