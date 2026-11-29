"""Tests for irh state show, history, and retract CLI commands."""

from pathlib import Path

from typer.testing import CliRunner

from irh.application.state_authority import StateAuthority
from irh.application.workspace import init_workspace
from irh.cli.main import app
from irh.contracts.canonical import (
    CanonicalRevision,
    ClaimPayload,
    ClaimType,
    ObjectKind,
)
from irh.contracts.diff import CreateRevisionOp, StateDiff
from irh.domain.common import ExitCode, WorkspaceMode

runner = CliRunner()


def test_cli_state_show_history_retract(temp_dir: Path) -> None:
    ws_path = temp_dir / "cli_state_ws"
    init_workspace(ws_path, mode=WorkspaceMode.OFFLINE)

    auth = StateAuthority(ws_path)
    rev = CanonicalRevision(
        object_id="claim-cli-1",
        revision=1,
        kind=ObjectKind.CLAIM,
        topic_id="semiconductors-chips-memory",
        payload=ClaimPayload(
            claim_type=ClaimType.FACT,
            subject="TestSubject",
            statement="Test statement for CLI.",
        ).model_dump(),
    )
    diff = StateDiff(
        diff_id="diff-cli",
        topic_id="semiconductors-chips-memory",
        base_state_version=0,
        policy_version="mvp-0.1-offline",
        idempotency_key="idemp-cli",
        operations=[CreateRevisionOp(revision=rev)],
        reason="CLI test commit",
    )
    auth.submit_diff(diff)
    auth.close()

    # Test state show
    res_show = runner.invoke(app, ["-w", str(ws_path), "state", "show"])
    assert res_show.exit_code == ExitCode.SUCCESS
    assert "claim-cli-1" in res_show.output

    # Test state history
    res_hist = runner.invoke(app, ["-w", str(ws_path), "state", "history", "claim-cli-1"])
    assert res_hist.exit_code == ExitCode.SUCCESS
    assert "claim-cli-1" in res_hist.output

    # Test state retract
    res_retract = runner.invoke(
        app,
        ["-w", str(ws_path), "state", "retract", "claim-cli-1", "--reason", "Retraction test"],
    )
    assert res_retract.exit_code == ExitCode.SUCCESS
    assert "Retraction committed successfully" in res_retract.output


def test_cli_state_mutation_placeholders_fail_closed() -> None:
    for command, identifier, expected_text in (
        (
            "propose",
            "run-placeholder",
            "NOT_IMPLEMENTED: state propose is unavailable",
        ),
        (
            "commit",
            "proposal-placeholder",
            "NOT_IMPLEMENTED: state commit is unavailable",
        ),
    ):
        result = runner.invoke(app, ["state", command, identifier])

        assert result.exit_code == ExitCode.UNSUPPORTED
        assert expected_text in result.output
        assert "will be implemented in O3" not in result.output
