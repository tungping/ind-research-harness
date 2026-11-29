"""Integration tests for the W4 batch authority and downstream boundary."""

from __future__ import annotations

import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, cast

import pytest

from irh.application.batch import (
    BatchProcessor,
    ControlledRunnerTriageDispatcher,
    DownstreamDispatchRejected,
    DownstreamDispatchUnknown,
)
from irh.application.runner import ControlledRunner
from irh.application.workspace import init_workspace
from irh.contracts.automation import AutomationSchedule, FetchResultClass, ScheduledWindow
from irh.contracts.batch import (
    BatchInput,
    BatchItemState,
    BatchQuota,
    BatchStatus,
    ProvenanceRelation,
    TriageDispatchState,
    TriageRecord,
)
from irh.domain.common import IdFactory, WorkspaceMode
from irh.infrastructure.artifacts.store import ArtifactStore
from irh.infrastructure.persistence.automation_repository import SqlAlchemyAutomationRepository
from irh.ports.automation import AutomationConflictError
from irh.ports.clock import SimulatedClock

TIMESTAMP = "2026-09-13T00:00:00+00:00"


def _workspace(tmp_path: Path, name: str = "workspace") -> tuple[Path, SimulatedClock]:
    workspace = tmp_path / name
    clock = SimulatedClock(TIMESTAMP)
    init_workspace(workspace, mode=WorkspaceMode.FIXTURE, clock=clock)
    repository = SqlAlchemyAutomationRepository(workspace)
    repository.create_schedule(
        AutomationSchedule(schedule_id="schedule-1", topic_id="topic-1", trigger_rule="0 * * * *")
    )
    repository.create_window(
        ScheduledWindow(
            window_id="window-1",
            schedule_id="schedule-1",
            scheduled_for_utc=TIMESTAMP,
            idempotency_key="window-key-1",
            policy_version="1.0",
        )
    )
    repository.close()
    return workspace, clock


def _second_window(workspace: Path) -> None:
    repository = SqlAlchemyAutomationRepository(workspace)
    repository.create_window(
        ScheduledWindow(
            window_id="window-2",
            schedule_id="schedule-1",
            scheduled_for_utc="2026-09-14T00:00:00+00:00",
            idempotency_key="window-key-2",
            policy_version="1.0",
        )
    )
    repository.close()


def _add_window(workspace: Path, window_id: str, scheduled_for_utc: str) -> None:
    repository = SqlAlchemyAutomationRepository(workspace)
    repository.create_window(
        ScheduledWindow(
            window_id=window_id,
            schedule_id="schedule-1",
            scheduled_for_utc=scheduled_for_utc,
            idempotency_key=f"window-key-{window_id}",
            policy_version="1.0",
        )
    )
    repository.close()


def _item(
    source_id: str,
    url: str,
    text: str,
    raw: bytes,
    *,
    title: str = "Update",
    publisher: str | None = None,
    published_at: str = "2026-09-12T00:00:00+00:00",
    locator: str = "body",
    canonical_link: str | None = None,
    attribution_source_id: str | None = None,
    result_class: FetchResultClass = FetchResultClass.SUCCESS,
    error_code: str | None = None,
    active_seconds: int = 0,
) -> BatchInput:
    return BatchInput(
        source_id=source_id,
        publisher=publisher or source_id,
        source_type="html",
        url=url,
        title=title,
        extracted_text=text,
        raw_content=raw,
        locator=locator,
        published_at=published_at,
        canonical_link=canonical_link,
        attribution_source_id=attribution_source_id,
        result_class=result_class,
        error_code=error_code,
        active_seconds=active_seconds,
    )


def test_exact_duplicate_reuses_artifacts_and_preserves_provenance(tmp_path: Path) -> None:
    workspace, clock = _workspace(tmp_path)
    processor = BatchProcessor(workspace, clock=clock)
    text = "Micron reported revenue growth and higher HBM shipments."
    result = processor.process_batch(
        "batch-1",
        "window-1",
        [
            _item("source-a", "https://example.com/a#fragment", text, b"same-raw"),
            _item("source-b", "https://example.org/b", text, b"same-raw"),
        ],
    )

    assert result.batch.status is BatchStatus.COMPLETED
    assert result.batch.exact_duplicate_count == 1
    assert result.batch.independent_source_count == 1
    assert len(result.candidates) == 1
    assert result.candidates[0].relation.value == "exact_duplicate"
    assert result.candidates[0].same_fact_asserted is False
    assert result.candidates[0].same_event_asserted is False
    assert {group.relation for group in result.provenance_groups} == {
        ProvenanceRelation.CROSS_SITE_REPOST
    }
    assert len({item.raw_artifact_hash for item in result.items}) == 1
    assert len({item.extracted_artifact_hash for item in result.items}) == 1
    assert sum(item.dedup_representative for item in result.items) == 1
    assert sum(item.state is BatchItemState.PROCESSED for item in result.items) == 1

    with sqlite3.connect(workspace / "state.sqlite3") as connection:
        assert connection.execute("SELECT COUNT(*) FROM artifacts").fetchone() == (2,)
        assert connection.execute("SELECT COUNT(*) FROM source_snapshots").fetchone() == (2,)
        assert connection.execute("SELECT COUNT(*) FROM observations").fetchone() == (2,)


def test_url_alias_and_same_url_content_update_have_distinct_traceability(tmp_path: Path) -> None:
    workspace, clock = _workspace(tmp_path)
    processor = BatchProcessor(workspace, clock=clock)
    alias_text = "The wafer capacity plan remains unchanged for this quarter."
    result = processor.process_batch(
        "batch-1",
        "window-1",
        [
            _item(
                "source-a",
                "https://EXAMPLE.com:443/story#one",
                alias_text,
                b"raw-one",
                locator="body",
            ),
            _item(
                "source-a", "https://example.com/story", alias_text, b"raw-one", locator="article"
            ),
            _item(
                "source-a",
                "https://example.com/story",
                "An unexpected decline cancelled the previous order and changed the plan.",
                b"raw-two",
                published_at="2026-09-13T00:00:00+00:00",
                locator="update",
            ),
        ],
    )
    assert len(result.items) == 3
    by_locator = {item.locator: item for item in result.items}
    assert by_locator["body"].canonical_url == by_locator["article"].canonical_url
    assert by_locator["body"].snapshot_id == by_locator["article"].snapshot_id
    assert by_locator["body"].observation_id != by_locator["article"].observation_id
    updated = by_locator["update"]
    assert updated.snapshot_id != by_locator["body"].snapshot_id
    assert result.batch.exact_duplicate_count == 1
    assert result.batch.independent_source_count == 1
    assert len(result.provenance_groups) == 3
    assert (
        next(
            group for group in result.provenance_groups if group.batch_item_id == updated.item_id
        ).relation
        is ProvenanceRelation.SAME_SITE_UPDATE
    )


def test_tracking_query_alias_preserves_material_query_parameters(tmp_path: Path) -> None:
    workspace, clock = _workspace(tmp_path)
    result = BatchProcessor(workspace, clock=clock).process_batch(
        "batch-1",
        "window-1",
        [
            _item(
                "source-a",
                "https://example.com/story?b=1&utm_source=newsletter&gclid=abc",
                "The wafer capacity plan remains unchanged.",
                b"raw",
                locator="body",
            ),
            _item(
                "source-a",
                "https://EXAMPLE.com/story?b=1&utm_campaign=launch",
                "The wafer capacity plan remains unchanged.",
                b"raw",
                locator="article",
            ),
        ],
    )
    assert len(result.items) == 2
    assert {item.canonical_url for item in result.items} == {"https://example.com/story?b=1"}
    assert {item.http_cache_identity for item in result.items} == {"https://example.com/story?b=1"}


@pytest.mark.parametrize(
    ("quota", "items", "usage_field", "reason"),
    [
        (
            BatchQuota(max_url_count=10, max_total_bytes=2, max_active_seconds=100),
            [
                _item("source-a", "https://example.com/a", "A wafer update.", b"aa"),
                _item("source-b", "https://example.org/b", "B wafer update.", b"bb"),
            ],
            "total_bytes",
            "total_bytes_quota",
        ),
        (
            BatchQuota(max_url_count=10, max_total_bytes=100, max_active_seconds=2),
            [
                _item(
                    "source-a", "https://example.com/a", "A wafer update.", b"a", active_seconds=2
                ),
                _item(
                    "source-b", "https://example.org/b", "B wafer update.", b"b", active_seconds=2
                ),
            ],
            "active_seconds",
            "active_time_quota",
        ),
    ],
)
def test_byte_and_active_quotas_defer_after_exact_boundary(
    tmp_path: Path,
    quota: BatchQuota,
    items: list[BatchInput],
    usage_field: str,
    reason: str,
) -> None:
    workspace, clock = _workspace(tmp_path)
    result = BatchProcessor(workspace, clock=clock).process_batch(
        "batch-1", "window-1", items, quotas=quota
    )
    assert result.batch.status is BatchStatus.PARTIAL
    assert getattr(result.batch, usage_field) == getattr(quota, "max_" + usage_field)
    assert sum(item.state is BatchItemState.PROCESSED for item in result.items) == 1
    deferred = [item for item in result.items if item.state is BatchItemState.DEFERRED]
    assert len(deferred) == 1
    assert deferred[0].deferred_reason == reason


def test_research_quota_defers_downstream_action_without_fake_completion(tmp_path: Path) -> None:
    workspace, clock = _workspace(tmp_path)
    result = BatchProcessor(workspace, clock=clock).process_batch(
        "batch-1",
        "window-1",
        [
            _item(
                "source-a",
                "https://example.com/a",
                "Correction happened in the morning.",
                b"a",
            ),
            _item(
                "source-b",
                "https://example.org/b",
                "Correction happened in the evening.",
                b"b",
            ),
        ],
        quotas=BatchQuota(max_downstream_research_count=1),
    )
    assert result.batch.downstream_research_count == 1
    assert sum(decision.action.value == "research" for decision in result.triage) == 1
    deferred_item_ids = {
        item.item_id for item in result.items if item.state is BatchItemState.DEFERRED
    }
    assert len(deferred_item_ids) == 1
    deferred_triage = next(
        decision for decision in result.triage if decision.batch_item_id in deferred_item_ids
    )
    assert deferred_triage.action.value == "defer"
    assert deferred_triage.dispatch_state.value == "auto_terminal"
    assert deferred_triage.rule_id == "W4-QUOTA-RESEARCH-01"
    assert "triage" in result.stage_trace[deferred_triage.batch_item_id]


def test_provenance_distinguishes_explicit_attribution_and_possible_syndication(
    tmp_path: Path,
) -> None:
    workspace, clock = _workspace(tmp_path)
    result = BatchProcessor(workspace, clock=clock).process_batch(
        "batch-1",
        "window-1",
        [
            _item(
                "source-a",
                "https://example.com/original",
                "Micron reported revenue growth and higher HBM shipments for the quarter.",
                b"original",
                canonical_link="https://origin.example/report",
                attribution_source_id="source-origin",
            ),
            _item(
                "source-b",
                "https://example.org/repost",
                "Micron reported revenue growth and higher HBM shipments for the quarter with a new outlook.",
                b"repost",
            ),
        ],
    )
    assert len(result.candidates) == 1
    assert result.candidates[0].relation.value == "near_duplicate"
    groups_by_source = {group.source_id: group for group in result.provenance_groups}
    assert groups_by_source["source-a"].relation is ProvenanceRelation.EXPLICIT_ATTRIBUTION
    assert groups_by_source["source-a"].canonical_link == "https://origin.example/report"
    assert groups_by_source["source-b"].relation is ProvenanceRelation.POSSIBLE_SYNDICATION


def test_two_workers_are_serialized_and_idempotent(tmp_path: Path) -> None:
    workspace, clock = _workspace(tmp_path)
    item = _item("source-a", "https://example.com/a", "A wafer update.", b"raw")

    def process() -> dict[str, object]:
        return (
            BatchProcessor(workspace, clock=clock)
            .process_batch("batch-1", "window-1", [item])
            .model_dump(mode="json")
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        first, second = [
            future.result() for future in (executor.submit(process), executor.submit(process))
        ]

    assert first == second
    with sqlite3.connect(workspace / "state.sqlite3") as connection:
        assert connection.execute("SELECT COUNT(*) FROM batch_runs").fetchone() == (1,)
        assert connection.execute("SELECT COUNT(*) FROM batch_items").fetchone() == (1,)
        assert connection.execute("SELECT COUNT(*) FROM triage_decisions").fetchone() == (1,)


def test_input_order_does_not_change_ids_scores_groups_or_triage(tmp_path: Path) -> None:
    items = [
        _item(
            "source-a",
            "https://example.com/a",
            "Micron reported revenue growth, higher HBM shipments, and expanded capacity for the quarter.",
            b"raw-a",
            title="Micron quarterly update",
        ),
        _item(
            "source-b",
            "https://example.org/b",
            "Micron reported revenue growth, higher HBM shipments, and expanded capacity for the quarter with a new outlook.",
            b"raw-b",
            title="Micron quarterly update",
        ),
    ]
    ws_a, clock_a = _workspace(tmp_path, "a")
    ws_b, clock_b = _workspace(tmp_path, "b")
    result_a = BatchProcessor(ws_a, clock=clock_a).process_batch("batch-1", "window-1", items)
    result_b = BatchProcessor(ws_b, clock=clock_b).process_batch(
        "batch-1", "window-1", list(reversed(items))
    )

    assert [item.model_dump(mode="json") for item in result_a.items] == [
        item.model_dump(mode="json") for item in result_b.items
    ]
    assert [candidate.model_dump(mode="json") for candidate in result_a.candidates] == [
        candidate.model_dump(mode="json") for candidate in result_b.candidates
    ]
    assert [group.model_dump(mode="json") for group in result_a.provenance_groups] == [
        group.model_dump(mode="json") for group in result_b.provenance_groups
    ]
    assert [decision.model_dump(mode="json") for decision in result_a.triage] == [
        decision.model_dump(mode="json") for decision in result_b.triage
    ]


def test_title_similar_different_fact_is_not_merged(tmp_path: Path) -> None:
    workspace, clock = _workspace(tmp_path)
    result = BatchProcessor(workspace, clock=clock).process_batch(
        "batch-1",
        "window-1",
        [
            _item(
                "source-a",
                "https://example.com/a",
                "The company cancelled an order after an unexpected decline in demand and revised its plan.",
                b"fact-a",
                title="Micron quarterly update",
            ),
            _item(
                "source-b",
                "https://example.org/b",
                "The company increased capacity after a new customer order and raised its plan for the year.",
                b"fact-b",
                title="Micron quarterly update",
            ),
        ],
    )
    assert result.candidates == []
    assert result.batch.success_count == 2
    assert result.batch.independent_source_count == 2
    assert {group.relation for group in result.provenance_groups} == {ProvenanceRelation.NONE}


def test_quota_deferred_item_is_durable_and_next_window_can_process_it(tmp_path: Path) -> None:
    workspace, clock = _workspace(tmp_path)
    items = [
        _item("source-a", "https://example.com/a", "A valid wafer update.", b"a", active_seconds=2),
        _item(
            "source-b", "https://example.org/b", "A valid capacity update.", b"b", active_seconds=2
        ),
    ]
    result = BatchProcessor(workspace, clock=clock).process_batch(
        "batch-1",
        "window-1",
        items,
        quotas=BatchQuota(max_url_count=1, max_total_bytes=100, max_active_seconds=10),
    )
    assert result.batch.status is BatchStatus.PARTIAL
    assert result.batch.url_count == 1
    assert result.batch.deferred_count == 1
    deferred = next(item for item in result.items if item.state is BatchItemState.DEFERRED)
    assert deferred.raw_artifact_hash is None
    assert deferred.snapshot_id is None
    assert deferred.observation_id is None

    _second_window(workspace)
    resumed = BatchProcessor(workspace, clock=clock).process_batch(
        "batch-2",
        "window-2",
        [items[1]],
        quotas=BatchQuota(max_url_count=1, max_total_bytes=100, max_active_seconds=10),
    )
    assert resumed.batch.status is BatchStatus.COMPLETED
    assert resumed.batch.deferred_count == 0
    assert resumed.items[0].state is BatchItemState.PROCESSED


def test_statuses_distinguish_empty_no_change_partial_and_all_failed(tmp_path: Path) -> None:
    workspace, clock = _workspace(tmp_path)
    processor = BatchProcessor(workspace, clock=clock)
    assert processor.process_batch("empty", "window-1", []).batch.status is BatchStatus.EMPTY

    no_change = processor.process_batch(
        "empty",
        "window-1",
        [
            _item(
                "source-a",
                "https://example.com/304",
                "",
                b"",
                result_class=FetchResultClass.NO_CHANGE,
            )
        ],
    )
    assert no_change.batch.status is BatchStatus.NO_CHANGE

    _second_window(workspace)
    failed = BatchProcessor(workspace, clock=clock).process_batch(
        "failed",
        "window-2",
        [
            _item(
                "source-a",
                "https://example.com/fail",
                "",
                b"",
                result_class=FetchResultClass.FAILED,
                error_code="timeout",
            )
        ],
    )
    assert failed.batch.status is BatchStatus.FAILED

    _workspace_window = SqlAlchemyAutomationRepository(workspace)
    _workspace_window.create_window(
        ScheduledWindow(
            window_id="window-3",
            schedule_id="schedule-1",
            scheduled_for_utc="2026-09-15T00:00:00+00:00",
            idempotency_key="window-key-3",
            policy_version="1.0",
        )
    )
    _workspace_window.close()
    partial = BatchProcessor(workspace, clock=clock).process_batch(
        "partial",
        "window-3",
        [
            _item("source-a", "https://example.com/ok", "A wafer update.", b"ok"),
            _item(
                "source-b",
                "https://example.org/fail",
                "",
                b"",
                result_class=FetchResultClass.FAILED,
                error_code="denied",
            ),
        ],
    )
    assert partial.batch.status is BatchStatus.PARTIAL
    assert partial.batch.success_count == 1
    assert partial.batch.failed_count == 1


def test_batch_mutation_rolls_back_on_failpoint(tmp_path: Path) -> None:
    workspace, clock = _workspace(tmp_path)

    def failpoint(name: str) -> None:
        if name == "before_commit":
            raise RuntimeError("injected crash")

    processor = BatchProcessor(workspace, clock=clock, failpoint=failpoint)
    with pytest.raises(RuntimeError, match="injected crash"):
        processor.process_batch(
            "batch-1",
            "window-1",
            [_item("source-a", "https://example.com/a", "A wafer update.", b"raw")],
        )
    with sqlite3.connect(workspace / "state.sqlite3") as connection:
        assert connection.execute("SELECT COUNT(*) FROM batch_runs").fetchone() == (0,)
        assert connection.execute("SELECT COUNT(*) FROM batch_items").fetchone() == (0,)
        assert connection.execute("SELECT COUNT(*) FROM observations").fetchone() == (0,)


class _Dispatcher:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def dispatch(self, workspace_path: Path, triage: TriageRecord) -> str:
        del workspace_path
        item_id = triage.batch_item_id
        self.calls.append(item_id)
        return f"downstream-{item_id}"


class _RejectingDispatcher:
    def dispatch(self, workspace_path: Path, triage: TriageRecord) -> str:
        del workspace_path, triage
        raise DownstreamDispatchRejected("downstream unavailable")


def test_research_triage_uses_narrow_dispatcher_once(tmp_path: Path) -> None:
    workspace, clock = _workspace(tmp_path)
    dispatcher = _Dispatcher()
    processor = BatchProcessor(workspace, clock=clock, triage_dispatcher=dispatcher)
    item = _item(
        "source-a",
        "https://example.com/correction",
        "Correction: the shipment was withdrawn after a restatement.",
        b"raw",
    )
    first = processor.process_batch("batch-1", "window-1", [item])
    second = processor.process_batch("batch-1", "window-1", [item])
    assert first.triage[0].action.value == "research"
    assert first.triage[0].dispatch_state.value == "dispatched"
    assert second.triage[0].dispatch_state.value == "dispatched"
    assert len(dispatcher.calls) == 1


def test_downstream_rejection_is_durable_and_not_auto_terminal(tmp_path: Path) -> None:
    workspace, clock = _workspace(tmp_path)
    result = BatchProcessor(
        workspace, clock=clock, triage_dispatcher=_RejectingDispatcher()
    ).process_batch(
        "batch-1",
        "window-1",
        [_item("source-a", "https://example.com/correction", "Correction was withdrawn.", b"raw")],
    )
    assert result.triage[0].action.value == "research"
    assert result.triage[0].dispatch_state.value == "rejected"
    assert result.triage[0].downstream_run_id is None
    assert "downstream dispatch rejected" in result.triage[0].reason


def test_triage_rule_version_drift_fails_closed(tmp_path: Path) -> None:
    workspace, clock = _workspace(tmp_path)
    processor = BatchProcessor(workspace, clock=clock)
    result = processor.process_batch(
        "batch-1",
        "window-1",
        [_item("source-a", "https://example.com/a", "A wafer update.", b"raw")],
    )
    item_id = result.items[0].item_id
    observation_id = result.items[0].observation_id
    assert observation_id is not None
    with sqlite3.connect(workspace / "state.sqlite3") as connection:
        connection.execute(
            "UPDATE triage_decisions SET rule_version = 'old-version' WHERE batch_item_id = ?",
            (item_id,),
        )
        connection.commit()
    with pytest.raises(AutomationConflictError, match="version drift"):
        processor.process_batch(
            "batch-1",
            "window-1",
            [_item("source-a", "https://example.com/a", "A wafer update.", b"raw")],
        )


def test_exact_component_has_one_representative_and_cross_batch_replay_is_no_change(
    tmp_path: Path,
) -> None:
    workspace, clock = _workspace(tmp_path)
    dispatcher = _Dispatcher()
    item_a = _item(
        "source-a",
        "https://example.com/correction-a",
        "Correction: the shipment was withdrawn after a restatement.",
        b"same-raw",
    )
    item_b = _item(
        "source-b",
        "https://example.org/correction-b",
        "Correction: the shipment was withdrawn after a restatement.",
        b"same-raw",
    )
    first = BatchProcessor(workspace, clock=clock, triage_dispatcher=dispatcher).process_batch(
        "batch-1", "window-1", [item_a, item_b]
    )
    assert first.batch.status is BatchStatus.COMPLETED
    assert first.batch.success_count == 1
    assert first.batch.exact_duplicate_count == 1
    assert first.batch.independent_source_count == 1
    assert len(first.triage) == 1
    assert len(dispatcher.calls) == 1

    _second_window(workspace)
    second = BatchProcessor(workspace, clock=clock, triage_dispatcher=dispatcher).process_batch(
        "batch-2", "window-2", [item_b]
    )
    assert second.batch.status is BatchStatus.NO_CHANGE
    assert second.batch.exact_duplicate_count == 1
    assert second.batch.independent_source_count == 0
    assert second.items[0].state is BatchItemState.EXACT_DUPLICATE
    assert second.items[0].dedup_representative is False
    assert second.triage == []
    assert len(dispatcher.calls) == 1


def test_historical_singleton_remains_representative_when_later_duplicate_sorts_first(
    tmp_path: Path,
) -> None:
    workspace, clock = _workspace(tmp_path)
    dispatcher = _Dispatcher()
    item_z = _item(
        "source-z",
        "https://example.com/correction-z",
        "Correction was withdrawn.",
        b"same-raw",
    )
    item_a = _item(
        "source-a",
        "https://example.org/correction-a",
        "Correction was withdrawn.",
        b"same-raw",
    )
    first = BatchProcessor(workspace, clock=clock, triage_dispatcher=dispatcher).process_batch(
        "batch-1", "window-1", [item_z]
    )
    assert first.items[0].dedup_representative is True
    _second_window(workspace)
    second = BatchProcessor(workspace, clock=clock, triage_dispatcher=dispatcher).process_batch(
        "batch-2", "window-2", [item_a]
    )
    assert second.items[0].state is BatchItemState.EXACT_DUPLICATE
    assert second.items[0].dedup_representative is False
    assert second.triage == []
    assert len(dispatcher.calls) == 1


def test_candidate_pair_direction_is_stable_across_batch_replay(tmp_path: Path) -> None:
    workspace, clock = _workspace(tmp_path)
    item_a = _item("source-a", "https://example.com/a", "shared", b"same")
    item_b = _item("source-b", "https://example.org/b", "shared", b"same")
    first = BatchProcessor(workspace, clock=clock).process_batch("batch-1", "window-1", [item_a])
    _second_window(workspace)
    second = BatchProcessor(workspace, clock=clock).process_batch("batch-2", "window-2", [item_b])
    candidate = second.candidates[0]
    assert candidate.batch_item_id < candidate.matched_item_id
    assert (candidate.batch_item_id, candidate.matched_item_id) == tuple(
        sorted((first.items[0].item_id, second.items[0].item_id))
    )
    replay = BatchProcessor(workspace, clock=clock).process_batch("batch-1", "window-1", [item_a])
    assert replay.candidates[0].candidate_id == candidate.candidate_id
    assert replay.candidates[0].batch_item_id < replay.candidates[0].matched_item_id


def test_candidate_group_recomputes_full_connected_component(tmp_path: Path) -> None:
    workspace, clock = _workspace(tmp_path)
    text_a = (
        "Micron reported revenue growth, higher HBM shipments, and expanded capacity "
        "for the quarter."
    )
    text_b = text_a + " with a new outlook."
    text_c = text_a + " with new outlook and pricing."
    item_a = _item("source-a", "https://example.com/a", text_a, b"raw-a")
    item_b = _item("source-b", "https://example.org/b", text_b, b"raw-b")
    item_c = _item("source-c", "https://example.net/c", text_c, b"raw-c")
    first = BatchProcessor(workspace, clock=clock).process_batch("batch-1", "window-1", [item_a])
    _second_window(workspace)
    second = BatchProcessor(workspace, clock=clock).process_batch("batch-2", "window-2", [item_b])
    assert len(second.candidates) == 1
    first_group = second.candidates[0].candidate_group_id
    _add_window(workspace, "window-3", "2026-09-15T00:00:00+00:00")
    third = BatchProcessor(workspace, clock=clock).process_batch("batch-3", "window-3", [item_c])
    assert len(third.candidates) == 2
    assert first_group not in {candidate.candidate_group_id for candidate in third.candidates}
    with sqlite3.connect(workspace / "state.sqlite3") as connection:
        groups = {
            (row[0], row[1]): row[2]
            for row in connection.execute(
                "SELECT batch_item_id, matched_item_id, candidate_group_id FROM dedup_candidates"
            )
        }
    assert len(set(groups.values())) == 1
    assert set(groups) == {
        tuple(sorted((first.items[0].item_id, second.items[0].item_id))),
        tuple(sorted((first.items[0].item_id, third.items[0].item_id))),
        tuple(sorted((second.items[0].item_id, third.items[0].item_id))),
    }


def test_batch_dedup_policy_is_persisted_and_mismatch_fails_closed(tmp_path: Path) -> None:
    workspace, clock = _workspace(tmp_path)
    item = _item("source-a", "https://example.com/a", "A wafer update.", b"raw")
    first = BatchProcessor(workspace, clock=clock).process_batch("batch-1", "window-1", [item])
    before = (
        sqlite3.connect(workspace / "state.sqlite3")
        .execute("SELECT COUNT(*), COUNT(*) FROM batch_items, artifacts")
        .fetchone()
    )
    with pytest.raises(AutomationConflictError, match="deduplication policy"):
        BatchProcessor(workspace, clock=clock, near_duplicate_threshold=0.1).process_batch(
            "batch-1", "window-1", [item]
        )
    with sqlite3.connect(workspace / "state.sqlite3") as connection:
        after = connection.execute(
            "SELECT COUNT(*), COUNT(*) FROM batch_items, artifacts"
        ).fetchone()
        policy = connection.execute(
            "SELECT dedup_threshold, dedup_ngram_size, dedup_policy_digest "
            "FROM batch_runs WHERE batch_id = 'batch-1'"
        ).fetchone()
    assert before == after
    assert policy == (
        first.batch.dedup_policy.threshold,
        first.batch.dedup_policy.ngram_size,
        first.batch.dedup_policy.compute_hash(),
    )


def test_real_controlled_runner_adapter_creates_one_ready_contract(tmp_path: Path) -> None:
    workspace, clock = _workspace(tmp_path)
    processor = BatchProcessor(
        workspace, clock=clock, triage_dispatcher=ControlledRunnerTriageDispatcher()
    )
    item = _item(
        "source-a",
        "https://example.com/correction",
        "Correction: the shipment was withdrawn after a restatement.",
        b"raw",
    )
    first = processor.process_batch("batch-1", "window-1", [item])
    second = processor.process_batch("batch-1", "window-1", [item])
    assert first.triage[0].dispatch_state is TriageDispatchState.DISPATCHED
    assert second.triage[0].dispatch_state is TriageDispatchState.DISPATCHED
    assert first.triage[0].downstream_run_id == second.triage[0].downstream_run_id
    with sqlite3.connect(workspace / "state.sqlite3") as connection:
        assert connection.execute("SELECT COUNT(*) FROM runs").fetchone() == (1,)
        assert connection.execute("SELECT COUNT(*) FROM contracts").fetchone() == (1,)
        contract_json = connection.execute(
            "SELECT payload_json FROM run_records WHERE record_kind = 'research_contract'"
        ).fetchone()[0]
    contract = json.loads(contract_json)
    assert contract["permitted_source_ids"] == ["source-a"]
    assert len(contract["permitted_artifact_hashes"]) == 2
    assert contract["budget"]["max_external_calls"] == 0


def test_real_controlled_runner_adapter_is_idempotent_across_two_workers(
    tmp_path: Path,
) -> None:
    workspace, clock = _workspace(tmp_path)
    item = _item(
        "source-a",
        "https://example.com/correction",
        "Correction: the shipment was withdrawn after a restatement.",
        b"raw",
    )

    def process() -> str:
        result = BatchProcessor(
            workspace,
            clock=clock,
            triage_dispatcher=ControlledRunnerTriageDispatcher(),
        ).process_batch("batch-1", "window-1", [item])
        return result.triage[0].downstream_run_id or ""

    with ThreadPoolExecutor(max_workers=2) as executor:
        run_ids = [
            future.result() for future in (executor.submit(process), executor.submit(process))
        ]
    assert run_ids[0] == run_ids[1]
    with sqlite3.connect(workspace / "state.sqlite3") as connection:
        assert connection.execute("SELECT COUNT(*) FROM runs").fetchone() == (1,)
        assert connection.execute("SELECT COUNT(*) FROM contracts").fetchone() == (1,)


class _CountingUnknownDispatcher:
    def __init__(self, *, error: Exception | None = None) -> None:
        self.calls = 0
        self.error = error

    def dispatch(self, workspace_path: Path, triage: TriageRecord) -> str:
        del workspace_path, triage
        self.calls += 1
        if self.error is not None:
            raise self.error
        return f"downstream-{self.calls}"


def test_dispatch_failpoints_leave_recoverable_states_without_duplicate_calls(
    tmp_path: Path,
) -> None:
    for fail_name, expected_state, expected_calls_after_retry in (
        ("before_dispatch_call", TriageDispatchState.PENDING_DOWNSTREAM, 1),
        (
            "after_dispatch_accept_before_local_update",
            TriageDispatchState.PENDING_RECONCILIATION,
            1,
        ),
        ("after_dispatch_local_update", TriageDispatchState.DISPATCHED, 1),
    ):
        workspace, clock = _workspace(tmp_path, fail_name)
        dispatcher = _CountingUnknownDispatcher()
        failed_once = {"value": False}

        def failpoint(
            name: str, target: str = fail_name, fired: dict[str, bool] = failed_once
        ) -> None:
            if name == target and not fired["value"]:
                fired["value"] = True
                raise RuntimeError(f"crash at {name}")

        processor = BatchProcessor(
            workspace, clock=clock, triage_dispatcher=dispatcher, failpoint=failpoint
        )
        item = _item(
            "source-a",
            "https://example.com/correction",
            "Correction was withdrawn.",
            b"raw",
        )
        if fail_name == "before_dispatch_call":
            with pytest.raises(RuntimeError, match="before_dispatch_call"):
                processor.process_batch("batch-1", "window-1", [item])
        else:
            with pytest.raises(RuntimeError, match=fail_name):
                processor.process_batch("batch-1", "window-1", [item])
            with sqlite3.connect(workspace / "state.sqlite3") as connection:
                state = connection.execute(
                    "SELECT dispatch_state FROM triage_decisions"
                ).fetchone()[0]
            assert state == expected_state.value
            retry = BatchProcessor(
                workspace, clock=clock, triage_dispatcher=dispatcher
            ).process_batch("batch-1", "window-1", [item])
            expected_retry_state = (
                TriageDispatchState.PENDING_RECONCILIATION
                if expected_state is TriageDispatchState.PENDING_RECONCILIATION
                else TriageDispatchState.DISPATCHED
            )
            assert retry.triage[0].dispatch_state is expected_retry_state
            assert dispatcher.calls == expected_calls_after_retry


def test_generic_dispatch_error_is_pending_reconciliation_and_explicit_unknown_is_recoverable(
    tmp_path: Path,
) -> None:
    workspace, clock = _workspace(tmp_path)
    dispatcher = _CountingUnknownDispatcher(error=RuntimeError("transport lost"))
    item = _item("source-a", "https://example.com/correction", "Correction failed.", b"raw")
    result = BatchProcessor(workspace, clock=clock, triage_dispatcher=dispatcher).process_batch(
        "batch-1", "window-1", [item]
    )
    assert result.triage[0].dispatch_state is TriageDispatchState.PENDING_RECONCILIATION
    assert dispatcher.calls == 1

    unknown = _CountingUnknownDispatcher(
        error=DownstreamDispatchUnknown("ack lost", downstream_run_id="known-run")
    )
    second = BatchProcessor(workspace, clock=clock, triage_dispatcher=unknown).process_batch(
        "batch-1", "window-1", [item]
    )
    assert second.triage[0].dispatch_state is TriageDispatchState.PENDING_RECONCILIATION
    assert second.triage[0].downstream_run_id is None
    assert unknown.calls == 0


def test_pending_reconciliation_never_replays_normal_dispatch(tmp_path: Path) -> None:
    workspace, clock = _workspace(tmp_path)
    dispatcher = _CountingUnknownDispatcher(
        error=DownstreamDispatchUnknown("ack lost", downstream_run_id="known-run")
    )
    item = _item("source-a", "https://example.com/correction", "Correction failed.", b"raw")
    first = BatchProcessor(workspace, clock=clock, triage_dispatcher=dispatcher).process_batch(
        "batch-1", "window-1", [item]
    )
    assert first.triage[0].dispatch_state is TriageDispatchState.PENDING_RECONCILIATION
    assert first.triage[0].downstream_run_id == "known-run"
    assert dispatcher.calls == 1

    retry = BatchProcessor(workspace, clock=clock, triage_dispatcher=dispatcher).process_batch(
        "batch-1", "window-1", [item]
    )
    assert retry.triage[0].dispatch_state is TriageDispatchState.PENDING_RECONCILIATION
    assert retry.triage[0].downstream_run_id == "known-run"
    assert dispatcher.calls == 1


def test_expired_dispatch_claim_requires_reconciliation_without_replay(tmp_path: Path) -> None:
    workspace, clock = _workspace(tmp_path)
    item = _item("source-a", "https://example.com/correction", "Correction failed.", b"raw")
    pending = BatchProcessor(workspace, clock=clock).process_batch("batch-1", "window-1", [item])
    decision_id = pending.triage[0].decision_id
    with sqlite3.connect(workspace / "state.sqlite3") as connection:
        connection.execute(
            "UPDATE triage_decisions SET dispatch_state = ?, dispatch_claim_token = ?, "
            "dispatch_claimed_at = ?, dispatch_lease_expires_at = ? WHERE decision_id = ?",
            (
                TriageDispatchState.DISPATCHING.value,
                "abandoned-claim",
                "2026-09-12T23:00:00+00:00",
                "2026-09-12T23:05:00+00:00",
                decision_id,
            ),
        )
        connection.commit()

    dispatcher = _CountingUnknownDispatcher()
    result = BatchProcessor(
        workspace,
        clock=clock,
        triage_dispatcher=dispatcher,
    ).process_batch("batch-1", "window-1", [item])
    assert result.triage[0].dispatch_state is TriageDispatchState.PENDING_RECONCILIATION
    assert "claim expired" in result.triage[0].reason
    assert dispatcher.calls == 0


def test_dispatch_claim_prevents_two_workers_from_double_calling_external_dispatch(
    tmp_path: Path,
) -> None:
    workspace, clock = _workspace(tmp_path)
    dispatcher = _CountingUnknownDispatcher()
    claim_boundary = threading.Barrier(2)

    def failpoint(name: str) -> None:
        if name == "before_dispatch_claim":
            claim_boundary.wait(timeout=5)

    def process() -> TriageDispatchState:
        result = BatchProcessor(
            workspace,
            clock=clock,
            triage_dispatcher=dispatcher,
            failpoint=failpoint,
        ).process_batch(
            "batch-1",
            "window-1",
            [_item("source-a", "https://example.com/correction", "Correction failed.", b"raw")],
        )
        return result.triage[0].dispatch_state

    with ThreadPoolExecutor(max_workers=2) as executor:
        states = [
            future.result() for future in (executor.submit(process), executor.submit(process))
        ]

    assert dispatcher.calls == 1
    assert TriageDispatchState.DISPATCHED in states
    with sqlite3.connect(workspace / "state.sqlite3") as connection:
        assert connection.execute("SELECT COUNT(*) FROM triage_decisions").fetchone() == (1,)
        assert connection.execute("SELECT dispatch_state FROM triage_decisions").fetchone() == (
            TriageDispatchState.DISPATCHED.value,
        )


def test_stable_run_id_collision_with_incompatible_contract_fails_closed(tmp_path: Path) -> None:
    workspace, clock = _workspace(tmp_path)
    item = _item(
        "source-a",
        "https://example.com/correction",
        "Correction: the shipment was withdrawn after a restatement.",
        b"raw",
    )
    pending = BatchProcessor(workspace, clock=clock).process_batch("batch-1", "window-1", [item])
    triage = pending.triage[0]
    stable_run_id = IdFactory.make_id(
        WorkspaceMode.FIXTURE,
        seed=f"w4-downstream-run:{triage.dispatch_key}",
    )
    runner = ControlledRunner(workspace, clock=clock)
    runner.create_run(
        question="UNRELATED PREEXISTING CONTRACT",
        purpose="unrelated preexisting contract",
        run_id=stable_run_id,
    )
    runner.close()

    result = BatchProcessor(
        workspace,
        clock=clock,
        triage_dispatcher=ControlledRunnerTriageDispatcher(),
    ).process_batch("batch-1", "window-1", [item])
    assert result.triage[0].dispatch_state is TriageDispatchState.REJECTED
    assert "incompatible handoff" in result.triage[0].reason
    with sqlite3.connect(workspace / "state.sqlite3") as connection:
        assert connection.execute("SELECT COUNT(*) FROM runs").fetchone() == (1,)
        assert connection.execute("SELECT COUNT(*) FROM contracts").fetchone() == (1,)


@pytest.mark.parametrize(
    ("column", "tampered_value"),
    [
        ("base_state_version", 999),
        ("policy_id", "tampered-policy"),
        ("schema_version", "tampered-schema"),
    ],
)
def test_stable_handoff_rejects_tampered_contract_row_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    column: str,
    tampered_value: int | str,
) -> None:
    workspace, clock = _workspace(tmp_path)
    item = _item(
        "source-a",
        "https://example.com/correction",
        "Correction: the shipment was withdrawn after a restatement.",
        b"raw",
    )
    adapter = ControlledRunnerTriageDispatcher()
    first = BatchProcessor(workspace, clock=clock, triage_dispatcher=adapter).process_batch(
        "batch-1", "window-1", [item]
    )
    assert first.triage[0].dispatch_state is TriageDispatchState.DISPATCHED
    decision_id = first.triage[0].decision_id

    with sqlite3.connect(workspace / "state.sqlite3") as connection:
        before_counts = connection.execute(
            "SELECT (SELECT COUNT(*) FROM runs), "
            "(SELECT COUNT(*) FROM contracts), "
            "(SELECT COUNT(*) FROM run_records)"
        ).fetchone()
        connection.execute(
            f"UPDATE contracts SET {column} = ? WHERE run_id = ?",
            (tampered_value, first.triage[0].downstream_run_id),
        )
        connection.execute(
            "UPDATE triage_decisions SET dispatch_state = ?, downstream_run_id = NULL "
            "WHERE decision_id = ?",
            (TriageDispatchState.PENDING_DOWNSTREAM.value, decision_id),
        )
        connection.commit()

    create_run_calls: list[bool] = []

    def forbidden_create_run(*args: object, **kwargs: object) -> None:
        del args, kwargs
        create_run_calls.append(True)
        raise AssertionError("incompatible handoff must not create a new downstream run")

    monkeypatch.setattr(ControlledRunner, "create_run", forbidden_create_run)
    result = BatchProcessor(
        workspace,
        clock=clock,
        triage_dispatcher=adapter,
    ).process_batch("batch-1", "window-1", [item])

    assert result.triage[0].dispatch_state is TriageDispatchState.REJECTED
    assert "incompatible handoff" in result.triage[0].reason
    assert create_run_calls == []
    with sqlite3.connect(workspace / "state.sqlite3") as connection:
        after_counts = connection.execute(
            "SELECT (SELECT COUNT(*) FROM runs), "
            "(SELECT COUNT(*) FROM contracts), "
            "(SELECT COUNT(*) FROM run_records)"
        ).fetchone()
    assert after_counts == before_counts


@pytest.mark.parametrize("conflict_kind", ["contract", "research_contract"])
def test_stable_handoff_rejects_ambiguous_contract_association(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    conflict_kind: str,
) -> None:
    workspace, clock = _workspace(tmp_path)
    item = _item(
        "source-a",
        "https://example.com/correction",
        "Correction: the shipment was withdrawn after a restatement.",
        b"raw",
    )
    adapter = ControlledRunnerTriageDispatcher()
    first = BatchProcessor(workspace, clock=clock, triage_dispatcher=adapter).process_batch(
        "batch-1", "window-1", [item]
    )
    assert first.triage[0].dispatch_state is TriageDispatchState.DISPATCHED
    downstream_run_id = first.triage[0].downstream_run_id
    assert downstream_run_id is not None
    decision_id = first.triage[0].decision_id

    with sqlite3.connect(workspace / "state.sqlite3") as connection:
        contract_row = connection.execute(
            "SELECT contract_id, version, run_id, base_state_version, policy_id, "
            "payload_hash, schema_version FROM contracts WHERE run_id = ?",
            (downstream_run_id,),
        ).fetchone()
        record_row = connection.execute(
            "SELECT run_id, input_digest, payload_json, created_at FROM run_records "
            "WHERE run_id = ? AND record_kind = 'research_contract'",
            (downstream_run_id,),
        ).fetchone()
        assert contract_row is not None
        assert record_row is not None
        if conflict_kind == "contract":
            connection.execute(
                "INSERT INTO contracts(contract_id, version, run_id, base_state_version, "
                "policy_id, payload_hash, schema_version) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    "conflicting-contract",
                    2,
                    contract_row[2],
                    contract_row[3],
                    contract_row[4],
                    contract_row[5],
                    contract_row[6],
                ),
            )
        else:
            connection.execute(
                "INSERT INTO run_records(record_id, run_id, record_kind, stage, attempt_no, "
                "input_digest, artifact_hash, payload_json, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "conflicting-research-contract",
                    record_row[0],
                    "research_contract",
                    "NORMALIZE",
                    2,
                    record_row[1],
                    None,
                    record_row[2],
                    record_row[3],
                ),
            )
        connection.execute(
            "UPDATE triage_decisions SET dispatch_state = ?, downstream_run_id = NULL "
            "WHERE decision_id = ?",
            (TriageDispatchState.PENDING_DOWNSTREAM.value, decision_id),
        )
        connection.commit()
        before_counts = connection.execute(
            "SELECT (SELECT COUNT(*) FROM runs), "
            "(SELECT COUNT(*) FROM contracts), "
            "(SELECT COUNT(*) FROM run_records)"
        ).fetchone()

    create_run_calls: list[bool] = []

    def forbidden_create_run(*args: object, **kwargs: object) -> None:
        del args, kwargs
        create_run_calls.append(True)
        raise AssertionError("ambiguous handoff must not create a new downstream run")

    monkeypatch.setattr(ControlledRunner, "create_run", forbidden_create_run)
    result = BatchProcessor(
        workspace,
        clock=clock,
        triage_dispatcher=adapter,
    ).process_batch("batch-1", "window-1", [item])

    assert result.triage[0].dispatch_state is TriageDispatchState.REJECTED
    assert "exactly one" in result.triage[0].reason
    assert create_run_calls == []
    with sqlite3.connect(workspace / "state.sqlite3") as connection:
        after_counts = connection.execute(
            "SELECT (SELECT COUNT(*) FROM runs), "
            "(SELECT COUNT(*) FROM contracts), "
            "(SELECT COUNT(*) FROM run_records)"
        ).fetchone()
    assert after_counts == before_counts


@pytest.mark.parametrize(
    "policy_kwargs",
    [{"near_duplicate_threshold": 0.7}, {"ngram_size": 4}],
)
def test_cross_batch_dedup_policy_drift_fails_before_any_new_persistence(
    tmp_path: Path, policy_kwargs: dict[str, float | int]
) -> None:
    workspace, clock = _workspace(tmp_path)
    first = BatchProcessor(workspace, clock=clock).process_batch(
        "batch-1",
        "window-1",
        [
            _item("source-a", "https://example.com/a", "Correction was withdrawn.", b"same"),
            _item("source-b", "https://example.org/b", "Correction was withdrawn.", b"same"),
        ],
    )
    assert first.candidates
    _second_window(workspace)
    with sqlite3.connect(workspace / "state.sqlite3") as connection:
        before = connection.execute(
            "SELECT COUNT(*) FROM batch_runs, batch_items, artifacts, dedup_candidates"
        ).fetchone()

    with pytest.raises(AutomationConflictError, match="workspace deduplication policy"):
        BatchProcessor(workspace, clock=clock, **cast(Any, policy_kwargs)).process_batch(
            "batch-2",
            "window-2",
            [_item("source-c", "https://example.net/c", "A new correction.", b"new")],
        )

    with sqlite3.connect(workspace / "state.sqlite3") as connection:
        after = connection.execute(
            "SELECT COUNT(*) FROM batch_runs, batch_items, artifacts, dedup_candidates"
        ).fetchone()
        assert connection.execute(
            "SELECT COUNT(*) FROM batch_runs WHERE batch_id = 'batch-2'"
        ).fetchone() == (0,)
    assert after == before


def test_failed_batch_transaction_removes_only_new_artifact_files(tmp_path: Path) -> None:
    workspace, clock = _workspace(tmp_path)

    def failpoint(name: str) -> None:
        if name == "after_item":
            raise RuntimeError("after item crash")

    item = _item("source-a", "https://example.com/a", "A wafer update.", b"raw")
    with pytest.raises(RuntimeError, match="after item crash"):
        BatchProcessor(workspace, clock=clock, failpoint=failpoint).process_batch(
            "batch-1", "window-1", [item]
        )
    store = ArtifactStore(workspace)
    assert [path for path in store.artifacts_base.rglob("*") if path.is_file()] == []
    with sqlite3.connect(workspace / "state.sqlite3") as connection:
        assert connection.execute("SELECT COUNT(*) FROM artifacts").fetchone() == (0,)


def test_failed_batch_transaction_preserves_preexisting_shared_artifact(tmp_path: Path) -> None:
    workspace, clock = _workspace(tmp_path)
    store = ArtifactStore(workspace)
    record = store.store(b"raw")
    repository = SqlAlchemyAutomationRepository(workspace)
    repository.register_artifact(record)
    repository.close()

    def failpoint(name: str) -> None:
        if name == "before_commit":
            raise RuntimeError("before commit crash")

    item = _item("source-a", "https://example.com/a", "raw", b"raw")
    with pytest.raises(RuntimeError, match="before commit crash"):
        BatchProcessor(workspace, clock=clock, failpoint=failpoint).process_batch(
            "batch-1", "window-1", [item]
        )
    assert store.exists(record.sha256)
    with sqlite3.connect(workspace / "state.sqlite3") as connection:
        assert connection.execute("SELECT COUNT(*) FROM artifacts").fetchone() == (1,)


def test_failed_batch_transaction_cleans_one_raw_equals_extracted_file(tmp_path: Path) -> None:
    workspace, clock = _workspace(tmp_path)

    def failpoint(name: str) -> None:
        if name == "before_commit":
            raise RuntimeError("before commit crash")

    item = _item("source-a", "https://example.com/a", "raw", b"raw")
    with pytest.raises(RuntimeError, match="before commit crash"):
        BatchProcessor(workspace, clock=clock, failpoint=failpoint).process_batch(
            "batch-1", "window-1", [item]
        )
    store = ArtifactStore(workspace)
    assert [path for path in store.artifacts_base.rglob("*") if path.is_file()] == []
