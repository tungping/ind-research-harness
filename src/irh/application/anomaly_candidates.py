"""Detect deterministic, evidence-backed anomaly research candidates."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from decimal import Decimal, InvalidOperation
from pathlib import Path

from irh.application.state_authority import StateAuthority
from irh.application.workspace import load_workspace_config
from irh.contracts.anomaly import (
    AnomalyCandidate,
    AnomalyCandidateResult,
    AnomalyDetectedChange,
    AnomalyDiagnostic,
    AnomalyDiagnosticCode,
    AnomalyMeasurement,
    AnomalyPriorComparison,
    AnomalyThreshold,
)
from irh.contracts.canonical import CanonicalRevision, EvidencePayload, ObjectKind, ValidityStatus
from irh.domain.common import NumericFact
from irh.domain.domain_pack import DomainPack, DomainPackError, load_workspace_domain_pack

ANOMALY_THRESHOLD_ID = "semiconductor-relative-change"
ANOMALY_THRESHOLD_VERSION = "semiconductor-v0.3.0"
MINIMUM_RELATIVE_CHANGE = Decimal("0.10")

_TRACKED_KINDS = {ObjectKind.OBSERVATION, ObjectKind.EVIDENCE, ObjectKind.CLAIM}
_INSUFFICIENT_CODES = {
    AnomalyDiagnosticCode.MISSING_HISTORY,
    AnomalyDiagnosticCode.MISSING_MEASUREMENT,
    AnomalyDiagnosticCode.AMBIGUOUS_MEASUREMENT,
    AnomalyDiagnosticCode.INVALID_MEASUREMENT,
    AnomalyDiagnosticCode.ZERO_BASELINE,
}


def _threshold(
    pack: DomainPack | None = None,
    *,
    minimum_relative_change: str | None = None,
) -> AnomalyThreshold:
    if pack is None:
        return AnomalyThreshold(
            threshold_id=ANOMALY_THRESHOLD_ID,
            threshold_version=ANOMALY_THRESHOLD_VERSION,
            comparison="absolute_relative_change",
            minimum_relative_change=minimum_relative_change or "0.10",
        )
    return AnomalyThreshold(
        threshold_id=pack.anomaly.threshold_id,
        threshold_version=pack.anomaly.threshold_version,
        comparison=pack.anomaly.comparison,
        minimum_relative_change=minimum_relative_change or pack.anomaly.minimum_relative_change,
    )


def _decimal_text(value: Decimal) -> str:
    """Render an exact Decimal without exponent or insignificant zeroes."""
    if value == 0:
        return "0"
    rendered = format(value.normalize(), "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".")
    return rendered


def _measurement_label(raw_text: str) -> str:
    """Keep the metric wording while masking numeric values and whitespace."""
    masked = re.sub(r"[-+]?(?:\d[\d,]*(?:\.\d+)?|\.\d+)(?:[eE][-+]?\d+)?", "<value>", raw_text)
    return " ".join(masked.lower().split())


def _measurement_key(fact: NumericFact) -> str:
    """Build a conservative identity from metric wording and unit metadata."""
    return "|".join(
        [
            f"label={_measurement_label(fact.raw_text)}",
            f"unit={fact.unit}",
            f"currency={fact.currency or ''}",
            f"basis={fact.basis or ''}",
            f"scale={fact.scale or ''}",
        ]
    )


def _measurement_from_fact(fact: NumericFact) -> AnomalyMeasurement:
    return AnomalyMeasurement(
        measurement_key=_measurement_key(fact),
        raw_text=fact.raw_text,
        value=fact.value,
        unit=fact.unit,
        currency=fact.currency,
        period=fact.period,
        basis=fact.basis,
        scale=fact.scale,
        source_locator=fact.source_locator,
    )


def _measurement_map(
    revision: CanonicalRevision,
) -> tuple[dict[str, AnomalyMeasurement], AnomalyDiagnosticCode | None, str | None]:
    """Extract numeric Evidence facts, refusing ambiguous or malformed input."""
    if revision.kind != ObjectKind.EVIDENCE:
        return {}, None, None

    payload = EvidencePayload.model_validate(revision.payload)
    measurements: dict[str, AnomalyMeasurement] = {}
    for fact in payload.numeric_facts:
        key = _measurement_key(fact)
        if key in measurements:
            return (
                {},
                AnomalyDiagnosticCode.AMBIGUOUS_MEASUREMENT,
                f"Evidence revision {revision.revision} has multiple numeric facts with the same explicit measurement identity '{key}'.",
            )
        try:
            parsed_value = Decimal(fact.value)
        except (InvalidOperation, ValueError):
            return (
                {},
                AnomalyDiagnosticCode.INVALID_MEASUREMENT,
                f"Evidence revision {revision.revision} has a non-decimal numeric value for measurement '{key}'.",
            )
        if not parsed_value.is_finite():
            return (
                {},
                AnomalyDiagnosticCode.INVALID_MEASUREMENT,
                f"Evidence revision {revision.revision} has a non-finite numeric value '{fact.value}' for measurement '{key}'.",
            )
        measurements[key] = _measurement_from_fact(fact)
    return measurements, None, None


def _candidate_id(
    *,
    current: CanonicalRevision,
    previous: CanonicalRevision,
    measurement_key: str,
    prior_value: str,
    current_value: str,
    threshold: AnomalyThreshold,
) -> str:
    identity = {
        "current_value": current_value,
        "measurement_key": measurement_key,
        "object_id": current.object_id,
        "prior_revision": previous.revision,
        "prior_value": prior_value,
        "revision": current.revision,
        "threshold": threshold.model_dump(mode="json"),
    }
    encoded = json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:24]
    return f"anomaly-candidate-{digest}"


def _diagnostic(
    revision: CanonicalRevision,
    code: AnomalyDiagnosticCode,
    explanation: str,
    measurement_key: str | None = None,
) -> AnomalyDiagnostic:
    return AnomalyDiagnostic(
        object_id=revision.object_id,
        revision=revision.revision,
        kind=revision.kind,
        code=code,
        measurement_key=measurement_key,
        explanation=explanation,
    )


def _result_status(
    candidates: Sequence[AnomalyCandidate], diagnostics: Sequence[AnomalyDiagnostic]
) -> str:
    if any(item.code in _INSUFFICIENT_CODES for item in diagnostics):
        return "insufficient"
    if candidates:
        return "ok"
    return "empty"


def compile_anomaly_candidates(
    current_state: Sequence[CanonicalRevision],
    histories: Mapping[str, Sequence[CanonicalRevision]],
    *,
    topic_id: str,
    state_version: int,
    pack: DomainPack | None = None,
) -> AnomalyCandidateResult:
    """Compare current active tracked objects with their latest prior revisions."""
    threshold = _threshold(pack)
    active = sorted(
        [
            revision
            for revision in current_state
            if revision.topic_id == topic_id
            and revision.validity == ValidityStatus.ACTIVE
            and revision.kind in _TRACKED_KINDS
        ],
        key=lambda revision: (revision.object_id, revision.revision, revision.kind.value),
    )
    if not active:
        return AnomalyCandidateResult(
            status="empty",
            topic_id=topic_id,
            state_version=state_version,
            threshold=threshold,
            candidates=[],
            diagnostics=[],
            explanation=(
                "No active Observation, Evidence, or Claim objects exist in the current "
                "canonical State, so no anomaly candidates were evaluated."
            ),
        )

    candidates: list[AnomalyCandidate] = []
    diagnostics: list[AnomalyDiagnostic] = []

    for current in active:
        history = sorted(histories.get(current.object_id, []), key=lambda item: item.revision)
        if not any(item.revision == current.revision for item in history):
            diagnostics.append(
                _diagnostic(
                    current,
                    AnomalyDiagnosticCode.MISSING_HISTORY,
                    f"Current revision {current.revision} is not present in the available history for {current.object_id}.",
                )
            )
            continue

        previous = next(
            (item for item in reversed(history) if item.revision < current.revision),
            None,
        )
        if previous is None:
            diagnostics.append(
                _diagnostic(
                    current,
                    AnomalyDiagnosticCode.MISSING_HISTORY,
                    f"No prior revision is available for {current.object_id}:r{current.revision}; a change cannot be established.",
                )
            )
            continue

        current_measurements, current_error, current_error_text = _measurement_map(current)
        previous_measurements, previous_error, previous_error_text = _measurement_map(previous)
        if current_error is not None or previous_error is not None:
            error = current_error or previous_error
            assert error is not None
            explanation = (
                current_error_text or previous_error_text or "Measurement input is not evaluable."
            )
            diagnostics.append(_diagnostic(current, error, explanation))
            continue
        if not current_measurements or not previous_measurements:
            diagnostics.append(
                _diagnostic(
                    current,
                    AnomalyDiagnosticCode.MISSING_MEASUREMENT,
                    f"A comparable explicit numeric measurement is missing for {current.object_id}:r{current.revision} or its prior revision.",
                )
            )
            continue
        if set(current_measurements) != set(previous_measurements):
            diagnostics.append(
                _diagnostic(
                    current,
                    AnomalyDiagnosticCode.MISSING_MEASUREMENT,
                    f"Current and prior revisions do not expose the same explicit measurement identities: current={sorted(current_measurements)}, prior={sorted(previous_measurements)}.",
                )
            )
            continue

        for measurement_key in sorted(current_measurements):
            current_measurement = current_measurements[measurement_key]
            previous_measurement = previous_measurements[measurement_key]
            try:
                current_value = Decimal(current_measurement.value)
                previous_value = Decimal(previous_measurement.value)
            except (InvalidOperation, ValueError):
                diagnostics.append(
                    _diagnostic(
                        current,
                        AnomalyDiagnosticCode.INVALID_MEASUREMENT,
                        f"Measurement '{measurement_key}' cannot be parsed as a decimal in both revisions.",
                        measurement_key,
                    )
                )
                continue

            delta = current_value - previous_value
            if delta == 0:
                diagnostics.append(
                    _diagnostic(
                        current,
                        AnomalyDiagnosticCode.NO_CHANGE,
                        f"Measurement '{measurement_key}' is unchanged at {current_measurement.value}.",
                        measurement_key,
                    )
                )
                continue
            if previous_value == 0:
                diagnostics.append(
                    _diagnostic(
                        current,
                        AnomalyDiagnosticCode.ZERO_BASELINE,
                        f"Measurement '{measurement_key}' changed from zero, so the configured relative threshold has no evaluable baseline.",
                        measurement_key,
                    )
                )
                continue

            eff_min_dec = (
                pack.threshold_for_measurement(measurement_key)
                if pack is not None
                else MINIMUM_RELATIVE_CHANGE
            )
            eff_min_str = (
                f"{eff_min_dec:.2f}" if eff_min_dec == Decimal("0.10") else str(eff_min_dec)
            )
            eff_threshold = (
                threshold
                if eff_min_str == threshold.minimum_relative_change
                else _threshold(pack, minimum_relative_change=eff_min_str)
            )
            relative_change = abs(delta) / abs(previous_value)
            if relative_change < eff_min_dec:
                diagnostics.append(
                    _diagnostic(
                        current,
                        AnomalyDiagnosticCode.BELOW_THRESHOLD,
                        f"Measurement '{measurement_key}' changed by {_decimal_text(relative_change)}, below the configured minimum relative change of {eff_threshold.minimum_relative_change}.",
                        measurement_key,
                    )
                )
                continue

            detected_change = AnomalyDetectedChange(
                measurement_key=measurement_key,
                prior_value=previous_measurement.value,
                current_value=current_measurement.value,
                absolute_delta=_decimal_text(abs(delta)),
                relative_change=_decimal_text(relative_change),
                direction="increase" if delta > 0 else "decrease",
            )
            candidate = AnomalyCandidate(
                candidate_id=_candidate_id(
                    current=current,
                    previous=previous,
                    measurement_key=measurement_key,
                    prior_value=previous_measurement.value,
                    current_value=current_measurement.value,
                    threshold=eff_threshold,
                ),
                trigger_object_id=current.object_id,
                trigger_revision=current.revision,
                trigger_kind=current.kind,
                current_measurement=current_measurement,
                prior_comparison=AnomalyPriorComparison(
                    object_id=previous.object_id,
                    revision=previous.revision,
                    kind=previous.kind,
                    measurement=previous_measurement,
                ),
                detected_change=detected_change,
                threshold=eff_threshold,
                rationale=(
                    f"{current.object_id}:r{current.revision} changed from "
                    f"{previous_measurement.value} to {current_measurement.value} for "
                    f"{measurement_key}; absolute relative change "
                    f"{_decimal_text(relative_change)} meets the {eff_threshold.minimum_relative_change} threshold."
                ),
                required_evidence=[
                    "A dated primary-source locator for the current measurement.",
                    "The prior and current periods, units, basis, and scale reconciled to the same metric.",
                    "An explanation of the change plus independent corroboration or an explicit unresolved disposition.",
                ],
            )
            candidates.append(candidate)

    candidates.sort(key=lambda item: item.candidate_id)
    diagnostics.sort(
        key=lambda item: (
            item.object_id,
            item.revision,
            item.code.value,
            item.measurement_key or "",
        )
    )
    status = _result_status(candidates, diagnostics)
    if status == "ok":
        explanation = f"Detected {len(candidates)} deterministic material change candidate(s)."
    elif status == "empty":
        explanation = (
            "No material change met the configured threshold; no anomaly candidate was emitted."
        )
    else:
        explanation = (
            "At least one tracked object lacks sufficient prior history or explicit comparable "
            "measurement data; the result is insufficient and must not be treated as no change."
        )
    return AnomalyCandidateResult(
        status=status,
        topic_id=topic_id,
        state_version=state_version,
        threshold=threshold,
        candidates=candidates,
        diagnostics=diagnostics,
        explanation=explanation,
    )


def build_anomaly_candidates(workspace_path: Path) -> AnomalyCandidateResult:
    """Read current State and object histories without mutating the workspace."""
    workspace_config = load_workspace_config(workspace_path)
    try:
        domain_pack: DomainPack | None = load_workspace_domain_pack(workspace_path)
    except DomainPackError:
        domain_pack = None
    authority = StateAuthority(workspace_path)
    try:
        current_state = authority.get_current_state()
        state_version = authority.get_current_state_version()
        histories = {
            revision.object_id: authority.get_object_history(revision.object_id)
            for revision in current_state
            if revision.kind in _TRACKED_KINDS
            and revision.topic_id == workspace_config.topic_id
            and revision.validity == ValidityStatus.ACTIVE
        }
        return compile_anomaly_candidates(
            current_state,
            histories,
            topic_id=workspace_config.topic_id,
            state_version=state_version,
            pack=domain_pack,
        )
    finally:
        authority.close()
