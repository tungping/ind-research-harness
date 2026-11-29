"""CLI integration coverage for the read-only semiconductor playbook."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from irh.application.state_authority import StateAuthority
from irh.application.watch_plan import build_watch_plan
from irh.application.workspace import init_workspace
from irh.cli.main import app
from irh.domain.common import ExitCode, WorkspaceMode
from tests.integration.test_watch_queries_cli import _seed_watch_state

TOPIC = "semiconductors-chips-memory"


def test_cli_domain_playbook_is_stable_read_only_and_preserves_f2_sources(
    temp_dir: Path,
) -> None:
    workspace = temp_dir / "domain-playbook-workspace"
    init_workspace(workspace, mode=WorkspaceMode.FIXTURE, topic_id=TOPIC)
    _seed_watch_state(workspace)

    authority = StateAuthority(workspace)
    before_version = authority.get_current_state_version()
    authority.close()

    runner = CliRunner()
    first = runner.invoke(app, ["-w", str(workspace), "state", "domain-playbook", "--json"])
    second = runner.invoke(app, ["-w", str(workspace), "state", "domain-playbook", "--json"])

    authority = StateAuthority(workspace)
    after_version = authority.get_current_state_version()
    authority.close()

    assert first.exit_code == ExitCode.SUCCESS, first.output
    assert second.exit_code == ExitCode.SUCCESS, second.output
    assert first.output == second.output
    assert before_version == after_version == 1

    payload = json.loads(first.output)
    f2_payload = build_watch_plan(workspace).model_dump(mode="json")
    assert payload["status"] == "ok"
    assert payload["domain"] == "semiconductor"
    assert payload["playbook_version"] == "semiconductor-v0.3.0"
    assert len(payload["items"]) == 4
    assert all(len(item["checks"]) == 5 for item in payload["items"])
    assert {item["source_object_id"] for item in payload["items"]} == {
        "question-cli-watch",
        "thesis-cli-watch",
    }
    assert all(item["verification_steps"] for item in payload["items"])
    assert all(item["completion_evidence"] for item in payload["items"])
    assert [
        (
            item["work_item_id"],
            item["verification_steps"],
            item["completion_evidence"],
        )
        for item in payload["items"]
    ] == [
        (
            item["work_item_id"],
            item["verification_steps"],
            item["completion_evidence"],
        )
        for item in f2_payload["work_items"]
    ]
    assert {check["category"] for item in payload["items"] for check in item["checks"]} == {
        "subject_identity",
        "product_process_node",
        "time_basis",
        "metric_units",
        "first_party_priority",
    }


def test_cli_domain_playbook_empty_and_unsupported_are_explainable(temp_dir: Path) -> None:
    workspace = temp_dir / "empty-domain-playbook-workspace"
    init_workspace(workspace, mode=WorkspaceMode.OFFLINE, topic_id=TOPIC)
    runner = CliRunner()

    empty = runner.invoke(app, ["-w", str(workspace), "state", "domain-playbook", "--json"])
    unsupported = runner.invoke(
        app,
        [
            "-w",
            str(workspace),
            "state",
            "domain-playbook",
            "--domain",
            "pharmaceutical",
            "--json",
        ],
    )

    assert empty.exit_code == ExitCode.SUCCESS, empty.output
    assert unsupported.exit_code == ExitCode.SUCCESS, unsupported.output
    assert json.loads(empty.output)["status"] == "empty"
    assert json.loads(unsupported.output)["status"] == "unsupported"
