"""Tests for deterministic F2 research work-plan compilation."""

from irh.application.watch_plan import compile_watch_plan
from irh.contracts.canonical import ObjectKind
from irh.contracts.watch import WatchQuery, WatchQueryReason, WatchQueryResult

TOPIC = "semiconductors-chips-memory"


def _watch_queries() -> list[WatchQuery]:
    return [
        WatchQuery(
            query="A falsifier",
            reason=WatchQueryReason.THESIS_FALSIFIER,
            source_object_type=ObjectKind.THESIS,
            source_object_id="thesis-1",
            priority=30,
            sort_key="30|thesis|thesis-1|thesis_falsifier|A falsifier",
        ),
        WatchQuery(
            query="A question",
            reason=WatchQueryReason.UNRESOLVED_QUESTION,
            source_object_type=ObjectKind.QUESTION,
            source_object_id="question-1",
            priority=10,
            sort_key="10|question|question-1|unresolved_question|A question",
        ),
        WatchQuery(
            query="Missing evidence",
            reason=WatchQueryReason.EVIDENCE_GAP,
            source_object_type=ObjectKind.QUESTION,
            source_object_id="question-1",
            priority=20,
            sort_key="20|question|question-1|evidence_gap|Missing evidence",
        ),
        WatchQuery(
            query="A dependency",
            reason=WatchQueryReason.KEY_DEPENDENCY,
            source_object_type=ObjectKind.THESIS,
            source_object_id="thesis-1",
            priority=40,
            sort_key="40|thesis|thesis-1|key_dependency|A dependency",
        ),
    ]


def test_compile_watch_plan_maps_each_f1_reason_to_a_playbook() -> None:
    source = WatchQueryResult(
        status="ok",
        topic_id=TOPIC,
        state_version=7,
        queries=list(reversed(_watch_queries())),
        explanation="fixture",
    )

    result = compile_watch_plan(source)
    repeated = compile_watch_plan(source)

    assert result.status == "ok"
    assert result.topic_id == TOPIC
    assert result.state_version == 7
    assert [item.sort_key for item in result.work_items] == sorted(
        item.sort_key for item in result.work_items
    )
    assert {item.reason.value: item.research_mode.value for item in result.work_items} == {
        "unresolved_question": "fact_verification",
        "evidence_gap": "evidence_completion",
        "thesis_falsifier": "falsifier_search",
        "key_dependency": "dependency_review",
    }
    assert len({item.work_item_id for item in result.work_items}) == 4
    assert all(item.verification_steps for item in result.work_items)
    assert all(item.completion_evidence for item in result.work_items)
    assert result.model_dump(mode="json") == repeated.model_dump(mode="json")


def test_compile_watch_plan_preserves_explainable_empty_result() -> None:
    source = WatchQueryResult(
        status="empty",
        topic_id=TOPIC,
        state_version=0,
        queries=[],
        explanation="No active watch queries.",
    )

    result = compile_watch_plan(source)

    assert result.status == "empty"
    assert result.work_items == []
    assert result.topic_id == TOPIC
    assert result.state_version == 0
    assert result.explanation
    assert result.model_json_schema()["additionalProperties"] is False
