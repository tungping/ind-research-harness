"""Unit tests for BudgetService quota enforcement, offline limits and idempotency."""

from __future__ import annotations

from pathlib import Path

import pytest

from irh.application.budget import BudgetExceededError, BudgetService, load_budget_policy
from irh.application.workspace import init_workspace
from irh.domain.common import WorkspaceMode
from irh.ports.clock import SimulatedClock


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    ws_dir = tmp_path / "budget_ws"
    init_workspace(ws_dir, mode=WorkspaceMode.OFFLINE)
    return ws_dir


def test_budget_policy_loading(workspace: Path) -> None:
    policy = load_budget_policy(workspace)
    assert policy.network_enabled is False
    assert policy.max_external_calls == 0
    assert policy.api_spend_limit_usd == "0"
    assert policy.wait_expiry_hours == 168


def test_offline_zero_spend_enforcement(workspace: Path) -> None:
    clock = SimulatedClock("2026-09-05T10:00:00Z")
    from irh.application.runner import ControlledRunner
    from irh.contracts.research import QuestionType

    runner = ControlledRunner(workspace, clock=clock)
    run_id, _ = runner.create_run("Question 1", QuestionType.FACTUAL)
    runner.close()

    svc = BudgetService(workspace, clock=clock)

    # Calling with 0 is allowed
    entry = svc.reserve(
        run_id=run_id,
        kind="external_api_call",
        amount="0",
        unit="calls",
        attempt_key="att-1",
    )
    assert entry.status == "RESERVED"

    # Any attempt to make external calls > 0 is blocked (A12)
    with pytest.raises(BudgetExceededError, match="exceeding policy limit of 0"):
        svc.reserve(
            run_id=run_id,
            kind="external_api_call",
            amount="1",
            unit="calls",
            attempt_key="att-2",
        )

    # Any attempt to spend > 0 is blocked (A12)
    with pytest.raises(BudgetExceededError, match="exceeding policy limit"):
        svc.reserve(
            run_id=run_id,
            kind="external_api_spend",
            amount="0.05",
            unit="USD",
            attempt_key="att-3",
        )

    svc.close()


def test_budget_reservation_idempotency_and_release(workspace: Path) -> None:
    clock = SimulatedClock("2026-09-05T10:00:00Z")
    from irh.application.runner import ControlledRunner
    from irh.contracts.research import QuestionType

    runner = ControlledRunner(workspace, clock=clock)
    run_id, _ = runner.create_run("Question 2", QuestionType.FACTUAL)
    run_id3, _ = runner.create_run("Question 3", QuestionType.FACTUAL)
    runner.close()

    svc = BudgetService(workspace, clock=clock)

    entry1 = svc.reserve(
        run_id=run_id,
        kind="external_api_call",
        amount="0",
        unit="calls",
        attempt_key="att-same",
    )
    entry2 = svc.reserve(
        run_id=run_id,
        kind="external_api_call",
        amount="0",
        unit="calls",
        attempt_key="att-same",
    )
    assert entry1.reservation_id == entry2.reservation_id

    # Commit spend
    svc.commit_spend(entry1.reservation_id, "0")
    records = svc.get_run_usage(run_id)
    assert len(records) == 1
    assert records[0].status == "COMMITTED"

    # Release reservations for run
    svc.reserve(
        run_id=run_id3,
        kind="external_api_call",
        amount="0",
        unit="calls",
        attempt_key="att-cancel",
    )
    count = svc.release_run_reservations(run_id3)
    assert count == 1
    recs3 = svc.get_run_usage(run_id3)
    assert recs3[0].status == "CANCELLED"

    svc.close()
