"""CLI coverage for the read-only anomaly candidate detector."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from irh.application.state_authority import StateAuthority
from irh.application.workspace import init_workspace
from irh.cli.main import app
from irh.contracts.canonical import CanonicalRevision, EvidencePayload, ObjectKind
from irh.contracts.diff import CreateRevisionOp, StateDiff
from irh.domain.common import ExitCode, NumericFact, WorkspaceMode

TOPIC = "semiconductors-chips-memory"


def _evidence(revision: int, value: str) -> CanonicalRevision:
    return CanonicalRevision(
        object_id="evidence-cli-f5",
        revision=revision,
        kind=ObjectKind.EVIDENCE,
        topic_id=TOPIC,
        payload=EvidencePayload(
            snapshot_id="snapshot-cli-f5",
            locator="filing#capacity",
            extracted_text=f"Capacity is {value} units.",
            numeric_facts=[
                NumericFact(
                    raw_text=f"{value} units",
                    value=value,
                    unit="units",
                    period=f"2026-Q{revision}",
                    basis="reported",
                )
            ],
        ).model_dump(),
    )


def _seed_two_revisions(workspace: Path) -> None:
    authority = StateAuthority(workspace)
    first = _evidence(1, "100")
    second = _evidence(2, "125")
    first_outcome = authority.submit_diff(
        StateDiff(
            diff_id="diff-cli-f5-first",
            topic_id=TOPIC,
            base_state_version=0,
            policy_version="mvp-0.1-offline",
            idempotency_key="idemp-cli-f5-first",
            simulated=True,
            operations=[CreateRevisionOp(revision=first)],
        )
    )
    assert first_outcome.resulting_state_version == 1
    second_outcome = authority.submit_diff(
        StateDiff(
            diff_id="diff-cli-f5-second",
            topic_id=TOPIC,
            base_state_version=1,
            policy_version="mvp-0.1-offline",
            idempotency_key="idemp-cli-f5-second",
            simulated=True,
            operations=[CreateRevisionOp(revision=second)],
        )
    )
    assert second_outcome.resulting_state_version == 2
    authority.close()


def test_cli_anomaly_candidates_is_stable_read_only_and_versioned(temp_dir: Path) -> None:
    workspace = temp_dir / "anomaly-candidates-workspace"
    init_workspace(workspace, mode=WorkspaceMode.FIXTURE, topic_id=TOPIC)
    _seed_two_revisions(workspace)

    authority = StateAuthority(workspace)
    before_version = authority.get_current_state_version()
    authority.close()

    runner = CliRunner()
    first = runner.invoke(app, ["-w", str(workspace), "state", "anomaly-candidates", "--json"])
    second = runner.invoke(app, ["-w", str(workspace), "state", "anomaly-candidates", "--json"])

    authority = StateAuthority(workspace)
    after_version = authority.get_current_state_version()
    authority.close()

    assert first.exit_code == ExitCode.SUCCESS, first.output
    assert second.exit_code == ExitCode.SUCCESS, second.output
    assert first.output == second.output
    assert before_version == after_version == 2

    payload = json.loads(first.output)
    assert payload["status"] == "ok"
    assert payload["state_version"] == 2
    assert payload["threshold"]["threshold_version"] == "semiconductor-v0.3.0"
    assert len(payload["candidates"]) == 1
    candidate = payload["candidates"][0]
    assert candidate["trigger_object_id"] == "evidence-cli-f5"
    assert candidate["trigger_revision"] == 2
    assert candidate["prior_comparison"]["revision"] == 1
    assert candidate["detected_change"]["relative_change"] == "0.25"
