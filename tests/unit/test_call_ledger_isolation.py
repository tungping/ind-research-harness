"""Tests for per-workspace RealCallLedger isolation and concurrent registry safety."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

import irh.infrastructure.executors.call_ledger as call_ledger
from irh.infrastructure.executors.call_ledger import (
    RealCallLedger,
    get_real_call_ledger,
    set_real_call_ledger,
)


@pytest.fixture(autouse=True)
def _reset_ledger_registry() -> object:
    with call_ledger._LEDGER_REGISTRY_LOCK:
        orig_global = call_ledger._GLOBAL_CALL_LEDGER
        orig_registry = dict(call_ledger._LEDGER_REGISTRY)
        call_ledger._GLOBAL_CALL_LEDGER = None
        call_ledger._LEDGER_REGISTRY.clear()
    try:
        yield
    finally:
        with call_ledger._LEDGER_REGISTRY_LOCK:
            call_ledger._GLOBAL_CALL_LEDGER = orig_global
            call_ledger._LEDGER_REGISTRY.clear()
            call_ledger._LEDGER_REGISTRY.update(orig_registry)


def test_two_workspaces_get_isolated_ledgers_and_independent_budgets(tmp_path: Path) -> None:
    ws_a = tmp_path / "ws_a"
    ws_b = tmp_path / "ws_b"
    ws_a.mkdir()
    ws_b.mkdir()

    ledger_a = get_real_call_ledger(workspace_path=ws_a, max_calls=10)
    slot_a = ledger_a.acquire_call_slot(
        "RESEARCH", "codex", "gpt-5.6-sol", bypass_opt_in_check=True
    )
    ledger_a.record_completion(slot_a.call_id, duration_seconds=0.1)

    # Switching to ws_b must NOT inherit ws_a's max_calls=10 or entries
    ledger_b = get_real_call_ledger(workspace_path=ws_b)
    assert ledger_b is not ledger_a
    assert ledger_b.storage_path == (ws_b / ".irh_call_ledger.json").resolve()
    assert ledger_b.max_calls == call_ledger._DEFAULT_REAL_CALL_BUDGET
    assert ledger_b.calls_count == 0
    assert ledger_b.remaining_calls == call_ledger._DEFAULT_REAL_CALL_BUDGET

    slot_b = ledger_b.acquire_call_slot(
        "BLIND_REVIEW", "cline", "test-model", bypass_opt_in_check=True
    )
    ledger_b.record_completion(slot_b.call_id, duration_seconds=0.2)

    # Re-fetching ws_a preserves ws_a's budget and entries without cross-contamination
    ledger_a_again = get_real_call_ledger(workspace_path=ws_a)
    assert ledger_a_again is ledger_a
    assert ledger_a_again.max_calls == 10
    assert ledger_a_again.calls_count == 1
    assert [e.call_id for e in ledger_a_again.entries] == [slot_a.call_id]

    ledger_b_again = get_real_call_ledger(workspace_path=ws_b)
    assert ledger_b_again is ledger_b
    assert ledger_b_again.max_calls == call_ledger._DEFAULT_REAL_CALL_BUDGET
    assert ledger_b_again.calls_count == 1
    assert [e.call_id for e in ledger_b_again.entries] == [slot_b.call_id]


def test_zero_arg_get_and_set_real_call_ledger_compatibility(tmp_path: Path) -> None:
    in_mem = get_real_call_ledger()
    assert in_mem.storage_path is None
    assert call_ledger._LEDGER_REGISTRY[None] is in_mem
    assert get_real_call_ledger() is in_mem

    custom_path = tmp_path / "custom-ledger.json"
    custom = RealCallLedger(max_calls=7, storage_path=custom_path)
    set_real_call_ledger(custom)
    assert get_real_call_ledger() is custom
    assert get_real_call_ledger(storage_path=custom_path) is custom


def test_concurrent_multi_workspace_ledger_isolation(tmp_path: Path) -> None:
    workspaces = [tmp_path / f"ws_{idx}" for idx in range(6)]
    for ws in workspaces:
        ws.mkdir()

    def _worker(task_idx: int) -> tuple[int, str, Path | None, int]:
        ws_idx = task_idx % len(workspaces)
        ws = workspaces[ws_idx]
        target_budget = 5 + ws_idx
        ledger = get_real_call_ledger(workspace_path=ws, max_calls=target_budget)
        slot = ledger.acquire_call_slot(
            "RESEARCH",
            "codex",
            f"model-{ws_idx}",
            run_id=f"run-{task_idx}",
            bypass_opt_in_check=True,
        )
        ledger.record_completion(slot.call_id, duration_seconds=0.05)
        return ws_idx, slot.call_id, ledger.storage_path, ledger.max_calls

    calls_per_ws = 3
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_worker, range(len(workspaces) * calls_per_ws)))

    by_ws: dict[int, list[str]] = {idx: [] for idx in range(len(workspaces))}
    for ws_idx, call_id, storage_path, max_calls in results:
        assert storage_path == (workspaces[ws_idx] / ".irh_call_ledger.json").resolve()
        assert max_calls == 5 + ws_idx
        by_ws[ws_idx].append(call_id)

    for ws_idx, ws in enumerate(workspaces):
        ledger = get_real_call_ledger(workspace_path=ws)
        assert ledger.max_calls == 5 + ws_idx
        assert ledger.calls_count == calls_per_ws
        assert {e.call_id for e in ledger.entries} == set(by_ws[ws_idx])
