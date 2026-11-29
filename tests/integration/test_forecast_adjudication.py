"""Forecast labels stay versioned and isolated from historical research state."""

import hashlib
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select

from irh.application.forecast_adjudication import (
    ForecastAdjudicationError,
    ForecastAdjudicator,
)
from irh.application.forecast_ledger import ForecastLedger
from irh.application.state_authority import StateAuthority
from irh.application.workspace import init_workspace
from irh.contracts.canonical import CanonicalRevision, ClaimPayload, ClaimType, ObjectKind
from irh.contracts.diff import CreateRevisionOp, StateDiff
from irh.contracts.forecast import (
    ForecastAdjudicationRequest,
    ForecastDisagreement,
    ForecastDisagreementStatus,
    ForecastEventKind,
    ForecastEvidenceAvailability,
    ForecastLedgerData,
    ForecastOutcomeLabel,
    ForecastResolutionEvidence,
    ForecastResolutionEvidenceRef,
    ForecastStatus,
    ForecastTerms,
)
from irh.domain.common import WorkspaceMode
from irh.infrastructure.artifacts.store import ArtifactStore
from irh.infrastructure.persistence.database import create_sqlite_engine, get_session_factory
from irh.infrastructure.persistence.models import (
    ArtifactModel,
    ObservationModel,
    RunRecordModel,
    SourceModel,
    SourceSnapshotModel,
)
from irh.ports.clock import SimulatedClock

_SOURCE_ID = "src-resolution-official"
_SNAPSHOT_ID = "snapshot-resolution-q4"
_OBSERVATION_ID = "observation-resolution-q4"
_LOCATOR = "table-2#row-q4"
_TEXT = "The Q4 index rose by 4 percent."
_RAW_BYTES = b"<html><p>The Q4 index rose by 4 percent.</p></html>"
_NORMALIZED_BYTES = _TEXT.encode("utf-8")
_RAW_HASH = hashlib.sha256(_RAW_BYTES).hexdigest()
_NORMALIZED_HASH = hashlib.sha256(_NORMALIZED_BYTES).hexdigest()
_TEXT_HASH = hashlib.sha256(_TEXT.encode("utf-8")).hexdigest()


def _seed_workspace(
    tmp_path: Path,
    sim_clock: SimulatedClock,
    *,
    due: bool,
    source: bool = True,
) -> tuple[Path, str, ForecastResolutionEvidenceRef | None, int]:
    workspace = tmp_path / "forecast-adjudication-workspace"
    init_workspace(workspace, mode=WorkspaceMode.OFFLINE, clock=sim_clock)
    start = sim_clock.now()
    horizon_end = start + timedelta(days=2)
    terms = ForecastTerms(
        variable="quarterly DRAM contract price",
        unit="percent change",
        direction="up",
        probability="0.7",
        horizon_start=start,
        horizon_end=horizon_end,
        resolution_source="publisher quarterly index",
        resolution_source_ids=[_SOURCE_ID],
        resolution_rule="Use the first published Q4 index and compare it with Q3.",
        invalidation_conditions=["The publisher withdraws the Q4 index."],
        as_of_cutoff=start - timedelta(minutes=1),
    )
    ledger_data = ForecastLedgerData(
        terms=terms,
        research_run_id="run-original-research",
        policy_id="mvp-0.1-offline",
        policy_version="1.0",
        status=ForecastStatus.OPEN,
        event_kind=ForecastEventKind.RECORDED,
        event_at=start,
        idempotency_key="forecast-record",
        request_sha256="a" * 64,
    )
    payload = ClaimPayload(
        claim_type=ClaimType.FORECAST,
        subject="Memory suppliers",
        statement="Quarterly DRAM contract prices will rise in Q4.",
    ).model_dump()
    payload["forecast_ledger"] = ledger_data.model_dump(mode="json")
    revision = CanonicalRevision(
        object_id="forecast-q4-dram",
        revision=1,
        kind=ObjectKind.CLAIM,
        topic_id="semiconductors-chips-memory",
        payload=payload,
    )
    authority = StateAuthority(workspace, clock=sim_clock)
    try:
        outcome = authority.submit_diff(
            StateDiff(
                diff_id="diff-seed-forecast",
                topic_id=revision.topic_id,
                base_state_version=0,
                policy_version="mvp-0.1-offline",
                idempotency_key="seed-forecast",
                operations=[CreateRevisionOp(revision=revision)],
                reason="Seed an offline forecast for adjudication tests.",
            )
        )
        assert outcome.disposition.value == "committed"
        initial_state_version = authority.get_current_state_version()
    finally:
        authority.close()

    evidence_ref: ForecastResolutionEvidenceRef | None = None
    if source:
        if due:
            sim_clock.set_time(start + timedelta(days=4))
        published_at = start + timedelta(days=3)
        retrieved_at = start + timedelta(days=4)
        artifact_store = ArtifactStore(workspace)
        raw_artifact = artifact_store.store(
            _RAW_BYTES, media_type="text/html", synthetic=True, clock=sim_clock
        )
        normalized_artifact = artifact_store.store(
            _NORMALIZED_BYTES, media_type="text/plain", synthetic=True, clock=sim_clock
        )
        engine = create_sqlite_engine(workspace / "state.sqlite3")
        factory = get_session_factory(engine)
        with factory() as session:
            session.add_all(
                [
                    ArtifactModel(
                        sha256=raw_artifact.sha256,
                        relative_path=raw_artifact.relative_path,
                        byte_size=raw_artifact.byte_size,
                        media_type="text/html",
                        synthetic=True,
                        created_at=retrieved_at.isoformat(),
                    ),
                    ArtifactModel(
                        sha256=normalized_artifact.sha256,
                        relative_path=normalized_artifact.relative_path,
                        byte_size=normalized_artifact.byte_size,
                        media_type="text/plain",
                        synthetic=True,
                        created_at=retrieved_at.isoformat(),
                    ),
                ]
            )
            session.flush()
            session.add(
                SourceModel(
                    source_id=_SOURCE_ID,
                    canonical_locator="https://example.invalid/q4-index",
                    publisher="Example publisher",
                    source_type="filing",
                    identity_key="example:q4-index",
                )
            )
            session.flush()
            session.add(
                SourceSnapshotModel(
                    snapshot_id=_SNAPSHOT_ID,
                    source_id=_SOURCE_ID,
                    raw_hash=raw_artifact.sha256,
                    normalized_hash=normalized_artifact.sha256,
                    published_at=published_at.isoformat(),
                    event_time=None,
                    data_period="Q4",
                    acquired_at=retrieved_at.isoformat(),
                    available_at=published_at.isoformat(),
                    provenance="offline fixture",
                    synthetic=True,
                )
            )
            session.flush()
            session.add(
                ObservationModel(
                    observation_id=_OBSERVATION_ID,
                    snapshot_id=_SNAPSHOT_ID,
                    locator=_LOCATOR,
                    text_hash=_TEXT_HASH,
                    candidate_event_key=None,
                    created_at=retrieved_at.isoformat(),
                    identity_key=f"{_SNAPSHOT_ID}:{_LOCATOR}:{_TEXT_HASH}",
                )
            )
            session.commit()
        engine.dispose()
        evidence_ref = ForecastResolutionEvidenceRef(
            source_id=_SOURCE_ID,
            snapshot_id=_SNAPSHOT_ID,
            observation_id=_OBSERVATION_ID,
            availability=ForecastEvidenceAvailability.AVAILABLE,
        )
    elif due:
        sim_clock.set_time(start + timedelta(days=4))

    return workspace, revision.object_id, evidence_ref, initial_state_version


def _request(
    forecast_id: str,
    *,
    label: ForecastOutcomeLabel,
    evidence_refs: list[ForecastResolutionEvidenceRef] | None = None,
    **overrides: object,
) -> ForecastAdjudicationRequest:
    values: dict[str, object] = {
        "forecast_id": forecast_id,
        "idempotency_key": "adjudication-1",
        "label": label,
        "adjudicator_id": "human-reviewer-1",
        "rationale": "Applied the frozen rule to the registered source.",
        "evidence_refs": evidence_refs or [],
    }
    values.update(overrides)
    return ForecastAdjudicationRequest.model_validate(values)


def test_not_due_is_retained_but_excluded_from_resolved_denominator(
    tmp_path: Path, sim_clock: SimulatedClock
) -> None:
    workspace, forecast_id, _, state_version = _seed_workspace(
        tmp_path, sim_clock, due=False, source=False
    )
    adjudicator = ForecastAdjudicator(workspace, clock=sim_clock)
    try:
        record = adjudicator.adjudicate(_request(forecast_id, label=ForecastOutcomeLabel.NOT_DUE))

        assert record.label == ForecastOutcomeLabel.NOT_DUE
        assert record.label_version == 1
        assert record.evidence == []
        assert adjudicator.resolved_denominator() == []
        assert adjudicator.history(forecast_id) == [record]
        with pytest.raises(ForecastAdjudicationError, match="before the forecast horizon ends"):
            adjudicator.adjudicate(
                _request(
                    forecast_id,
                    idempotency_key="premature-hit",
                    label=ForecastOutcomeLabel.HIT,
                )
            )
        authority = StateAuthority(workspace, clock=sim_clock)
        try:
            assert authority.get_current_state_version() == state_version
        finally:
            authority.close()
    finally:
        adjudicator.close()


@pytest.mark.parametrize(
    "label",
    [
        ForecastOutcomeLabel.HIT,
        ForecastOutcomeLabel.MISS,
        ForecastOutcomeLabel.MIXED,
    ],
)
def test_due_outcomes_bind_registered_snapshot_and_enter_resolved_denominator(
    tmp_path: Path, sim_clock: SimulatedClock, label: ForecastOutcomeLabel
) -> None:
    workspace, forecast_id, evidence_ref, state_version = _seed_workspace(
        tmp_path, sim_clock, due=True
    )
    assert evidence_ref is not None
    adjudicator = ForecastAdjudicator(workspace, clock=sim_clock)
    try:
        record = adjudicator.adjudicate(
            _request(
                forecast_id,
                label=label,
                evidence_refs=[evidence_ref],
            )
        )

        assert record.label == label
        assert record.resolution_rule_version == f"sha256:{record.resolution_rule_sha256}"
        assert len(record.resolution_rule_sha256) == 64
        assert record.evidence[0].snapshot_id == _SNAPSHOT_ID
        assert record.evidence[0].observation_id == _OBSERVATION_ID
        assert record.evidence[0].locator == _LOCATOR
        assert record.evidence[0].observation_text_sha256 == _TEXT_HASH
        assert record.evidence[0].raw_artifact_sha256 == _RAW_HASH
        assert record.evidence[0].raw_artifact_byte_size == len(_RAW_BYTES)
        assert record.evidence[0].normalized_artifact_sha256 == _NORMALIZED_HASH
        assert record.evidence[0].normalized_artifact_byte_size == len(_NORMALIZED_BYTES)
        assert record.evidence[0].published_at < record.evidence[0].retrieved_at
        assert record.evidence[0].retrieved_at <= record.adjudicated_at
        assert adjudicator.resolved_denominator() == [record]
        assert adjudicator.history(forecast_id) == [record]
        ledger = ForecastLedger(workspace, clock=sim_clock)
        try:
            assert ledger.unresolved() == []
        finally:
            ledger.close()
        authority = StateAuthority(workspace, clock=sim_clock)
        try:
            assert authority.get_current_state_version() == state_version
            assert len(authority.get_object_history(forecast_id)) == 1
        finally:
            authority.close()
        engine = create_sqlite_engine(workspace / "state.sqlite3")
        factory = get_session_factory(engine)
        with factory() as session:
            assert (
                session.scalar(
                    select(func.count())
                    .select_from(RunRecordModel)
                    .where(RunRecordModel.run_id == "run-original-research")
                )
                == 0
            )
            assert (
                session.scalar(
                    select(func.count())
                    .select_from(RunRecordModel)
                    .where(
                        RunRecordModel.record_kind == "forecast_outcome_label",
                        RunRecordModel.run_id != "run-original-research",
                    )
                )
                == 1
            )
        engine.dispose()
    finally:
        adjudicator.close()


@pytest.mark.parametrize(
    ("artifact_kind", "damage"),
    [
        ("raw", "missing"),
        ("normalized", "missing"),
        ("raw", "tampered"),
        ("normalized", "tampered"),
        ("raw", "byte_size_mismatch"),
        ("normalized", "byte_size_mismatch"),
        ("raw", "path_escape"),
    ],
)
def test_resolved_outcome_requires_intact_retained_artifact_bytes(
    tmp_path: Path,
    sim_clock: SimulatedClock,
    artifact_kind: str,
    damage: str,
) -> None:
    workspace, forecast_id, evidence_ref, _ = _seed_workspace(tmp_path, sim_clock, due=True)
    assert evidence_ref is not None
    digest = _RAW_HASH if artifact_kind == "raw" else _NORMALIZED_HASH
    artifact_path = workspace / "artifacts" / "sha256" / digest[:2] / digest

    if damage == "missing":
        artifact_path.unlink()
    elif damage == "tampered":
        artifact_path.write_bytes(b"tampered artifact bytes")
    elif damage == "byte_size_mismatch":
        engine = create_sqlite_engine(workspace / "state.sqlite3")
        factory = get_session_factory(engine)
        with factory() as session:
            artifact = session.get(ArtifactModel, digest)
            assert artifact is not None
            artifact.byte_size += 1
            session.commit()
        engine.dispose()
    else:
        engine = create_sqlite_engine(workspace / "state.sqlite3")
        factory = get_session_factory(engine)
        with factory() as session:
            artifact = session.get(ArtifactModel, digest)
            assert artifact is not None
            artifact.relative_path = "../../outside-workspace"
            session.commit()
        engine.dispose()

    adjudicator = ForecastAdjudicator(workspace, clock=sim_clock)
    try:
        assert adjudicator.resolved_denominator() == []
        with pytest.raises(ForecastAdjudicationError, match="artifact"):
            adjudicator.adjudicate(
                _request(
                    forecast_id,
                    label=ForecastOutcomeLabel.HIT,
                    evidence_refs=[evidence_ref],
                )
            )
        assert adjudicator.history(forecast_id) == []
        assert adjudicator.resolved_denominator() == []
    finally:
        adjudicator.close()


@pytest.mark.parametrize(
    ("availability", "reason"),
    [
        (ForecastEvidenceAvailability.WITHDRAWN, "publisher withdrew the filing"),
        (ForecastEvidenceAvailability.UNKNOWN, "source status could not be verified"),
    ],
)
def test_withdrawn_or_unavailable_evidence_requires_unresolved_label(
    tmp_path: Path,
    sim_clock: SimulatedClock,
    availability: ForecastEvidenceAvailability,
    reason: str,
) -> None:
    workspace, forecast_id, evidence_ref, _ = _seed_workspace(tmp_path, sim_clock, due=True)
    assert evidence_ref is not None
    unavailable_ref = evidence_ref.model_copy(
        update={"availability": availability, "availability_reason": reason}
    )
    adjudicator = ForecastAdjudicator(workspace, clock=sim_clock)
    try:
        with pytest.raises(ForecastAdjudicationError, match="unavailable evidence"):
            adjudicator.adjudicate(
                _request(
                    forecast_id,
                    label=ForecastOutcomeLabel.HIT,
                    evidence_refs=[unavailable_ref],
                )
            )
        record = adjudicator.adjudicate(
            _request(
                forecast_id,
                idempotency_key=f"unresolved-{availability.value}",
                label=ForecastOutcomeLabel.UNRESOLVED,
                evidence_refs=[unavailable_ref],
                unresolved_reason=reason,
            )
        )
        assert record.label == ForecastOutcomeLabel.UNRESOLVED
        assert record.evidence[0].availability == availability
        assert adjudicator.resolved_denominator() == []
    finally:
        adjudicator.close()


def test_missing_material_or_unresolvable_rule_is_unresolved_not_a_miss(
    tmp_path: Path, sim_clock: SimulatedClock
) -> None:
    workspace, forecast_id, _, _ = _seed_workspace(tmp_path, sim_clock, due=True, source=False)
    adjudicator = ForecastAdjudicator(workspace, clock=sim_clock)
    try:
        record = adjudicator.adjudicate(
            _request(
                forecast_id,
                label=ForecastOutcomeLabel.UNRESOLVED,
                unresolved_reason="No retained publication resolves the registered comparison.",
            )
        )
        assert record.label == ForecastOutcomeLabel.UNRESOLVED
        assert record.evidence == []
        assert adjudicator.resolved_denominator() == []
        ledger = ForecastLedger(workspace, clock=sim_clock)
        try:
            assert [revision.object_id for revision in ledger.unresolved()] == [forecast_id]
        finally:
            ledger.close()
    finally:
        adjudicator.close()


def test_conflicting_human_labels_remain_unresolved_until_relabelled(
    tmp_path: Path, sim_clock: SimulatedClock
) -> None:
    workspace, forecast_id, evidence_ref, _ = _seed_workspace(tmp_path, sim_clock, due=True)
    assert evidence_ref is not None
    disagreement = ForecastDisagreement(
        adjudicator_id="human-reviewer-2",
        proposed_label=ForecastOutcomeLabel.MISS,
        rationale="The registered index appears to use a different comparison period.",
    )
    unresolved = _request(
        forecast_id,
        label=ForecastOutcomeLabel.UNRESOLVED,
        evidence_refs=[evidence_ref],
        unresolved_reason="Independent labels conflict on the comparison period.",
        disagreement_status=ForecastDisagreementStatus.UNRESOLVED,
        disagreements=[disagreement],
    )
    adjudicator = ForecastAdjudicator(workspace, clock=sim_clock)
    try:
        record = adjudicator.adjudicate(unresolved)
        assert record.disagreement_status == ForecastDisagreementStatus.UNRESOLVED
        assert len(record.disagreements) == 1
        assert adjudicator.resolved_denominator() == []
        with pytest.raises(ValidationError, match="unresolved disagreement"):
            _request(
                forecast_id,
                label=ForecastOutcomeLabel.HIT,
                evidence_refs=[evidence_ref],
                disagreement_status=ForecastDisagreementStatus.UNRESOLVED,
                disagreements=[disagreement],
            )
    finally:
        adjudicator.close()


def test_unregistered_or_missing_snapshot_evidence_cannot_be_resolved(
    tmp_path: Path, sim_clock: SimulatedClock
) -> None:
    workspace, forecast_id, evidence_ref, _ = _seed_workspace(tmp_path, sim_clock, due=True)
    assert evidence_ref is not None
    adjudicator = ForecastAdjudicator(workspace, clock=sim_clock)
    try:
        with pytest.raises(ForecastAdjudicationError, match="not registered"):
            adjudicator.adjudicate(
                _request(
                    forecast_id,
                    label=ForecastOutcomeLabel.HIT,
                    evidence_refs=[
                        evidence_ref.model_copy(update={"source_id": "src-unregistered"})
                    ],
                )
            )
        with pytest.raises(ForecastAdjudicationError, match="snapshot or observation"):
            adjudicator.adjudicate(
                _request(
                    forecast_id,
                    idempotency_key="missing-observation",
                    label=ForecastOutcomeLabel.HIT,
                    evidence_refs=[
                        evidence_ref.model_copy(update={"observation_id": "missing-observation"})
                    ],
                )
            )
        assert adjudicator.resolved_denominator() == []
    finally:
        adjudicator.close()


def test_relabel_is_append_only_and_recomputes_only_latest_resolved_denominator(
    tmp_path: Path, sim_clock: SimulatedClock
) -> None:
    workspace, forecast_id, evidence_ref, state_version = _seed_workspace(
        tmp_path, sim_clock, due=True
    )
    assert evidence_ref is not None
    adjudicator = ForecastAdjudicator(workspace, clock=sim_clock)
    try:
        first = adjudicator.adjudicate(
            _request(
                forecast_id,
                label=ForecastOutcomeLabel.MISS,
                evidence_refs=[evidence_ref],
            )
        )
        second = adjudicator.adjudicate(
            _request(
                forecast_id,
                idempotency_key="adjudication-2",
                label=ForecastOutcomeLabel.HIT,
                evidence_refs=[evidence_ref],
                expected_previous_version=1,
                relabel_reason="A second reviewer verified the registered comparison period.",
                affected_comparison_ids=["calibration-run-1", "policy-pair-3"],
                disagreement_status=ForecastDisagreementStatus.RESOLVED,
                disagreements=[
                    ForecastDisagreement(
                        adjudicator_id="human-reviewer-2",
                        proposed_label=ForecastOutcomeLabel.MISS,
                        rationale="Initial review interpreted the Q3 baseline differently.",
                    )
                ],
            )
        )

        history = adjudicator.history(forecast_id)
        assert history == [first, second]
        assert first.label == ForecastOutcomeLabel.MISS
        assert second.label == ForecastOutcomeLabel.HIT
        assert second.label_version == 2
        assert second.supersedes_label_version == 1
        assert second.relabel_reason
        assert second.affected_comparison_ids == ["calibration-run-1", "policy-pair-3"]
        assert adjudicator.resolved_denominator() == [second]
        authority = StateAuthority(workspace, clock=sim_clock)
        try:
            assert authority.get_current_state_version() == state_version
            assert len(authority.get_object_history(forecast_id)) == 1
        finally:
            authority.close()
    finally:
        adjudicator.close()


def test_adjudication_idempotency_returns_the_same_version_and_rejects_changed_payload(
    tmp_path: Path, sim_clock: SimulatedClock
) -> None:
    workspace, forecast_id, evidence_ref, _ = _seed_workspace(tmp_path, sim_clock, due=True)
    assert evidence_ref is not None
    adjudicator = ForecastAdjudicator(workspace, clock=sim_clock)
    try:
        request = _request(
            forecast_id,
            label=ForecastOutcomeLabel.HIT,
            evidence_refs=[evidence_ref],
        )
        first = adjudicator.adjudicate(request)
        replay = adjudicator.adjudicate(request)
        assert replay == first
        assert len(adjudicator.history(forecast_id)) == 1
        with pytest.raises(ForecastAdjudicationError, match="different request"):
            adjudicator.adjudicate(
                request.model_copy(
                    update={
                        "label": ForecastOutcomeLabel.MIXED,
                        "rationale": "Changed payload must not reuse an idempotency key.",
                    }
                )
            )
        assert len(adjudicator.history(forecast_id)) == 1
    finally:
        adjudicator.close()


def test_adjudication_contract_rejects_missing_relabel_reason_and_bad_disagreement() -> None:
    with pytest.raises(ValidationError, match="unresolved_reason"):
        _request("forecast-q4-dram", label=ForecastOutcomeLabel.UNRESOLVED)
    with pytest.raises(ValidationError, match="unresolved disagreement"):
        _request(
            "forecast-q4-dram",
            label=ForecastOutcomeLabel.HIT,
            disagreement_status=ForecastDisagreementStatus.UNRESOLVED,
            disagreements=[
                ForecastDisagreement(
                    adjudicator_id="reviewer-2",
                    proposed_label=ForecastOutcomeLabel.MISS,
                    rationale="Contradicts the first label.",
                )
            ],
        )
    with pytest.raises(ValidationError, match="timezone-aware"):
        ForecastResolutionEvidence(
            source_id=_SOURCE_ID,
            snapshot_id=_SNAPSHOT_ID,
            observation_id=_OBSERVATION_ID,
            locator=_LOCATOR,
            observation_text_sha256=_TEXT_HASH,
            raw_artifact_sha256=_RAW_HASH,
            raw_artifact_byte_size=len(_RAW_BYTES),
            normalized_artifact_sha256=_NORMALIZED_HASH,
            normalized_artifact_byte_size=len(_NORMALIZED_BYTES),
            published_at="2026-09-24T00:00:00",
            retrieved_at="2026-09-25T00:00:00Z",
            availability=ForecastEvidenceAvailability.AVAILABLE,
            synthetic=True,
        )


def test_forecast_adjudication_schemas_are_exported_and_current(tmp_path: Path) -> None:
    from irh.application.schema_service import SCHEMAS, check_schemas, export_schemas

    expected = {
        "forecast-adjudication-request.schema.json",
        "forecast-adjudication.schema.json",
    }
    assert expected <= SCHEMAS.keys()
    export_schemas(tmp_path)
    assert check_schemas(tmp_path)["matched"] is True
    checked = check_schemas(Path("schemas"))
    assert all(checked["results"][name] for name in expected)


def test_cli_adjudicate_and_label_history_show_the_separate_label_record(
    tmp_path: Path,
    sim_clock: SimulatedClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from typer.testing import CliRunner

    from irh.cli.main import app

    workspace, forecast_id, evidence_ref, _ = _seed_workspace(tmp_path, sim_clock, due=True)
    assert evidence_ref is not None
    request_file = tmp_path / "forecast-adjudication.json"
    request_file.write_text(
        _request(
            forecast_id,
            label=ForecastOutcomeLabel.MIXED,
            evidence_refs=[evidence_ref],
        ).model_dump_json(),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "irh.ports.clock.SystemClock.now",
        lambda clock: sim_clock.now(),
    )
    runner = CliRunner()
    base_args = ["--workspace", str(workspace), "--json"]

    adjudicated = runner.invoke(
        app,
        [*base_args, "forecast", "adjudicate", str(request_file)],
    )
    assert adjudicated.exit_code == 0, adjudicated.output
    assert '"label": "mixed"' in adjudicated.output
    assert '"resolution_rule_version": "sha256:' in adjudicated.output

    history = runner.invoke(
        app,
        [*base_args, "forecast", "label-history", forecast_id],
    )
    assert history.exit_code == 0, history.output
    assert '"label_version": 1' in history.output

    resolved = runner.invoke(app, [*base_args, "forecast", "resolved"])
    assert resolved.exit_code == 0, resolved.output
    assert '"forecast_id": "forecast-q4-dram"' in resolved.output


def test_unbound_pre_outcome_resolution_source_requires_post_cutoff_horizon_evidence(
    tmp_path: Path,
    sim_clock: SimulatedClock,
) -> None:
    workspace, _, evidence_ref, _ = _seed_workspace(tmp_path, sim_clock, due=True)
    assert evidence_ref is not None
    start = datetime.fromisoformat("2026-09-01T00:00:00+00:00")
    terms = ForecastTerms(
        variable="BEA August 2026 PCE price index MoM > 0.0%",
        unit="binary event probability",
        direction="event_occurs",
        probability="0.95",
        horizon_start=start,
        horizon_end=start + timedelta(days=2),
        resolution_source="BEA Personal Income and Outlays, August 2026 first release",
        resolution_source_ids=[],
        resolution_rule="YES only if strictly above 0.0%.",
        invalidation_conditions=["Cancelled release."],
        as_of_cutoff=start - timedelta(minutes=1),
    )
    ledger_data = ForecastLedgerData(
        terms=terms,
        research_run_id="run-pce-unbound",
        policy_id="mvp-0.1-offline",
        policy_version="1.0",
        status=ForecastStatus.DUE,
        event_kind=ForecastEventKind.MARKED_DUE,
        event_at=start + timedelta(days=3),
        event_reason="Horizon ended.",
        idempotency_key="pce-unbound-due",
        request_sha256="b" * 64,
    )
    payload = ClaimPayload(
        claim_type=ClaimType.FORECAST,
        subject="US BEA PCE",
        statement="August 2026 PCE MoM will exceed 0.0%.",
    ).model_dump()
    payload["forecast_ledger"] = ledger_data.model_dump(mode="json")
    authority = StateAuthority(workspace, clock=sim_clock)
    try:
        authority.submit_diff(
            StateDiff(
                diff_id="diff-pce-unbound",
                topic_id="semiconductors-chips-memory",
                base_state_version=authority.get_current_state_version(),
                policy_version="mvp-0.1-offline",
                idempotency_key="seed-pce-unbound",
                operations=[
                    CreateRevisionOp(
                        revision=CanonicalRevision(
                            object_id="forecast-pce-unbound",
                            revision=1,
                            kind=ObjectKind.CLAIM,
                            topic_id="semiconductors-chips-memory",
                            payload=payload,
                        )
                    )
                ],
                reason="Seed unbound pre-outcome resolution source forecast.",
            )
        )
    finally:
        authority.close()

    adjudicator = ForecastAdjudicator(workspace, clock=sim_clock)
    try:
        record = adjudicator.adjudicate(
            _request(
                "forecast-pce-unbound",
                idempotency_key="adj-pce-unbound-hit",
                label=ForecastOutcomeLabel.HIT,
                evidence_refs=[evidence_ref],
            )
        )
        assert record.label == ForecastOutcomeLabel.HIT
        assert len(record.evidence) == 1
    finally:
        adjudicator.close()
