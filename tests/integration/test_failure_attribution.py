"""Research failure attribution is append-only and traceable to Run evidence."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest

from irh.application.workspace import init_workspace
from irh.domain.common import WorkspaceMode
from irh.infrastructure.artifacts.store import ArtifactStore
from irh.infrastructure.persistence.database import create_sqlite_engine, get_session_factory
from irh.infrastructure.persistence.models import (
    ArtifactModel,
    ContractModel,
    RunModel,
    RunRecordModel,
)
from irh.ports.clock import SimulatedClock


@pytest.fixture
def failure_workspace(tmp_path: Path, sim_clock: SimulatedClock) -> tuple[Path, str]:
    workspace = tmp_path / "failure-workspace"
    config = init_workspace(workspace, mode=WorkspaceMode.OFFLINE, clock=sim_clock)
    executor_artifact = ArtifactStore(workspace).store(
        b"structured executor timeout evidence",
        media_type="text/plain",
        synthetic=True,
        clock=sim_clock,
    )
    engine = create_sqlite_engine(workspace / "state.sqlite3")
    session_factory = get_session_factory(engine)
    with session_factory() as session:
        session.add(
            RunModel(
                run_id="run-wp3-qa",
                kind="research",
                topic_id=config.topic_id,
                lifecycle="FINISHED",
                stage="VERIFY",
                resolution="REJECTED",
                checkpoint_version=0,
            )
        )
        session.flush()
        session.add(
            ContractModel(
                contract_id="contract-wp3-qa",
                version=1,
                run_id="run-wp3-qa",
                base_state_version=0,
                policy_id=config.policy_name,
                payload_hash="a" * 64,
                schema_version="mvp-0.1",
            )
        )
        session.add(
            ArtifactModel(
                sha256=executor_artifact.sha256,
                relative_path=executor_artifact.relative_path,
                byte_size=executor_artifact.byte_size,
                media_type=executor_artifact.media_type,
                synthetic=executor_artifact.synthetic,
                created_at=executor_artifact.created_at,
            )
        )
        session.flush()
        session.add(
            RunRecordModel(
                record_id="qa-record-wp3-1",
                run_id="run-wp3-qa",
                record_kind="qa_report",
                stage="VERIFY",
                attempt_no=1,
                input_digest="b" * 64,
                artifact_hash=None,
                payload_json=json.dumps(
                    {
                        "overall_verdict": "FAIL",
                        "checks": [
                            {
                                "rule_id": "QA-CITE-01",
                                "verdict": "FAIL",
                                "reason": "The citation does not identify a retained source.",
                            }
                        ],
                    }
                ),
                created_at=sim_clock.now_iso(),
            )
        )
        signal_records = [
            (
                "retrieval",
                "retrieval_failure",
                {
                    "outcome": "failed",
                    "result_class": "retryable",
                    "attempt_id": "attempt-source-unavailable-1",
                    "attempt_no": 1,
                    "error_code": "source_unavailable",
                    "source_id": "source-wp3-fixture",
                    "started_at": "2026-09-23T00:00:00+00:00",
                    "finished_at": "2026-09-23T00:00:01+00:00",
                },
                None,
            ),
            (
                "contract",
                "contract_validation_failure",
                {
                    "outcome": "failed",
                    "validation": "research_contract",
                    "contract_id": "contract-wp3-qa",
                    "contract_version": 1,
                    "issues": [
                        {
                            "field": "knowledge_cutoff",
                            "code": "cutoff_before_required_date",
                            "message": "The contract cutoff excludes required material.",
                        }
                    ],
                },
                None,
            ),
            (
                "executor",
                "executor_failure",
                {
                    "outcome": "failed",
                    "exception_type": "TimeoutError",
                    "error": "executor deadline exceeded",
                },
                executor_artifact.sha256,
            ),
            (
                "state",
                "state_conflict",
                {
                    "outcome": "conflict",
                    "reason_code": "state_version_cas_failed",
                    "expected_state_version": 1,
                    "actual_state_version": 2,
                },
                None,
            ),
            (
                "policy",
                "policy_gate_rejected",
                {
                    "decision": "rejected",
                    "policy_id": config.policy_name,
                    "policy_version": "1.0",
                    "rule_id": "external_api_call_limit",
                    "reason": "The requested external call exceeds the configured limit.",
                },
                None,
            ),
        ]
        session.add_all(
            [
                RunRecordModel(
                    record_id=f"{category}-record-wp3-1",
                    run_id="run-wp3-qa",
                    record_kind=record_kind,
                    stage="VERIFY",
                    attempt_no=1,
                    input_digest="c" * 64,
                    artifact_hash=artifact_sha256,
                    payload_json=json.dumps(payload),
                    created_at=sim_clock.now_iso(),
                )
                for category, record_kind, payload, artifact_sha256 in signal_records
            ]
        )
        session.add(
            RunModel(
                run_id="run-wp3-no-change",
                kind="research",
                topic_id=config.topic_id,
                lifecycle="FINISHED",
                stage="COMMIT",
                resolution="NO_CHANGE",
                checkpoint_version=0,
            )
        )
        session.commit()
    engine.dispose()
    return workspace, config.policy_name


def _qa_failure_request(policy_id: str, **overrides: object) -> dict[str, object]:
    request: dict[str, object] = {
        "failure_id": "failure-wp3-qa-1",
        "run_id": "run-wp3-qa",
        "event_kind": "failure",
        "occurred_at": "2026-09-23T00:00:00+00:00",
        "contract_id": "contract-wp3-qa",
        "contract_version": 1,
        "policy_id": policy_id,
        "policy_version": "1.0",
        "attempt_count": 2,
        "cost_amount": "0.03",
        "cost_currency": "USD",
        "primary_cause": {
            "category": "qa",
            "rationale": "The stored QA report rejected an unsupported citation.",
            "evidence_record_ids": ["qa-record-wp3-1"],
        },
        "contributing_causes": [],
        "unattributed_reason": None,
        "next_step": "Repair the rejected citation and rerun the QA gate.",
    }
    request.update(overrides)
    return request


def test_failure_record_is_traceable_and_denominator_recomputes(
    failure_workspace: tuple[Path, str], sim_clock: SimulatedClock
) -> None:
    from irh.application.failure_attribution import FailureAttributionLedger
    from irh.contracts.failure_attribution import FailureAttributionRequest

    workspace, policy_id = failure_workspace
    ledger = FailureAttributionLedger(workspace, clock=sim_clock)
    try:
        record = ledger.record(
            FailureAttributionRequest.model_validate(_qa_failure_request(policy_id))
        )

        view = ledger.read_run("run-wp3-qa")
        assert view.run_resolution == "REJECTED"
        assert len(view.records) == 1
        assert record.failure_id == "failure-wp3-qa-1"
        assert record.primary_cause is not None
        assert record.primary_cause.category.value == "qa"
        assert record.primary_cause.evidence_record_ids == ["qa-record-wp3-1"]
        assert record.contract_id == "contract-wp3-qa"
        assert record.contract_version == 1
        assert record.policy_id == policy_id
        assert record.policy_version == "1.0"
        assert record.attempt_count == 2
        assert record.cost_amount == Decimal("0.03")
        assert record.taxonomy_version == "wp3-v1"
        assert record.revision == 1
        assert view.summary.denominator == 1
        assert view.summary.primary_category_counts["qa"] == 1
        assert view.summary.unattributed_count == 0

        from sqlalchemy import func, select

        from irh.infrastructure.persistence.models import (
            CanonicalRevisionModel,
            CommitModel,
            PolicyVersionModel,
            WorkspaceMetaModel,
        )

        engine = create_sqlite_engine(workspace / "state.sqlite3")
        with get_session_factory(engine)() as session:
            workspace_meta = session.execute(select(WorkspaceMetaModel)).scalar_one()
            assert workspace_meta.state_version == 0
            assert session.get(PolicyVersionModel, (policy_id, "1.0")) is not None
            assert session.scalar(select(func.count()).select_from(CommitModel)) == 0
            assert session.scalar(select(func.count()).select_from(CanonicalRevisionModel)) == 0
        engine.dispose()
    finally:
        ledger.close()


def test_six_failure_categories_are_independently_queryable(
    failure_workspace: tuple[Path, str], sim_clock: SimulatedClock
) -> None:
    from irh.application.failure_attribution import FailureAttributionLedger
    from irh.contracts.failure_attribution import FailureAttributionRequest, FailureCategory

    workspace, policy_id = failure_workspace
    evidence_ids = {
        "retrieval": "retrieval-record-wp3-1",
        "contract": "contract-record-wp3-1",
        "executor": "executor-record-wp3-1",
        "qa": "qa-record-wp3-1",
        "state": "state-record-wp3-1",
        "policy": "policy-record-wp3-1",
    }
    ledger = FailureAttributionLedger(workspace, clock=sim_clock)
    try:
        for category, evidence_id in evidence_ids.items():
            request = _qa_failure_request(
                policy_id,
                failure_id=f"failure-wp3-{category}",
                primary_cause={
                    "category": category,
                    "rationale": f"Structured {category} signal supports this attribution.",
                    "evidence_record_ids": [evidence_id],
                },
            )
            ledger.record(FailureAttributionRequest.model_validate(request))

        view = ledger.read_run("run-wp3-qa")
        assert view.summary.denominator == 6
        assert view.summary.classified_count == 6
        assert sum(view.summary.primary_category_counts.values()) == 6
        assert all(view.summary.primary_category_counts[category] == 1 for category in evidence_ids)
        assert len(ledger.read_run("run-wp3-qa", category=FailureCategory.QA).records) == 1
        assert len(ledger.read_run("run-wp3-qa", category=FailureCategory.EXECUTOR).records) == 1
        assert len(ledger.read_run("run-wp3-qa", category=FailureCategory.STATE).records) == 1
        assert len(ledger.read_run("run-wp3-qa", category=FailureCategory.POLICY).records) == 1
    finally:
        ledger.close()


def test_unattributed_failure_stays_unknown_and_classification_revision_is_append_only(
    failure_workspace: tuple[Path, str], sim_clock: SimulatedClock
) -> None:
    from irh.application.failure_attribution import FailureAttributionLedger
    from irh.contracts.failure_attribution import FailureAttributionRequest

    workspace, policy_id = failure_workspace
    ledger = FailureAttributionLedger(workspace, clock=sim_clock)
    try:
        unknown_request = _qa_failure_request(
            policy_id,
            failure_id="failure-wp3-unknown",
            primary_cause=None,
            contributing_causes=[],
            unattributed_reason="No structured evidence identifies the failed stage.",
        )
        unknown = ledger.record(FailureAttributionRequest.model_validate(unknown_request))
        assert unknown.primary_cause is None
        assert ledger.read_run("run-wp3-qa").summary.unattributed_count == 1

        first_request = _qa_failure_request(
            policy_id,
            failure_id="failure-wp3-revised",
            primary_cause={
                "category": "executor",
                "rationale": "The executor attempt record shows a timeout.",
                "evidence_record_ids": ["executor-record-wp3-1"],
            },
        )
        first = ledger.record(FailureAttributionRequest.model_validate(first_request))
        revised_request = _qa_failure_request(
            policy_id,
            failure_id="failure-wp3-revised",
            primary_cause={
                "category": "qa",
                "rationale": "The rejecting QA report is the supported primary cause.",
                "evidence_record_ids": ["qa-record-wp3-1"],
            },
            classification_change_reason="A reviewer verified the QA rejection record.",
        )
        revised = ledger.record(FailureAttributionRequest.model_validate(revised_request))
        view = ledger.read_run("run-wp3-qa", include_history=True)
        current = next(item for item in view.records if item.failure_id == first.failure_id)

        assert revised.revision == 2
        assert revised.supersedes_record_id == first.record_id
        assert revised.taxonomy_version == first.taxonomy_version == "wp3-v1"
        assert current.primary_cause is not None and current.primary_cause.category.value == "qa"
        assert view.summary.denominator == 2
        assert view.summary.revision_count == 3
        assert len([item for item in view.history if item.failure_id == first.failure_id]) == 2
        assert view.summary.primary_category_counts["qa"] == 1
        assert view.summary.primary_category_counts["unattributed"] == 1
    finally:
        ledger.close()


def test_no_change_run_is_not_reported_as_a_retrieval_failure(
    failure_workspace: tuple[Path, str], sim_clock: SimulatedClock
) -> None:
    from irh.application.failure_attribution import FailureAttributionLedger

    workspace, _policy_id = failure_workspace
    ledger = FailureAttributionLedger(workspace, clock=sim_clock)
    try:
        no_change = ledger.read_run("run-wp3-no-change")
        assert no_change.run_resolution == "NO_CHANGE"
        assert no_change.records == []
        assert no_change.summary.denominator == 0
        assert no_change.summary.primary_category_counts["retrieval"] == 0
    finally:
        ledger.close()


def test_failure_cannot_use_evidence_from_another_category(
    failure_workspace: tuple[Path, str], sim_clock: SimulatedClock
) -> None:
    from irh.application.failure_attribution import (
        FailureAttributionError,
        FailureAttributionLedger,
    )
    from irh.contracts.failure_attribution import FailureAttributionRequest

    workspace, policy_id = failure_workspace
    ledger = FailureAttributionLedger(workspace, clock=sim_clock)
    try:
        request = _qa_failure_request(
            policy_id,
            primary_cause={
                "category": "executor",
                "rationale": "This is intentionally inconsistent test evidence.",
                "evidence_record_ids": ["qa-record-wp3-1"],
            },
        )
        with pytest.raises(FailureAttributionError, match="not evidence for category 'executor'"):
            ledger.record(FailureAttributionRequest.model_validate(request))
        assert ledger.read_run("run-wp3-qa").records == []
    finally:
        ledger.close()


def test_primary_and_contributing_causes_require_their_own_evidence(
    failure_workspace: tuple[Path, str], sim_clock: SimulatedClock
) -> None:
    from irh.application.failure_attribution import FailureAttributionLedger
    from irh.contracts.failure_attribution import FailureAttributionRequest, FailureCategory

    workspace, policy_id = failure_workspace
    request = _qa_failure_request(
        policy_id,
        failure_id="failure-wp3-multi-cause",
        contributing_causes=[
            {
                "category": "executor",
                "rationale": "A separate executor timeout also reduced usable material.",
                "evidence_record_ids": ["executor-record-wp3-1"],
            }
        ],
    )
    ledger = FailureAttributionLedger(workspace, clock=sim_clock)
    try:
        record = ledger.record(FailureAttributionRequest.model_validate(request))
        view = ledger.read_run("run-wp3-qa")
        assert record.primary_cause is not None and record.primary_cause.category.value == "qa"
        assert [cause.category.value for cause in record.contributing_causes] == ["executor"]
        assert view.summary.denominator == 1
        assert view.summary.primary_category_counts["qa"] == 1
        assert view.summary.contributing_category_counts["executor"] == 1
        assert len(ledger.read_run("run-wp3-qa", category=FailureCategory.EXECUTOR).records) == 1
    finally:
        ledger.close()


def test_failure_record_retains_only_intact_linked_artifact_bytes(
    failure_workspace: tuple[Path, str], sim_clock: SimulatedClock
) -> None:
    from irh.application.failure_attribution import FailureAttributionLedger
    from irh.contracts.failure_attribution import FailureAttributionRequest

    workspace, policy_id = failure_workspace
    request = _qa_failure_request(
        policy_id,
        failure_id="failure-wp3-executor-artifact",
        primary_cause={
            "category": "executor",
            "rationale": "The executor attempt artifact contains the structured timeout result.",
            "evidence_record_ids": ["executor-record-wp3-1"],
        },
    )
    ledger = FailureAttributionLedger(workspace, clock=sim_clock)
    try:
        record = ledger.record(FailureAttributionRequest.model_validate(request))
        assert len(record.evidence_artifacts) == 1
        assert record.evidence_artifacts[0].byte_size == len(
            b"structured executor timeout evidence"
        )
        assert record.evidence_artifacts[0].relative_path.endswith(
            record.evidence_artifacts[0].artifact_sha256
        )
    finally:
        ledger.close()


def test_tampered_supporting_artifact_cannot_create_attribution(
    failure_workspace: tuple[Path, str], sim_clock: SimulatedClock
) -> None:
    from irh.application.failure_attribution import (
        FailureAttributionError,
        FailureAttributionLedger,
    )
    from irh.contracts.failure_attribution import FailureAttributionRequest

    workspace, policy_id = failure_workspace
    artifact_store = ArtifactStore(workspace)
    digest = next((workspace / "artifacts" / "sha256").glob("*/*")).name
    artifact_path = artifact_store.get_path(digest)
    assert artifact_path is not None
    artifact_path.write_bytes(b"tampered evidence")
    request = _qa_failure_request(
        policy_id,
        failure_id="failure-wp3-tampered-artifact",
        primary_cause={
            "category": "executor",
            "rationale": "An altered artifact must not support attribution.",
            "evidence_record_ids": ["executor-record-wp3-1"],
        },
    )
    ledger = FailureAttributionLedger(workspace, clock=sim_clock)
    try:
        with pytest.raises(FailureAttributionError, match="is not intact"):
            ledger.record(FailureAttributionRequest.model_validate(request))
        assert ledger.read_run("run-wp3-qa").records == []
    finally:
        ledger.close()


def test_changed_classification_requires_reason_and_same_request_is_idempotent(
    failure_workspace: tuple[Path, str], sim_clock: SimulatedClock
) -> None:
    from irh.application.failure_attribution import (
        FailureAttributionError,
        FailureAttributionLedger,
    )
    from irh.contracts.failure_attribution import FailureAttributionRequest

    workspace, policy_id = failure_workspace
    ledger = FailureAttributionLedger(workspace, clock=sim_clock)
    try:
        request = FailureAttributionRequest.model_validate(
            _qa_failure_request(policy_id, failure_id="failure-wp3-idempotent")
        )
        first = ledger.record(request)
        assert ledger.record(request).record_id == first.record_id

        changed = _qa_failure_request(
            policy_id,
            failure_id="failure-wp3-idempotent",
            primary_cause={
                "category": "executor",
                "rationale": "The executor signal is now selected as primary.",
                "evidence_record_ids": ["executor-record-wp3-1"],
            },
        )
        with pytest.raises(FailureAttributionError, match="requires classification_change_reason"):
            ledger.record(FailureAttributionRequest.model_validate(changed))
        assert len(ledger.read_run("run-wp3-qa", include_history=True).history) == 1
    finally:
        ledger.close()


def test_failure_partial_success_and_false_acceptance_are_distinct_events(
    failure_workspace: tuple[Path, str], sim_clock: SimulatedClock
) -> None:
    from irh.application.failure_attribution import FailureAttributionLedger
    from irh.contracts.failure_attribution import FailureAttributionRequest

    workspace, policy_id = failure_workspace
    ledger = FailureAttributionLedger(workspace, clock=sim_clock)
    try:
        records = [
            ledger.record(
                FailureAttributionRequest.model_validate(
                    _qa_failure_request(
                        policy_id,
                        failure_id=f"failure-wp3-event-{event_kind}",
                        event_kind=event_kind,
                    )
                )
            )
            for event_kind in ("failure", "partial_success", "false_acceptance")
        ]
        assert [record.event_kind.value for record in records] == [
            "failure",
            "partial_success",
            "false_acceptance",
        ]
        assert ledger.read_run("run-wp3-qa").summary.denominator == 3
    finally:
        ledger.close()


def test_failure_cli_exposes_run_resolution_and_recomputed_counts(
    failure_workspace: tuple[Path, str], sim_clock: SimulatedClock
) -> None:
    from typer.testing import CliRunner

    from irh.application.failure_attribution import FailureAttributionLedger
    from irh.cli.main import app
    from irh.contracts.failure_attribution import FailureAttributionRequest

    workspace, policy_id = failure_workspace
    ledger = FailureAttributionLedger(workspace, clock=sim_clock)
    try:
        ledger.record(FailureAttributionRequest.model_validate(_qa_failure_request(policy_id)))
    finally:
        ledger.close()

    result = CliRunner().invoke(
        app,
        ["-w", str(workspace), "--json", "failure", "show", "run-wp3-qa"],
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["run_resolution"] == "REJECTED"
    assert payload["summary"]["denominator"] == 1
    assert payload["records"][0]["primary_cause"]["category"] == "qa"


def test_failure_cli_records_json_request(
    failure_workspace: tuple[Path, str], tmp_path: Path
) -> None:
    from typer.testing import CliRunner

    from irh.cli.main import app

    workspace, policy_id = failure_workspace
    request_file = tmp_path / "failure-request.json"
    request_file.write_text(
        json.dumps(_qa_failure_request(policy_id), ensure_ascii=False), encoding="utf-8"
    )

    result = CliRunner().invoke(
        app,
        ["-w", str(workspace), "--json", "failure", "record", str(request_file)],
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["status"] == "ok"
    assert payload["record"]["failure_id"] == "failure-wp3-qa-1"
    assert payload["record"]["revision"] == 1


@pytest.mark.parametrize(
    ("category", "record_kind", "expected_error"),
    [
        ("retrieval", "retrieval_failure", "does not describe a retrieval failure"),
        (
            "contract",
            "contract_validation_failure",
            "does not describe a failed Contract validation",
        ),
        ("executor", "executor_failure", "does not describe an executor failure"),
        ("qa", "qa_report", "does not contain a rejecting verdict"),
        ("state", "state_conflict", "does not describe a State conflict"),
        ("policy", "policy_gate_rejected", "does not describe a Policy rejection"),
    ],
)
def test_failure_attribution_rejects_non_specific_structured_signal(
    failure_workspace: tuple[Path, str],
    sim_clock: SimulatedClock,
    category: str,
    record_kind: str,
    expected_error: str,
) -> None:
    from irh.application.failure_attribution import (
        FailureAttributionError,
        FailureAttributionLedger,
    )
    from irh.contracts.failure_attribution import FailureAttributionRequest
    from irh.infrastructure.persistence.database import create_sqlite_engine, get_session_factory
    from irh.infrastructure.persistence.models import RunRecordModel

    workspace, policy_id = failure_workspace
    engine = create_sqlite_engine(workspace / "state.sqlite3")
    with get_session_factory(engine)() as session:
        session.add(
            RunRecordModel(
                record_id=f"{category}-generic-signal-wp3",
                run_id="run-wp3-qa",
                record_kind=record_kind,
                stage="RETRIEVE",
                attempt_no=99,
                input_digest="d" * 64,
                artifact_hash=None,
                payload_json=json.dumps({"signal": "source_unavailable"}),
                created_at=sim_clock.now_iso(),
            )
        )
        session.commit()
    engine.dispose()
    request = _qa_failure_request(
        policy_id,
        failure_id=f"failure-wp3-generic-{category}",
        primary_cause={
            "category": category,
            "rationale": f"A generic signal label is not evidence of a {category} failure.",
            "evidence_record_ids": [f"{category}-generic-signal-wp3"],
        },
    )
    ledger = FailureAttributionLedger(workspace, clock=sim_clock)
    try:
        with pytest.raises(FailureAttributionError, match=expected_error):
            ledger.record(FailureAttributionRequest.model_validate(request))
        assert ledger.read_run("run-wp3-qa").summary.denominator == 0
    finally:
        ledger.close()


def test_source_retrieval_failure_reaches_attribution_through_probe_service(
    failure_workspace: tuple[Path, str], sim_clock: SimulatedClock
) -> None:
    import httpx
    import respx

    from irh.application.automation_service import AutomationStateService
    from irh.application.failure_attribution import FailureAttributionLedger
    from irh.application.retrieval import SourceRetriever
    from irh.contracts.automation import FetchResultClass, SourceDefinition
    from irh.contracts.failure_attribution import FailureAttributionRequest
    from irh.contracts.retrieval import RetrievalPolicy
    from irh.infrastructure.persistence.automation_repository import (
        SqlAlchemyAutomationRepository,
    )
    from irh.infrastructure.retrieval.http import HttpxHttpPort

    class FixtureResolver:
        def resolve(self, hostname: str, port: int) -> tuple[str, ...]:
            return ("93.184.216.34",)

    workspace, policy_id = failure_workspace
    source = SourceDefinition.model_validate(
        {
            "source_id": "source-wp3-retrieval",
            "source_type": "rss",
            "seed_url": "https://example.com/feed",
            "allowed_hosts": ["example.com"],
            "schedule": "manual",
        }
    )
    repository = SqlAlchemyAutomationRepository(workspace)
    repository.create_source(source)
    port = HttpxHttpPort()
    retriever = SourceRetriever(
        source,
        http_port=port,
        artifact_store=ArtifactStore(workspace),
        state_service=AutomationStateService(repository),
        resolver=FixtureResolver(),
        policy=RetrievalPolicy(robots_cache_ttl_seconds=0),
        clock=sim_clock,
        sleeper=lambda _seconds: None,
    )
    try:
        with respx.mock(assert_all_called=True) as mock:
            mock.get("https://example.com/robots.txt").mock(
                return_value=httpx.Response(
                    200, headers={"content-type": "text/plain"}, text="User-agent: *\nAllow: /\n"
                )
            )
            mock.get("https://example.com/feed").mock(
                return_value=httpx.Response(
                    503, headers={"content-type": "text/plain"}, text="temporarily unavailable"
                )
            )
            result = retriever.probe(
                probe_id="wp3-retrieval-failure",
                run_id="run-wp3-qa",
                collect_candidates=False,
            )

        assert result.result_class is FetchResultClass.RETRYABLE
        assert result.error_code == "http_503"
        assert result.run_record_id
        request = FailureAttributionRequest.model_validate(
            _qa_failure_request(
                policy_id,
                failure_id="failure-wp3-retrieval-service",
                primary_cause={
                    "category": "retrieval",
                    "rationale": "The bounded probe recorded a retryable HTTP 503 attempt.",
                    "evidence_record_ids": [result.run_record_id],
                },
            )
        )
        ledger = FailureAttributionLedger(workspace, clock=sim_clock)
        try:
            record = ledger.record(request)
            assert record.primary_cause is not None
            assert record.primary_cause.category.value == "retrieval"
            assert ledger.read_run("run-wp3-qa").summary.denominator == 1
        finally:
            ledger.close()
    finally:
        port.close()
        repository.close()


def test_failed_retrieval_then_no_change_recovery_counts_one_partial_event(
    failure_workspace: tuple[Path, str], sim_clock: SimulatedClock
) -> None:
    import httpx
    import respx

    from irh.application.automation_service import AutomationStateService
    from irh.application.failure_attribution import (
        FailureAttributionError,
        FailureAttributionLedger,
    )
    from irh.application.retrieval import SourceRetriever
    from irh.contracts.automation import FetchResultClass, SourceDefinition
    from irh.contracts.failure_attribution import FailureAttributionRequest, FailureEventKind
    from irh.contracts.retrieval import RetrievalPolicy
    from irh.infrastructure.persistence.automation_repository import (
        SqlAlchemyAutomationRepository,
    )
    from irh.infrastructure.retrieval.http import HttpxHttpPort

    class FixtureResolver:
        def resolve(self, hostname: str, port: int) -> tuple[str, ...]:
            return ("93.184.216.34",)

    workspace, policy_id = failure_workspace
    source = SourceDefinition.model_validate(
        {
            "source_id": "source-wp3-recovery",
            "source_type": "rss",
            "seed_url": "https://example.com/feed",
            "allowed_hosts": ["example.com"],
            "schedule": "manual",
        }
    )
    repository = SqlAlchemyAutomationRepository(workspace)
    repository.create_source(source)
    port = HttpxHttpPort()
    retriever = SourceRetriever(
        source,
        http_port=port,
        artifact_store=ArtifactStore(workspace),
        state_service=AutomationStateService(repository),
        resolver=FixtureResolver(),
        policy=RetrievalPolicy(robots_cache_ttl_seconds=0),
        clock=sim_clock,
        sleeper=lambda _seconds: None,
    )
    try:
        with respx.mock(assert_all_called=True) as mock:
            mock.get("https://example.com/robots.txt").mock(
                side_effect=[
                    httpx.Response(
                        200,
                        headers={"content-type": "text/plain"},
                        text="User-agent: *\nAllow: /\n",
                    )
                ]
                * 3
            )
            mock.get("https://example.com/feed").mock(
                side_effect=[
                    httpx.Response(
                        200,
                        headers={
                            "content-type": "application/rss+xml",
                            "etag": '"v1"',
                        },
                        text="<rss><channel><item><title>Same</title></item></channel></rss>",
                    ),
                    httpx.Response(
                        503,
                        headers={"content-type": "text/plain"},
                        text="temporarily unavailable",
                    ),
                    httpx.Response(304, headers={"etag": '"v1"'}),
                ]
            )
            success = retriever.probe(
                probe_id="wp3-recovery-prime",
                run_id="run-wp3-no-change",
                collect_candidates=False,
            )
            failed = retriever.probe(
                probe_id="wp3-recovery-failure",
                run_id="run-wp3-no-change",
                collect_candidates=False,
            )
            recovered = retriever.probe(
                probe_id="wp3-recovery-no-change",
                run_id="run-wp3-no-change",
                collect_candidates=False,
            )

        assert success.result_class is FetchResultClass.SUCCESS
        assert success.run_record_id is None
        assert failed.result_class is FetchResultClass.RETRYABLE
        assert failed.run_record_id is not None
        assert recovered.result_class is FetchResultClass.NO_CHANGE
        assert recovered.run_record_id is not None
        request = FailureAttributionRequest.model_validate(
            _qa_failure_request(
                policy_id,
                failure_id="failure-wp3-retrieval-recovered",
                run_id="run-wp3-no-change",
                contract_id=None,
                contract_version=None,
                event_kind="partial_success",
                primary_cause={
                    "category": "retrieval",
                    "rationale": "A retryable retrieval attempt was followed by HTTP 304 recovery.",
                    "evidence_record_ids": [failed.run_record_id, recovered.run_record_id],
                },
            )
        )
        ledger = FailureAttributionLedger(workspace, clock=sim_clock)
        try:
            record = ledger.record(request)
            view = ledger.read_run("run-wp3-no-change")
            assert view.run_resolution == "NO_CHANGE"
            assert len(view.records) == 1
            assert view.records[0].failure_id == record.failure_id
            assert view.records[0].event_kind.value == "partial_success"
            assert view.summary.denominator == 1
            assert view.summary.primary_category_counts["retrieval"] == 1
            recovered_failure_claim = request.model_copy(
                update={
                    "failure_id": "failure-wp3-retrieval-falsely-terminal",
                    "event_kind": FailureEventKind.FAILURE,
                    "primary_cause": request.primary_cause.model_copy(
                        update={"evidence_record_ids": [failed.run_record_id]}
                    ),
                }
            )
            with pytest.raises(
                FailureAttributionError,
                match="has a recorded recovery",
            ):
                ledger.record(recovered_failure_claim)
            assert ledger.read_run("run-wp3-no-change").summary.denominator == 1

            unlinked_request = request.model_copy(
                update={
                    "failure_id": "failure-wp3-retrieval-recovery-without-cause",
                    "primary_cause": request.primary_cause.model_copy(
                        update={"evidence_record_ids": [recovered.run_record_id]}
                    ),
                }
            )
            with pytest.raises(FailureAttributionError, match="must include its failed attempt"):
                ledger.record(unlinked_request)
            assert ledger.read_run("run-wp3-no-change").summary.denominator == 1
        finally:
            ledger.close()
    finally:
        port.close()
        repository.close()


def test_success_from_another_source_does_not_recover_retrieval_failure(
    failure_workspace: tuple[Path, str], sim_clock: SimulatedClock
) -> None:
    import httpx
    import respx

    from irh.application.automation_service import AutomationStateService
    from irh.application.retrieval import SourceRetriever
    from irh.contracts.automation import FetchResultClass, SourceDefinition
    from irh.contracts.retrieval import RetrievalPolicy
    from irh.infrastructure.persistence.automation_repository import (
        SqlAlchemyAutomationRepository,
    )
    from irh.infrastructure.retrieval.http import HttpxHttpPort

    class FixtureResolver:
        def resolve(self, hostname: str, port: int) -> tuple[str, ...]:
            return ("93.184.216.34",)

    workspace, _policy_id = failure_workspace
    sources = [
        SourceDefinition.model_validate(
            {
                "source_id": "source-wp3-cross-run-a",
                "source_type": "rss",
                "seed_url": "https://example.com/feed-a",
                "allowed_hosts": ["example.com"],
                "schedule": "manual",
            }
        ),
        SourceDefinition.model_validate(
            {
                "source_id": "source-wp3-cross-run-b",
                "source_type": "rss",
                "seed_url": "https://example.org/feed-b",
                "allowed_hosts": ["example.org"],
                "schedule": "manual",
            }
        ),
    ]
    repository = SqlAlchemyAutomationRepository(workspace)
    for source in sources:
        repository.create_source(source)
    http_ports = [HttpxHttpPort(), HttpxHttpPort()]
    retrievers = [
        SourceRetriever(
            source,
            http_port=http_port,
            artifact_store=ArtifactStore(workspace),
            state_service=AutomationStateService(repository),
            resolver=FixtureResolver(),
            policy=RetrievalPolicy(robots_cache_ttl_seconds=0),
            clock=sim_clock,
            sleeper=lambda _seconds: None,
        )
        for source, http_port in zip(sources, http_ports, strict=True)
    ]
    try:
        with respx.mock(assert_all_called=True) as mock:
            mock.get("https://example.com/robots.txt").mock(
                return_value=httpx.Response(
                    200, headers={"content-type": "text/plain"}, text="User-agent: *\nAllow: /\n"
                )
            )
            mock.get("https://example.com/feed-a").mock(
                return_value=httpx.Response(
                    503, headers={"content-type": "text/plain"}, text="temporarily unavailable"
                )
            )
            mock.get("https://example.org/robots.txt").mock(
                return_value=httpx.Response(
                    200, headers={"content-type": "text/plain"}, text="User-agent: *\nAllow: /\n"
                )
            )
            mock.get("https://example.org/feed-b").mock(
                return_value=httpx.Response(
                    200,
                    headers={"content-type": "application/rss+xml"},
                    text="<rss><channel><item><title>Other source</title></item></channel></rss>",
                )
            )
            failed = retrievers[0].probe(
                probe_id="wp3-cross-source-failure",
                run_id="run-wp3-qa",
                collect_candidates=False,
            )
            other_source_success = retrievers[1].probe(
                probe_id="wp3-cross-source-success",
                run_id="run-wp3-qa",
                collect_candidates=False,
            )

        assert failed.result_class is FetchResultClass.RETRYABLE
        assert failed.run_record_id is not None
        assert other_source_success.result_class is FetchResultClass.SUCCESS
        assert other_source_success.run_record_id is None
    finally:
        for http_port in http_ports:
            http_port.close()
        repository.close()


def test_invalid_stored_contract_is_emitted_by_controlled_runner_and_attributed(
    failure_workspace: tuple[Path, str], sim_clock: SimulatedClock
) -> None:
    from sqlalchemy import select

    from irh.application.failure_attribution import FailureAttributionLedger
    from irh.application.runner import ControlledRunner, RunnerExecutionError
    from irh.contracts.failure_attribution import FailureAttributionRequest
    from irh.infrastructure.persistence.database import create_sqlite_engine, get_session_factory
    from irh.infrastructure.persistence.models import RunRecordModel

    workspace, policy_id = failure_workspace
    runner = ControlledRunner(workspace, clock=sim_clock)
    run_id, contract = runner.create_run(
        "WP3 invalid stored Contract fixture",
        run_id="run-wp3-invalid-contract",
    )
    engine = create_sqlite_engine(workspace / "state.sqlite3")
    with get_session_factory(engine)() as session:
        record = session.execute(
            select(RunRecordModel).where(
                RunRecordModel.run_id == run_id,
                RunRecordModel.record_kind == "research_contract",
            )
        ).scalar_one()
        assert record is not None
        payload = json.loads(record.payload_json)
        payload["question_type"] = "not-a-supported-question-type"
        record.payload_json = json.dumps(payload)
        session.commit()
    engine.dispose()

    try:
        with pytest.raises(RunnerExecutionError) as raised:
            runner.execute_run(run_id)
        assert raised.value.evidence_record_id
        request = FailureAttributionRequest.model_validate(
            _qa_failure_request(
                policy_id,
                failure_id="failure-wp3-contract-service",
                run_id=run_id,
                contract_id=contract.contract_id,
                contract_version=contract.version,
                primary_cause={
                    "category": "contract",
                    "rationale": "The runner rejected the stored contract schema before execution.",
                    "evidence_record_ids": [raised.value.evidence_record_id],
                },
            )
        )
        ledger = FailureAttributionLedger(workspace, clock=sim_clock)
        try:
            record = ledger.record(request)
            view = ledger.read_run(run_id)
            assert record.primary_cause is not None
            assert record.primary_cause.category.value == "contract"
            assert view.run_lifecycle == "FINISHED"
            assert view.run_resolution == "REJECTED"
            assert view.summary.denominator == 1
        finally:
            ledger.close()
    finally:
        runner.close()


def test_state_authority_conflict_is_emitted_and_attributed(
    failure_workspace: tuple[Path, str], sim_clock: SimulatedClock
) -> None:
    from irh.application.failure_attribution import FailureAttributionLedger
    from irh.application.state_authority import StateAuthority
    from irh.contracts.diff import CommitDisposition, StateDiff
    from irh.contracts.failure_attribution import FailureAttributionRequest

    workspace, policy_id = failure_workspace
    authority = StateAuthority(workspace, clock=sim_clock)
    try:
        outcome = authority.submit_diff(
            StateDiff(
                diff_id="diff-wp3-stale-base",
                topic_id="semiconductors-chips-memory",
                base_state_version=1,
                policy_version="mvp-0.1-offline",
                idempotency_key="idemp-wp3-stale-base",
                operations=[],
                reason="Exercise a stale state-version conflict.",
            ),
            run_id="run-wp3-qa",
        )
        assert outcome.disposition is CommitDisposition.CONFLICT
        assert outcome.run_record_id

        request = FailureAttributionRequest.model_validate(
            _qa_failure_request(
                policy_id,
                failure_id="failure-wp3-state-service",
                primary_cause={
                    "category": "state",
                    "rationale": "State Authority rejected a stale base-state version.",
                    "evidence_record_ids": [outcome.run_record_id],
                },
            )
        )
        ledger = FailureAttributionLedger(workspace, clock=sim_clock)
        try:
            record = ledger.record(request)
            assert record.primary_cause is not None
            assert record.primary_cause.category.value == "state"
            assert ledger.read_run("run-wp3-qa").summary.denominator == 1
        finally:
            ledger.close()
    finally:
        authority.close()


def test_budget_policy_rejection_is_emitted_and_attributed(
    failure_workspace: tuple[Path, str], sim_clock: SimulatedClock
) -> None:
    from irh.application.budget import BudgetExceededError, BudgetService
    from irh.application.failure_attribution import FailureAttributionLedger
    from irh.contracts.failure_attribution import FailureAttributionRequest

    workspace, policy_id = failure_workspace
    budget = BudgetService(workspace, clock=sim_clock)
    try:
        with pytest.raises(BudgetExceededError) as raised:
            budget.reserve(
                run_id="run-wp3-qa",
                kind="external_api_call",
                amount="1",
                unit="calls",
                attempt_key="wp3-policy-service-attempt",
            )
        assert raised.value.evidence_record_id

        request = FailureAttributionRequest.model_validate(
            _qa_failure_request(
                policy_id,
                failure_id="failure-wp3-policy-service",
                primary_cause={
                    "category": "policy",
                    "rationale": "The active policy rejected an external call over its limit.",
                    "evidence_record_ids": [raised.value.evidence_record_id],
                },
            )
        )
        ledger = FailureAttributionLedger(workspace, clock=sim_clock)
        try:
            record = ledger.record(request)
            assert record.primary_cause is not None
            assert record.primary_cause.category.value == "policy"
            assert ledger.read_run("run-wp3-qa").summary.denominator == 1
        finally:
            ledger.close()
    finally:
        budget.close()


def test_executor_service_failure_has_specific_evidence_and_is_attributed(
    failure_workspace: tuple[Path, str], sim_clock: SimulatedClock
) -> None:
    from typing import NoReturn

    from sqlalchemy import select

    from irh.application.failure_attribution import FailureAttributionLedger
    from irh.application.runner import ControlledRunner
    from irh.contracts.failure_attribution import FailureAttributionRequest
    from irh.contracts.research import ResearchContract
    from irh.infrastructure.persistence.database import create_sqlite_engine, get_session_factory

    class FailingExecutor:
        def execute(self, _contract: ResearchContract) -> NoReturn:
            raise TimeoutError("fixture executor timed out")

    workspace, policy_id = failure_workspace
    runner = ControlledRunner(workspace, clock=sim_clock)
    run_id, contract = runner.create_run(
        "WP3 executor producer fixture", run_id="run-wp3-executor-service"
    )
    try:
        with pytest.raises(TimeoutError, match="fixture executor timed out"):
            runner.execute_run(run_id, executor=FailingExecutor())

        engine = create_sqlite_engine(workspace / "state.sqlite3")
        try:
            with get_session_factory(engine)() as session:
                evidence = session.execute(
                    select(RunRecordModel).where(
                        RunRecordModel.run_id == run_id,
                        RunRecordModel.record_kind == "executor_failure",
                    )
                ).scalar_one()
        finally:
            engine.dispose()

        request = FailureAttributionRequest.model_validate(
            _qa_failure_request(
                policy_id,
                failure_id="failure-wp3-executor-service",
                run_id=run_id,
                contract_id=contract.contract_id,
                contract_version=contract.version,
                primary_cause={
                    "category": "executor",
                    "rationale": "The runner persisted a typed timeout from the executor boundary.",
                    "evidence_record_ids": [evidence.record_id],
                },
            )
        )
        ledger = FailureAttributionLedger(workspace, clock=sim_clock)
        try:
            record = ledger.record(request)
            assert record.primary_cause is not None
            assert record.primary_cause.category.value == "executor"
            assert ledger.read_run(run_id).summary.denominator == 1
        finally:
            ledger.close()
    finally:
        runner.close()
