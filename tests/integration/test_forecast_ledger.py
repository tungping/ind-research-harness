"""Forecast Ledger behavior persists through the canonical State Authority."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from irh.application.state_authority import StateAuthority
from irh.application.workspace import init_workspace
from irh.contracts.canonical import (
    CanonicalRevision,
    EvidencePayload,
    ObjectKind,
)
from irh.contracts.diff import CommitDisposition, CommitOutcome, CreateRevisionOp, StateDiff
from irh.contracts.forecast import (
    ForecastBasisReference,
    ForecastDirection,
    ForecastRecordRequest,
    ForecastTerms,
)
from irh.domain.common import WorkspaceMode
from irh.infrastructure.persistence.database import create_sqlite_engine, get_session_factory
from irh.infrastructure.persistence.models import RunModel
from irh.ports.clock import SimulatedClock


@pytest.fixture
def forecast_workspace(tmp_path: Path, sim_clock: SimulatedClock) -> tuple[Path, str]:
    workspace = tmp_path / "forecast-workspace"
    init_workspace(workspace, mode=WorkspaceMode.OFFLINE, clock=sim_clock)
    authority = StateAuthority(workspace, clock=sim_clock)
    basis = CanonicalRevision(
        object_id="ev-forecast-basis",
        revision=1,
        kind=ObjectKind.EVIDENCE,
        topic_id="semiconductors-chips-memory",
        payload=EvidencePayload(
            snapshot_id="snapshot-forecast-basis",
            locator="p.1",
            extracted_text="Quarterly memory contract prices are published by the named source.",
        ).model_dump(),
    )
    authority.submit_diff(
        StateDiff(
            diff_id="diff-forecast-basis",
            topic_id="semiconductors-chips-memory",
            base_state_version=0,
            policy_version="mvp-0.1-offline",
            idempotency_key="forecast-basis-seed",
            operations=[CreateRevisionOp(revision=basis)],
            reason="Seed canonical evidence for a Forecast Ledger test.",
        )
    )
    authority.close()

    engine = create_sqlite_engine(workspace / "state.sqlite3")
    session_factory = get_session_factory(engine)
    with session_factory() as session:
        session.add(
            RunModel(
                run_id="run-forecast-1",
                kind="research",
                topic_id="semiconductors-chips-memory",
                lifecycle="completed",
                stage="commit",
                checkpoint_version=1,
            )
        )
        session.commit()
    engine.dispose()
    return workspace, "ev-forecast-basis"


def _request(
    sim_clock: SimulatedClock, basis_id: str, **overrides: object
) -> ForecastRecordRequest:
    now = sim_clock.now()
    values: dict[str, object] = {
        "idempotency_key": "forecast-record-1",
        "research_run_id": "run-forecast-1",
        "policy_id": "mvp-0.1-offline",
        "policy_version": "1.0",
        "subject": "Memory suppliers",
        "statement": "Quarterly DRAM contract prices will rise in Q4 2026.",
        "terms": ForecastTerms(
            variable="quarterly DRAM contract price",
            unit="percent change",
            direction=ForecastDirection.UP,
            probability=Decimal("0.7"),
            horizon_start=now + timedelta(days=1),
            horizon_end=now + timedelta(days=14),
            resolution_source="publisher's quarterly DRAM contract-price index",
            resolution_rule="Use the first published Q4 index and compare it with Q3.",
            invalidation_conditions=["The publisher withdraws the Q4 index."],
            as_of_cutoff=now - timedelta(minutes=1),
        ),
        "basis": [
            ForecastBasisReference(
                object_id=basis_id,
                revision=1,
                rationale="The source describes the existing price-reporting series.",
            )
        ],
    }
    values.update(overrides)
    return ForecastRecordRequest.model_validate(values)


def test_recorded_forecast_is_queryable_and_idempotent(
    forecast_workspace: tuple[Path, str], sim_clock: SimulatedClock
) -> None:
    from irh.application.forecast_ledger import ForecastLedger

    workspace, basis_id = forecast_workspace
    ledger = ForecastLedger(workspace, clock=sim_clock)
    try:
        request = _request(sim_clock, basis_id)
        outcome = ledger.record(request)
        assert outcome.outcome.disposition == CommitDisposition.COMMITTED
        assert outcome.outcome.commit_id is not None

        forecasts = ledger.list_forecasts()
        assert len(forecasts) == 1
        forecast = forecasts[0]
        assert forecast.payload["statement"] == request.statement
        ledger_data = forecast.payload["forecast_ledger"]
        assert ledger_data["status"] == "open"
        assert ledger_data["research_run_id"] == request.research_run_id
        assert ledger_data["policy_id"] == request.policy_id
        assert ledger_data["policy_version"] == request.policy_version
        assert forecast.revision == 1

        links = ledger.get_basis_links(forecast.object_id)
        assert [(link.target_id, link.target_revision) for link in links] == [(basis_id, 1)]

        replay = ledger.record(request)
        assert replay.forecast_id == outcome.forecast_id
        assert replay.outcome.commit_id == outcome.outcome.commit_id
        assert replay.outcome.resulting_state_version == outcome.outcome.resulting_state_version
        assert len(ledger.get_history(forecast.object_id)) == 1
    finally:
        ledger.close()


def test_forecast_payload_and_request_hash_round_trip_through_sqlite(
    forecast_workspace: tuple[Path, str], sim_clock: SimulatedClock
) -> None:
    from irh.application.forecast_ledger import ForecastLedger

    workspace, basis_id = forecast_workspace
    request = _request(sim_clock, basis_id, idempotency_key="forecast-roundtrip-1")
    ledger = ForecastLedger(workspace, clock=sim_clock)
    result = ledger.record(request)
    expected = ledger.get_history(result.forecast_id)[0].payload["forecast_ledger"]
    ledger.close()

    reopened = ForecastLedger(workspace, clock=sim_clock)
    try:
        stored = reopened.get_history(result.forecast_id)[0].payload["forecast_ledger"]
        assert stored == expected
        assert stored["request_sha256"] == ledger_request_hash(request)
        assert stored["terms"]["resolution_source"] == request.terms.resolution_source
        assert (
            datetime.fromisoformat(stored["terms"]["as_of_cutoff"].replace("Z", "+00:00"))
            == request.terms.as_of_cutoff
        )
    finally:
        reopened.close()


def ledger_request_hash(request: ForecastRecordRequest) -> str:
    import hashlib
    import json

    content = {
        "operation": "record",
        "request": request.model_dump(mode="json"),
        "context": {},
    }
    canonical = json.dumps(content, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def test_forecast_record_rejects_stale_basis_reference(
    forecast_workspace: tuple[Path, str], sim_clock: SimulatedClock
) -> None:
    from irh.application.forecast_ledger import ForecastLedger, ForecastLedgerError

    workspace, basis_id = forecast_workspace
    ledger = ForecastLedger(workspace, clock=sim_clock)
    request = _request(
        sim_clock,
        basis_id,
        basis=[
            ForecastBasisReference(
                object_id=basis_id,
                revision=2,
                rationale="Deliberately stale reference for a negative fixture.",
            )
        ],
    )
    try:
        with pytest.raises(ForecastLedgerError, match="is stale"):
            ledger.record(request)
        assert ledger.list_forecasts() == []
    finally:
        ledger.close()


def test_forecast_record_rejects_cross_topic_basis_reference(
    forecast_workspace: tuple[Path, str], sim_clock: SimulatedClock
) -> None:
    from irh.application.forecast_ledger import ForecastLedger, ForecastLedgerError

    workspace, _ = forecast_workspace
    authority = StateAuthority(workspace, clock=sim_clock)
    foreign_basis = CanonicalRevision(
        object_id="ev-foreign-topic",
        revision=1,
        kind=ObjectKind.EVIDENCE,
        topic_id="another-topic",
        payload=EvidencePayload(
            snapshot_id="snapshot-foreign-topic",
            locator="p.1",
            extracted_text="Evidence registered under a different research topic.",
        ).model_dump(),
    )
    outcome = authority.submit_diff(
        StateDiff(
            diff_id="diff-foreign-topic-basis",
            topic_id="semiconductors-chips-memory",
            base_state_version=authority.get_current_state_version(),
            policy_version="mvp-0.1-offline",
            idempotency_key="forecast-foreign-topic-basis-seed",
            operations=[CreateRevisionOp(revision=foreign_basis)],
            reason="Seed a cross-topic negative relationship fixture.",
        )
    )
    assert outcome.disposition == CommitDisposition.COMMITTED
    authority.close()

    ledger = ForecastLedger(workspace, clock=sim_clock)
    request = _request(
        sim_clock,
        "ev-foreign-topic",
        basis=[
            ForecastBasisReference(
                object_id="ev-foreign-topic",
                revision=1,
                rationale="This reference deliberately crosses research topics.",
            )
        ],
    )
    try:
        with pytest.raises(ForecastLedgerError, match="another research topic"):
            ledger.record(request)
        assert ledger.list_forecasts() == []
    finally:
        ledger.close()


def test_forecast_idempotency_key_rejects_changed_request(
    forecast_workspace: tuple[Path, str], sim_clock: SimulatedClock
) -> None:
    from irh.application.forecast_ledger import ForecastLedger
    from irh.application.state_authority import IdempotencyKeyConflictError

    workspace, basis_id = forecast_workspace
    ledger = ForecastLedger(workspace, clock=sim_clock)
    try:
        original = _request(sim_clock, basis_id, idempotency_key="forecast-idempotency-1")
        ledger.record(original)
        changed = _request(
            sim_clock,
            basis_id,
            idempotency_key="forecast-idempotency-1",
            statement="A changed forecast must not reuse the original idempotency key.",
        )
        with pytest.raises(IdempotencyKeyConflictError):
            ledger.record(changed)
        assert len(ledger.list_forecasts()) == 1
    finally:
        ledger.close()


def test_forecast_requires_the_policy_version_bound_to_active_policy_file(
    forecast_workspace: tuple[Path, str], sim_clock: SimulatedClock
) -> None:
    import hashlib

    from irh.application.forecast_ledger import ForecastLedger, ForecastLedgerError
    from irh.infrastructure.persistence.models import PolicyVersionModel

    workspace, basis_id = forecast_workspace
    retired_payloads = {
        "0.9": "policy_version = '0.9'\n# Retired policy fixture.\n",
        "99.0": "policy_version = '99.0'\n# Inactive high-version fixture.\n",
    }
    engine = create_sqlite_engine(workspace / "state.sqlite3")
    session_factory = get_session_factory(engine)
    with session_factory() as session:
        for version, payload in retired_payloads.items():
            session.add(
                PolicyVersionModel(
                    policy_id="mvp-0.1-offline",
                    version=version,
                    canonical_hash=hashlib.sha256(payload.encode("utf-8")).hexdigest(),
                    payload_json=payload,
                )
            )
        session.commit()
    engine.dispose()

    ledger = ForecastLedger(workspace, clock=sim_clock)
    try:
        active = _request(
            sim_clock,
            basis_id,
            idempotency_key="forecast-active-policy-version",
            policy_version="1.0",
        )
        result = ledger.record(active)
        assert result.outcome.disposition == CommitDisposition.COMMITTED

        for version in retired_payloads:
            retired = _request(
                sim_clock,
                basis_id,
                idempotency_key=f"forecast-inactive-policy-version-{version}",
                policy_version=version,
            )
            with pytest.raises(ForecastLedgerError, match="must match active PolicyVersion"):
                ledger.record(retired)
        assert [item.object_id for item in ledger.list_forecasts()] == [result.forecast_id]
    finally:
        ledger.close()


def test_forecast_fails_closed_when_active_content_matches_multiple_versions(
    forecast_workspace: tuple[Path, str], sim_clock: SimulatedClock
) -> None:
    import hashlib

    from irh.application.forecast_ledger import ForecastLedger, ForecastLedgerError
    from irh.infrastructure.persistence.models import PolicyVersionModel

    workspace, basis_id = forecast_workspace
    active_payload = (workspace / "config" / "policy.toml").read_text(encoding="utf-8")
    engine = create_sqlite_engine(workspace / "state.sqlite3")
    session_factory = get_session_factory(engine)
    with session_factory() as session:
        session.add(
            PolicyVersionModel(
                policy_id="mvp-0.1-offline",
                version="9.0",
                canonical_hash=hashlib.sha256(active_payload.encode("utf-8")).hexdigest(),
                payload_json=active_payload,
            )
        )
        session.commit()
    engine.dispose()

    ledger = ForecastLedger(workspace, clock=sim_clock)
    try:
        with pytest.raises(ForecastLedgerError, match="exactly one registered PolicyVersion"):
            ledger.record(
                _request(
                    sim_clock,
                    basis_id,
                    idempotency_key="forecast-ambiguous-policy-version",
                    policy_version="1.0",
                )
            )
        assert ledger.list_forecasts() == []
    finally:
        ledger.close()


def test_legacy_forecast_claim_is_retained_but_not_listed_as_scoreable(
    forecast_workspace: tuple[Path, str], sim_clock: SimulatedClock
) -> None:
    from irh.application.forecast_ledger import ForecastLedger, ForecastLedgerError
    from irh.contracts.canonical import ClaimPayload, ClaimType

    workspace, _ = forecast_workspace
    authority = StateAuthority(workspace, clock=sim_clock)
    legacy = CanonicalRevision(
        object_id="legacy-forecast-unscored",
        revision=1,
        kind=ObjectKind.CLAIM,
        topic_id="semiconductors-chips-memory",
        payload=ClaimPayload(
            claim_type=ClaimType.FORECAST,
            subject="Memory suppliers",
            statement="A historical forecast without an as-of cutoff or resolution rule.",
        ).model_dump(),
    )
    outcome = authority.submit_diff(
        StateDiff(
            diff_id="diff-legacy-forecast",
            topic_id="semiconductors-chips-memory",
            base_state_version=authority.get_current_state_version(),
            policy_version="mvp-0.1-offline",
            idempotency_key="legacy-forecast-seed",
            operations=[CreateRevisionOp(revision=legacy)],
            reason="Preserve a legacy, unscored forecast fixture.",
        )
    )
    assert outcome.disposition == CommitDisposition.COMMITTED
    authority.close()

    ledger = ForecastLedger(workspace, clock=sim_clock)
    try:
        stored = next(
            item
            for item in ledger.authority.get_current_state()
            if item.object_id == legacy.object_id
        )
        assert stored.forecast_scoreability.value == "legacy_unscored"
        assert legacy.object_id not in {item.object_id for item in ledger.list_forecasts()}
        assert legacy.object_id not in {item.object_id for item in ledger.unresolved()}
        with pytest.raises(ForecastLedgerError, match="was not found"):
            ledger.get_history(legacy.object_id)
    finally:
        ledger.close()


def test_revision_supersedes_without_overwriting_the_original_forecast(
    forecast_workspace: tuple[Path, str], sim_clock: SimulatedClock
) -> None:
    from irh.application.forecast_ledger import ForecastLedger

    workspace, basis_id = forecast_workspace
    ledger = ForecastLedger(workspace, clock=sim_clock)
    try:
        created = ledger.record(_request(sim_clock, basis_id))
        original = ledger.list_forecasts()[0]
        revised_request = _request(
            sim_clock,
            basis_id,
            idempotency_key="forecast-revise-1",
            statement="Quarterly DRAM contract prices will rise by more than 3% in Q4 2026.",
        )

        revised = ledger.revise(
            original.object_id,
            revised_request,
            reason="Clarified the minimum price change before the horizon began.",
        )

        assert revised.outcome.disposition == CommitDisposition.COMMITTED
        current = ledger.list_forecasts()
        assert len(current) == 1
        replacement = current[0]
        assert replacement.object_id == revised.forecast_id
        assert replacement.object_id != original.object_id
        assert replacement.payload["forecast_ledger"]["supersedes_forecast_id"] == (
            original.object_id
        )
        assert replacement.payload["forecast_ledger"]["event_kind"] == "revised"
        assert replacement.payload["statement"] == revised_request.statement

        original_history = ledger.get_history(original.object_id)
        assert len(original_history) == 2
        assert original_history[0].payload["statement"] == original.payload["statement"]
        assert original_history[-1].validity.value == "superseded"
        assert original_history[-1].superseded_by == replacement.object_id

        replay = ledger.revise(
            original.object_id,
            revised_request,
            reason="Clarified the minimum price change before the horizon began.",
        )
        assert replay.forecast_id == revised.forecast_id
        assert replay.outcome.commit_id == revised.outcome.commit_id
        assert len(ledger.get_history(replacement.object_id)) == 1
        assert created.outcome.commit_id != revised.outcome.commit_id
    finally:
        ledger.close()


def test_due_forecast_is_an_append_only_unresolved_event(
    forecast_workspace: tuple[Path, str], sim_clock: SimulatedClock
) -> None:
    from irh.application.forecast_ledger import ForecastLedger, ForecastLedgerError

    workspace, basis_id = forecast_workspace
    ledger = ForecastLedger(workspace, clock=sim_clock)
    try:
        ledger.record(_request(sim_clock, basis_id))
        forecast = ledger.list_forecasts()[0]

        with pytest.raises(ForecastLedgerError, match="horizon has not ended"):
            ledger.mark_due(
                forecast.object_id,
                idempotency_key="forecast-due-early",
                reason="Check whether the forecast is eligible for resolution.",
            )
        assert len(ledger.get_history(forecast.object_id)) == 1

        sim_clock.set_time(_request(sim_clock, basis_id).terms.horizon_end)
        outcome = ledger.mark_due(
            forecast.object_id,
            idempotency_key="forecast-mark-due-1",
            reason="The registered horizon has ended; no outcome label is assigned in WP1.",
        )
        assert outcome.disposition == CommitDisposition.COMMITTED

        history = ledger.get_history(forecast.object_id)
        assert len(history) == 2
        assert history[0].payload["forecast_ledger"]["status"] == "open"
        assert history[1].payload["forecast_ledger"]["status"] == "due"
        assert history[1].payload["forecast_ledger"]["event_kind"] == "marked_due"
        assert [item.object_id for item in ledger.unresolved()] == [forecast.object_id]

        replay = ledger.mark_due(
            forecast.object_id,
            idempotency_key="forecast-mark-due-1",
            reason="The registered horizon has ended; no outcome label is assigned in WP1.",
        )
        assert replay.commit_id == outcome.commit_id
        assert len(ledger.get_history(forecast.object_id)) == 2
    finally:
        ledger.close()


def test_voided_forecast_keeps_its_history_and_leaves_active_list(
    forecast_workspace: tuple[Path, str], sim_clock: SimulatedClock
) -> None:
    from irh.application.forecast_ledger import ForecastLedger

    workspace, basis_id = forecast_workspace
    ledger = ForecastLedger(workspace, clock=sim_clock)
    try:
        ledger.record(_request(sim_clock, basis_id))
        forecast = ledger.list_forecasts()[0]
        reason = "The forecast definition was entered against the wrong variable."
        outcome = ledger.void(
            forecast.object_id,
            idempotency_key="forecast-void-1",
            reason=reason,
        )

        assert outcome.disposition == CommitDisposition.COMMITTED
        assert ledger.list_forecasts() == []
        history = ledger.get_history(forecast.object_id)
        assert len(history) == 2
        assert history[-1].validity.value == "retracted"
        assert history[-1].retraction_reason == reason
        assert history[-1].payload["forecast_ledger"]["status"] == "voided"
        assert history[-1].payload["forecast_ledger"]["event_kind"] == "voided"

        replay = ledger.void(
            forecast.object_id,
            idempotency_key="forecast-void-1",
            reason=reason,
        )
        assert replay.commit_id == outcome.commit_id
        assert len(ledger.get_history(forecast.object_id)) == 2
    finally:
        ledger.close()


def test_unresolved_lifecycle_keeps_history_and_marks_forecast_non_scoreable(
    forecast_workspace: tuple[Path, str], sim_clock: SimulatedClock
) -> None:
    from irh.application.forecast_ledger import ForecastLedger

    workspace, basis_id = forecast_workspace
    ledger = ForecastLedger(workspace, clock=sim_clock)
    try:
        ledger.record(_request(sim_clock, basis_id, idempotency_key="forecast-unresolved-1"))
        forecast = ledger.list_forecasts()[0]
        outcome = ledger.mark_unresolved(
            forecast.object_id,
            idempotency_key="forecast-unresolved-event-1",
            reason="A late void could not be completed; retain an explicit blocked state.",
        )

        assert outcome.disposition == CommitDisposition.COMMITTED
        history = ledger.get_history(forecast.object_id)
        assert len(history) == 2
        assert history[-1].validity.value == "active"
        assert history[-1].payload["forecast_ledger"]["status"] == "unresolved"
        assert history[-1].payload["forecast_ledger"]["event_kind"] == "marked_unresolved"
        assert [item.object_id for item in ledger.unresolved()] == [forecast.object_id]
    finally:
        ledger.close()


def test_pce_void_failure_fallback_persists_bound_unresolved_lineage(
    forecast_workspace: tuple[Path, str],
    sim_clock: SimulatedClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from irh.application import wp0_bea_pce_forecast
    from irh.application.forecast_ledger import ForecastLedger

    workspace, basis_id = forecast_workspace
    monkeypatch.setattr(wp0_bea_pce_forecast, "_POLICY_ID", "mvp-0.1-offline")
    monkeypatch.setattr(wp0_bea_pce_forecast, "_POLICY_VERSION", "1.0")
    ledger = ForecastLedger(workspace, clock=sim_clock)
    try:
        ledger.record(_request(sim_clock, basis_id, idempotency_key="forecast-pce-fallback-1"))
        forecast = ledger.list_forecasts()[0]
    finally:
        ledger.close()

    def failed_void(self: ForecastLedger, forecast_id: str, *, idempotency_key: str, reason: str):
        raise RuntimeError("simulated late void failure")

    monkeypatch.setattr(ForecastLedger, "void", failed_void)
    fallback = wp0_bea_pce_forecast._void_pce_forecast_after_late_completion(
        workspace,
        forecast.object_id,
        run_id="run-forecast-1",
        clock=sim_clock,
    )

    assert fallback["status"] == "UNRESOLVED_LATE_COMPLETION"
    reopened = ForecastLedger(workspace, clock=sim_clock)
    try:
        history = reopened.get_history(forecast.object_id)
        assert history[-1].payload["forecast_ledger"]["status"] == "unresolved"
        assert history[-1].payload["forecast_ledger"]["event_kind"] == "marked_unresolved"
    finally:
        reopened.close()


def test_pce_noncommitted_void_outcome_uses_unresolved_fallback(
    forecast_workspace: tuple[Path, str],
    sim_clock: SimulatedClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from irh.application import wp0_bea_pce_forecast
    from irh.application.forecast_ledger import ForecastLedger

    workspace, basis_id = forecast_workspace
    monkeypatch.setattr(wp0_bea_pce_forecast, "_POLICY_ID", "mvp-0.1-offline")
    monkeypatch.setattr(wp0_bea_pce_forecast, "_POLICY_VERSION", "1.0")
    ledger = ForecastLedger(workspace, clock=sim_clock)
    try:
        ledger.record(_request(sim_clock, basis_id, idempotency_key="forecast-pce-conflict-1"))
        forecast = ledger.list_forecasts()[0]
    finally:
        ledger.close()

    def uncommitted_void(
        self: ForecastLedger, forecast_id: str, *, idempotency_key: str, reason: str
    ) -> CommitOutcome:
        return CommitOutcome(
            idempotency_key=idempotency_key,
            diff_hash="b" * 64,
            disposition=CommitDisposition.CONFLICT,
            reason="simulated uncommitted void outcome",
        )

    monkeypatch.setattr(ForecastLedger, "void", uncommitted_void)
    fallback = wp0_bea_pce_forecast._void_pce_forecast_after_late_completion(
        workspace,
        forecast.object_id,
        run_id="run-forecast-1",
        clock=sim_clock,
    )

    assert fallback["status"] == "UNRESOLVED_LATE_COMPLETION"
    reopened = ForecastLedger(workspace, clock=sim_clock)
    try:
        history = reopened.get_history(forecast.object_id)
        assert history[-1].payload["forecast_ledger"]["status"] == "unresolved"
    finally:
        reopened.close()


def test_void_failure_keeps_active_forecast_and_forces_attempt_block(
    forecast_workspace: tuple[Path, str],
    sim_clock: SimulatedClock,
    tmp_path: Path,
) -> None:
    from irh.application.forecast_ledger import ForecastLedger
    from irh.application.wp0_bea_pce_forecast import _persist_attempt_evidence

    workspace, basis_id = forecast_workspace
    ledger = ForecastLedger(workspace, clock=sim_clock)
    try:
        ledger.record(_request(sim_clock, basis_id, idempotency_key="forecast-void-failure-1"))
        forecast = ledger.list_forecasts()[0]
        void_attempted: list[bool] = []

        def failed_void() -> dict[str, object]:
            void_attempted.append(True)
            assert [item.object_id for item in ledger.list_forecasts()] == [forecast.object_id]
            raise RuntimeError("simulated ForecastLedger void failure")

        seal = _persist_attempt_evidence(
            tmp_path / "attempt",
            run_id="run-forecast-1",
            receipt_sha256="a" * 64,
            status="FORECAST_RECORDED_WAITING_FOR_MATURITY",
            ledger_path=None,
            raw_response="captured-response",
            forecast_recorded=True,
            clock=sim_clock,
            completion_deadline=sim_clock.now(),
            on_late=failed_void,
        )

        assert seal.status == "ATTEMPT_CONSUMED_LATE_COMPLETION_VOID_FAILED"
        assert seal.forecast_recorded is False
        assert void_attempted == [True]
        assert [item.object_id for item in ledger.list_forecasts()] == [forecast.object_id]
        record = json.loads((tmp_path / "attempt" / "one-shot-evidence.json").read_text())
        assert record["forecast_recorded"] is False
        assert record["forecast_ineligibility"]["status"] == "VOID_FAILED"
    finally:
        ledger.close()


def test_cli_records_lists_voids_and_shows_forecast_history(
    forecast_workspace: tuple[Path, str],
    sim_clock: SimulatedClock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from typer.testing import CliRunner

    from irh.cli.main import app

    workspace, basis_id = forecast_workspace
    now = datetime.now(UTC)
    request = _request(
        sim_clock,
        basis_id,
        idempotency_key="forecast-cli-record-1",
        forecast_id="forecast-cli-001",
        terms=ForecastTerms(
            variable="quarterly DRAM contract price",
            unit="percent change",
            direction=ForecastDirection.UP,
            probability=Decimal("0.7"),
            horizon_start=now + timedelta(hours=1),
            horizon_end=now + timedelta(days=3),
            resolution_source="publisher's quarterly DRAM contract-price index",
            resolution_rule="Use the first published Q4 index and compare it with Q3.",
            invalidation_conditions=["The publisher withdraws the Q4 index."],
            as_of_cutoff=now - timedelta(minutes=1),
        ),
    )
    request_file = tmp_path / "forecast-record-request.json"
    request_file.write_text(request.model_dump_json(), encoding="utf-8")
    runner = CliRunner()
    base_args = ["--workspace", str(workspace), "--json"]

    recorded = runner.invoke(app, [*base_args, "forecast", "record", str(request_file)])
    assert recorded.exit_code == 0, recorded.output
    assert '"forecast_id": "forecast-cli-001"' in recorded.output

    revised_request = _request(
        sim_clock,
        basis_id,
        idempotency_key="forecast-cli-revise-1",
        forecast_id="forecast-cli-002",
        statement="Quarterly DRAM contract prices will rise by at least 2% in Q4 2026.",
        terms=request.terms,
    )
    revised_request_file = tmp_path / "forecast-revise-request.json"
    revised_request_file.write_text(revised_request.model_dump_json(), encoding="utf-8")
    revised = runner.invoke(
        app,
        [
            *base_args,
            "forecast",
            "revise",
            "forecast-cli-001",
            str(revised_request_file),
            "--reason",
            "Clarified the minimum price change before the horizon began.",
        ],
    )
    assert revised.exit_code == 0, revised.output
    assert '"forecast_id": "forecast-cli-002"' in revised.output

    listed = runner.invoke(app, [*base_args, "forecast", "list"])
    assert listed.exit_code == 0, listed.output
    assert "forecast-cli-002" in listed.output
    assert '"status": "open"' in listed.output

    monkeypatch.setattr(
        "irh.ports.clock.SystemClock.now",
        lambda clock: request.terms.horizon_end,
    )
    due = runner.invoke(
        app,
        [
            *base_args,
            "forecast",
            "mark-due",
            "forecast-cli-002",
            "--idempotency-key",
            "forecast-cli-due-1",
            "--reason",
            "The fixture horizon has ended; outcome adjudication is deferred to WP2.",
        ],
    )
    assert due.exit_code == 0, due.output

    unresolved = runner.invoke(app, [*base_args, "forecast", "unresolved"])
    assert unresolved.exit_code == 0, unresolved.output
    assert "forecast-cli-002" in unresolved.output
    assert '"status": "due"' in unresolved.output

    voided = runner.invoke(
        app,
        [
            *base_args,
            "forecast",
            "void",
            "forecast-cli-002",
            "--idempotency-key",
            "forecast-cli-void-1",
            "--reason",
            "The forecast was entered against the wrong variable.",
        ],
    )
    assert voided.exit_code == 0, voided.output

    history = runner.invoke(
        app,
        [*base_args, "forecast", "history", "forecast-cli-002"],
    )
    assert history.exit_code == 0, history.output
    assert '"status": "voided"' in history.output
    assert '"validity": "retracted"' in history.output
