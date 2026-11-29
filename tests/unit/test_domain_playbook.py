"""Tests for the explicit semiconductor domain playbook."""

from __future__ import annotations

from irh.application.domain_playbook import compile_domain_playbook
from irh.contracts.canonical import ObjectKind
from irh.contracts.domain_playbook import DomainCheckCategory
from irh.contracts.watch import WatchPlanResult, WatchQueryReason, WatchResearchMode, WatchWorkItem

TOPIC = "semiconductors-chips-memory"


def _watch_plan() -> WatchPlanResult:
    items = []
    for index, mode in enumerate(WatchResearchMode, start=1):
        items.append(
            WatchWorkItem(
                work_item_id=f"watch-item-{index:024x}",
                query=f"Query {index}",
                reason=WatchQueryReason(list(WatchQueryReason)[index - 1]),
                source_object_type=ObjectKind.CLAIM,
                source_object_id=f"claim-{index}",
                priority=index,
                sort_key=f"{index:02d}|claim|claim-{index}|{mode.value}|Query {index}",
                research_mode=mode,
                verification_steps=[f"F2 verification step {index}", f"F2 scope {index}"],
                completion_evidence=[f"F2 evidence {index}", f"F2 disposition {index}"],
            )
        )
    return WatchPlanResult(
        status="ok",
        topic_id=TOPIC,
        state_version=11,
        work_items=list(reversed(items)),
        explanation="fixture",
    )


def test_compile_domain_playbook_maps_all_f2_modes_without_truth_scoring() -> None:
    source = _watch_plan()

    result = compile_domain_playbook(source, domain="semiconductor")
    repeated = compile_domain_playbook(source, domain="semiconductor")

    assert result.status == "ok"
    assert result.domain == "semiconductor"
    assert result.playbook_id == "semiconductor-research"
    assert result.playbook_version == "semiconductor-v0.3.0"
    assert [item.work_item_id for item in result.items] == [
        f"watch-item-{index:024x}" for index in range(1, 5)
    ]
    assert {item.research_mode for item in result.items} == set(WatchResearchMode)
    assert all(item.playbook_version == "semiconductor-v0.3.0" for item in result.items)
    assert all(len(item.checks) == 5 for item in result.items)
    assert {check.category for item in result.items for check in item.checks} == set(
        DomainCheckCategory
    )
    assert all(
        check.instruction and check.completion_evidence
        for item in result.items
        for check in item.checks
    )
    assert [
        (item.source_object_id, item.verification_steps, item.completion_evidence)
        for item in result.items
    ] == [
        (
            f"claim-{index}",
            [f"F2 verification step {index}", f"F2 scope {index}"],
            [f"F2 evidence {index}", f"F2 disposition {index}"],
        )
        for index in range(1, 5)
    ]
    assert "score" not in result.model_dump(mode="json")
    assert result.model_dump(mode="json") == repeated.model_dump(mode="json")


def test_compile_domain_playbook_explains_empty_and_unsupported_domains() -> None:
    empty = WatchPlanResult(
        status="empty",
        topic_id=TOPIC,
        state_version=0,
        work_items=[],
        explanation="No F2 work items.",
    )

    empty_result = compile_domain_playbook(empty, domain="semiconductor")
    unsupported_result = compile_domain_playbook(empty, domain="pharmaceutical")

    assert empty_result.status == "empty"
    assert empty_result.items == []
    assert "No F2" in empty_result.explanation
    assert unsupported_result.status == "unsupported"
    assert unsupported_result.items == []
    assert "not supported" in unsupported_result.explanation
    assert unsupported_result.model_json_schema()["additionalProperties"] is False
