"""Offline WP4 bundle validation and calibration-readiness reporting."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Literal

from pydantic import ValidationError

from irh.application.v04_wp0_gate import evaluate_wp0_readiness
from irh.contracts.forecast import (
    ForecastAdjudication,
    ForecastDirection,
    ForecastEvidenceAvailability,
    ForecastLedgerData,
    ForecastOutcomeLabel,
    ForecastStatus,
)
from irh.contracts.result import ResultPackage
from irh.contracts.review import ReviewPhase, ReviewResult, ReviewTask
from irh.contracts.v04_calibration import (
    V04CalibrationArtifactCheck,
    V04CalibrationCitationJudgment,
    V04CalibrationContinuityJudgment,
    V04CalibrationCostGroup,
    V04CalibrationCostLedgerEvidence,
    V04CalibrationCostSummary,
    V04CalibrationCostSummaryStatus,
    V04CalibrationDecision,
    V04CalibrationEvaluationResults,
    V04CalibrationEvaluationSet,
    V04CalibrationEvaluationSetAttestation,
    V04CalibrationEvaluationSetState,
    V04CalibrationEvidenceArtifact,
    V04CalibrationEvidenceKind,
    V04CalibrationForecastLabelEvidence,
    V04CalibrationGuardrailEvaluationSetCheck,
    V04CalibrationGuardrailMetricId,
    V04CalibrationGuardrailMetricResult,
    V04CalibrationGuardrailMetricStatus,
    V04CalibrationGuardrailSetStatus,
    V04CalibrationInputBundle,
    V04CalibrationLineageStatus,
    V04CalibrationMetricResult,
    V04CalibrationMetricStatus,
    V04CalibrationPersistenceCheck,
    V04CalibrationReport,
    V04CalibrationReviewEvidence,
    V04CalibrationWorkspaceLineage,
)
from irh.contracts.v04_evaluation import (
    V04CohortManifest,
    V04EvaluationContract,
    V04InclusionStatus,
    V04MetricDefinition,
    V04Split,
    V04TargetOperator,
)


class V04CalibrationError(ValueError):
    """An input bundle or referenced calibration artifact failed closed validation."""


def _resolve_verification_artifact(repository_root: Path, reference: str) -> Path:
    relative = Path(reference)
    if (
        relative.is_absolute()
        or ".." in relative.parts
        or relative.parts[:2] != ("docs", "verification")
    ):
        raise V04CalibrationError(
            "artifact reference must be a repository-local docs/verification path"
        )

    root = repository_root.resolve(strict=True)
    artifact = (root / relative).resolve(strict=True)
    try:
        artifact.relative_to(root)
    except ValueError as exc:
        raise V04CalibrationError("artifact reference resolves outside the repository") from exc
    if not artifact.is_file():
        raise V04CalibrationError("artifact reference does not identify a regular file")
    return artifact


def _sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _parse_cost_amount(value: str) -> Decimal | None:
    try:
        amount = Decimal(value)
    except InvalidOperation:
        return None
    return amount if amount.is_finite() else None


def _decimal_exponent(value: Decimal) -> int:
    exponent = value.as_tuple().exponent
    if not isinstance(exponent, int):
        raise ValueError("exact cost subtotal requires finite Decimal values")
    return exponent


def _sum_decimals_exact(values: list[Decimal]) -> Decimal:
    """Sum finite Decimals as scaled integers, without context rounding."""

    exponent = min(_decimal_exponent(value) for value in values)
    total = 0
    for value in values:
        parts = value.as_tuple()
        coefficient = int("".join(str(digit) for digit in parts.digits) or "0")
        scaled = coefficient * (10 ** (_decimal_exponent(value) - exponent))
        total += -scaled if parts.sign else scaled
    digits = tuple(int(digit) for digit in str(abs(total))) if total else (0,)
    return Decimal((int(total < 0), digits, exponent))


def summarize_cost_ledger_records(
    cost_records: list[tuple[str, V04CalibrationCostLedgerEvidence]],
    workspace_lineage: V04CalibrationWorkspaceLineage,
) -> V04CalibrationCostSummary:
    """Report exact supplied-record subtotals only after every row is persisted and verified."""

    if not cost_records:
        return V04CalibrationCostSummary(
            status=V04CalibrationCostSummaryStatus.NOT_APPLICABLE,
            record_count=0,
            persistence_verified_count=0,
            persistence_unverified_count=0,
            persistence_mismatched_count=0,
        )

    reservation_ids = [record.reservation_id for _, record in cost_records]
    if len(reservation_ids) != len(set(reservation_ids)):
        raise V04CalibrationError("duplicate cost-ledger reservation_id in supplied evidence")

    check_by_artifact = {
        check.artifact_id: check
        for check in workspace_lineage.checks
        if check.kind == V04CalibrationEvidenceKind.COST_LEDGER
    }
    verified = 0
    unverified = 0
    mismatched = 0
    for artifact_id, _ in cost_records:
        check = check_by_artifact.get(artifact_id)
        if check is None or check.status == "UNVERIFIED":
            unverified += 1
        elif check.status == "MISMATCH":
            mismatched += 1
        elif check.status == "VERIFIED":
            verified += 1
        else:
            unverified += 1

    record_count = len(cost_records)
    if mismatched:
        return V04CalibrationCostSummary(
            status=V04CalibrationCostSummaryStatus.MISMATCHED_PERSISTENCE,
            record_count=record_count,
            persistence_verified_count=verified,
            persistence_unverified_count=unverified,
            persistence_mismatched_count=mismatched,
        )
    if unverified:
        return V04CalibrationCostSummary(
            status=V04CalibrationCostSummaryStatus.UNVERIFIED_PERSISTENCE,
            record_count=record_count,
            persistence_verified_count=verified,
            persistence_unverified_count=unverified,
            persistence_mismatched_count=0,
        )

    grouped: dict[tuple[str, str, str, str], list[V04CalibrationCostLedgerEvidence]] = {}
    for _, record in cost_records:
        key = (record.run_id, record.kind, record.unit, record.status)
        grouped.setdefault(key, []).append(record)

    groups: list[V04CalibrationCostGroup] = []
    for (run_id, kind, unit, ledger_status), records in sorted(grouped.items()):
        reserved_values: list[Decimal] = []
        actual_values: list[Decimal] = []
        reserved_unparsed = 0
        actual_unparsed = 0
        for record in records:
            reserved = _parse_cost_amount(record.reserved)
            if reserved is None:
                reserved_unparsed += 1
            else:
                reserved_values.append(reserved)
            actual = _parse_cost_amount(record.actual)
            if actual is None:
                actual_unparsed += 1
            else:
                actual_values.append(actual)
        groups.append(
            V04CalibrationCostGroup(
                run_id=run_id,
                kind=kind,
                unit=unit,
                ledger_status=ledger_status,
                record_count=len(records),
                reserved_total=(
                    None if reserved_unparsed else _sum_decimals_exact(reserved_values)
                ),
                actual_total=(None if actual_unparsed else _sum_decimals_exact(actual_values)),
                reserved_unparsed_count=reserved_unparsed,
                actual_unparsed_count=actual_unparsed,
            )
        )

    return V04CalibrationCostSummary(
        status=V04CalibrationCostSummaryStatus.REPORTED_SUPPLIED_RECORDS,
        record_count=record_count,
        persistence_verified_count=verified,
        persistence_unverified_count=0,
        persistence_mismatched_count=0,
        groups=groups,
    )


def _artifact_check(
    artifact: V04CalibrationEvidenceArtifact,
    actual_sha256: str,
    *,
    record_id: str | None = None,
    run_id: str | None = None,
    executor_id: str | None = None,
    reviewer_id: str | None = None,
    review_phase: ReviewPhase | None = None,
    review_task_id: str | None = None,
    sample_id: str | None = None,
    event_group_id: str | None = None,
    label_version: int | None = None,
    policy_id: str | None = None,
    policy_version: str | None = None,
    attempt_key: str | None = None,
    record_status: str | None = None,
    simulated: bool | None = None,
    tokens_used: int | None = None,
    reserved_cost: str | None = None,
    reported_cost: str | None = None,
    cost_unit: str | None = None,
    external_calls: int | None = None,
) -> V04CalibrationArtifactCheck:
    return V04CalibrationArtifactCheck(
        artifact_id=artifact.artifact_id,
        kind=artifact.kind,
        reference=artifact.reference,
        expected_sha256=artifact.sha256,
        actual_sha256=actual_sha256,
        verified=True,
        record_id=record_id,
        run_id=run_id,
        executor_id=executor_id,
        reviewer_id=reviewer_id,
        review_phase=review_phase,
        review_task_id=review_task_id,
        sample_id=sample_id,
        event_group_id=event_group_id,
        label_version=label_version,
        policy_id=policy_id,
        policy_version=policy_version,
        attempt_key=attempt_key,
        record_status=record_status,
        simulated=simulated,
        tokens_used=tokens_used,
        reserved_cost=reserved_cost,
        reported_cost=reported_cost,
        cost_unit=cost_unit,
        external_calls=external_calls,
    )


def _normalize_evidence_artifact(
    artifact: V04CalibrationEvidenceArtifact,
    content: bytes,
    actual_sha256: str,
    manifest: V04CohortManifest,
    expected_label_version: str | None = None,
) -> V04CalibrationArtifactCheck:
    """Validate an artifact's content against its declared kind and extract its lineage."""

    if actual_sha256 != artifact.sha256:
        raise V04CalibrationError(
            f"evidence artifact SHA-256 mismatch for '{artifact.artifact_id}': "
            f"expected {artifact.sha256}, found {actual_sha256}"
        )

    try:
        if artifact.kind == V04CalibrationEvidenceKind.FORECAST_LABEL:
            forecast_record = V04CalibrationForecastLabelEvidence.model_validate_json(content)
            assignments = {item.sample_id: item for item in manifest.assignments}
            assignment = assignments.get(forecast_record.sample_id)
            if assignment is None:
                raise V04CalibrationError(
                    f"forecast_label evidence references sample '{forecast_record.sample_id}' "
                    "outside the frozen cohort"
                )
            if assignment.event_group_id != forecast_record.event_group_id:
                raise V04CalibrationError(
                    f"forecast_label event group does not match sample '{forecast_record.sample_id}'"
                )
            raw_ledger = forecast_record.forecast.payload["forecast_ledger"]
            ledger = ForecastLedgerData.model_validate(raw_ledger)
            if assignment.inclusion_status == V04InclusionStatus.INCLUDED:
                if (
                    expected_label_version is not None
                    and assignment.label_version != expected_label_version
                ):
                    raise V04CalibrationError(
                        f"forecast label version does not match sample '{forecast_record.sample_id}'"
                    )
                if ledger.policy_version != assignment.policy_version:
                    raise V04CalibrationError(
                        f"forecast policy version does not match sample '{forecast_record.sample_id}'"
                    )
                if ledger.terms.as_of_cutoff != assignment.cutoff_at:
                    raise V04CalibrationError(
                        f"forecast cutoff does not match sample '{forecast_record.sample_id}'"
                    )
            return _artifact_check(
                artifact,
                actual_sha256,
                record_id=forecast_record.adjudication.label_id,
                run_id=ledger.research_run_id,
                label_version=forecast_record.adjudication.label_version,
                policy_id=ledger.policy_id,
                policy_version=ledger.policy_version,
                sample_id=forecast_record.sample_id,
                event_group_id=forecast_record.event_group_id,
                record_status=forecast_record.adjudication.label.value,
            )

        if artifact.kind == V04CalibrationEvidenceKind.EXECUTOR_RESULT:
            executor_record = ResultPackage.model_validate_json(content)
            return _artifact_check(
                artifact,
                actual_sha256,
                record_id=executor_record.run_id,
                run_id=executor_record.run_id,
                executor_id=executor_record.executor_id,
                record_status=executor_record.completeness.value,
                simulated=executor_record.simulated,
                tokens_used=executor_record.usage.tokens_used,
                reported_cost=executor_record.usage.cost_usd,
                cost_unit="USD" if executor_record.usage.cost_usd is not None else None,
                external_calls=executor_record.usage.external_calls,
            )

        if artifact.kind == V04CalibrationEvidenceKind.REVIEW_RESULT:
            review_record = V04CalibrationReviewEvidence.model_validate_json(content)
            return _artifact_check(
                artifact,
                actual_sha256,
                record_id=review_record.result.result_id,
                run_id=review_record.task.run_id,
                reviewer_id=review_record.result.reviewer_id,
                review_phase=review_record.task.phase,
                review_task_id=review_record.task.task_id,
                record_status=review_record.result.verdict.value,
                simulated=review_record.result.simulated,
            )

        if artifact.kind == V04CalibrationEvidenceKind.COST_LEDGER:
            cost_record = V04CalibrationCostLedgerEvidence.model_validate_json(content)
            return _artifact_check(
                artifact,
                actual_sha256,
                record_id=cost_record.reservation_id,
                run_id=cost_record.run_id,
                attempt_key=cost_record.attempt_key,
                record_status=cost_record.status,
                reserved_cost=cost_record.reserved,
                reported_cost=cost_record.actual,
                cost_unit=cost_record.unit,
            )
    except ValidationError as exc:
        raise V04CalibrationError(
            f"{artifact.kind.value} evidence artifact is invalid: {exc}"
        ) from exc

    raise V04CalibrationError(f"unsupported calibration evidence kind '{artifact.kind.value}'")


def compute_forecast_brier_metrics(
    manifest: V04CohortManifest,
    forecast_labels: list[V04CalibrationForecastLabelEvidence],
    *,
    applicable_event_group_ids: list[str],
    sample_ready: bool,
    persistence_verified_label_ids: set[str] | None = None,
) -> list[V04CalibrationMetricResult]:
    """Compute only the frozen report-only binary forecast Brier metric.

    The manifest defines the unit and split. Missing labels and non-scoreable
    outcomes remain visible as disjoint exclusions; no record is coerced to a
    binary outcome. A blocked sample gate withholds numeric scores.
    """

    assignments_by_sample = {item.sample_id: item for item in manifest.assignments}
    persistence_verified_label_ids = persistence_verified_label_ids or set()
    labels_by_sample: dict[str, V04CalibrationForecastLabelEvidence] = {}
    for label_record in forecast_labels:
        assignment = assignments_by_sample.get(label_record.sample_id)
        if assignment is None:
            raise V04CalibrationError(
                f"forecast label evidence references sample '{label_record.sample_id}' outside the frozen cohort"
            )
        if label_record.event_group_id != assignment.event_group_id:
            raise V04CalibrationError(
                f"forecast label event group does not match sample '{label_record.sample_id}'"
            )
        if label_record.sample_id in labels_by_sample:
            raise V04CalibrationError(
                f"duplicate forecast-label evidence for sample '{label_record.sample_id}'"
            )
        labels_by_sample[label_record.sample_id] = label_record

    applicable_groups = set(applicable_event_group_ids)
    scoped_assignments = [
        assignment
        for assignment in manifest.assignments
        if assignment.inclusion_status == V04InclusionStatus.INCLUDED
        and assignment.event_group_id in applicable_groups
    ]
    splits = sorted(
        {assignment.split for assignment in scoped_assignments if assignment.split is not None},
        key=lambda split: split.value,
    )
    results: list[V04CalibrationMetricResult] = []

    for split in splits:
        assignments = [item for item in scoped_assignments if item.split == split]
        exclusion_counts: dict[str, int] = {}
        scored_sample_ids: list[str] = []
        numerator = Decimal("0")
        eligible_count = 0
        matured_count = 0
        resolved_count = 0
        unresolved_count = 0
        not_due_count = 0
        forecast_evidence_count = 0
        persistence_verified_count = 0
        has_unverified_persistence = False

        def exclude(reason: str, counts: dict[str, int] = exclusion_counts) -> None:
            counts[reason] = counts.get(reason, 0) + 1

        for assignment in assignments:
            record = labels_by_sample.get(assignment.sample_id)
            if record is None:
                exclude("missing forecast/label evidence")
                continue

            forecast_evidence_count += 1
            if record.adjudication.label_id not in persistence_verified_label_ids:
                has_unverified_persistence = True
                exclude("unverified persisted Run lineage")
                continue
            persistence_verified_count += 1
            raw_ledger = record.forecast.payload.get("forecast_ledger")
            if not isinstance(raw_ledger, dict):
                raise V04CalibrationError(
                    f"forecast label evidence for sample '{record.sample_id}' is missing Forecast Ledger data"
                )
            ledger = ForecastLedgerData.model_validate(raw_ledger)
            if ledger.policy_version != assignment.policy_version:
                raise V04CalibrationError(
                    f"forecast policy version does not match sample '{record.sample_id}'"
                )
            if ledger.terms.as_of_cutoff != assignment.cutoff_at:
                raise V04CalibrationError(
                    f"forecast cutoff does not match sample '{record.sample_id}'"
                )
            if ledger.status == ForecastStatus.VOIDED:
                exclude("voided forecast")
                continue
            if ledger.status == ForecastStatus.UNRESOLVED:
                exclude("unresolved forecast lifecycle")
                continue
            if ledger.terms.probability is None:
                exclude("probability not registered at cutoff")
                continue
            if ledger.terms.direction not in {
                ForecastDirection.EVENT_OCCURS,
                ForecastDirection.EVENT_DOES_NOT_OCCUR,
            }:
                exclude("non-binary forecast")
                continue

            eligible_count += 1
            adjudication = record.adjudication
            is_mature = adjudication.adjudicated_at >= ledger.terms.horizon_end
            if is_mature:
                matured_count += 1
            elif adjudication.label in {
                ForecastOutcomeLabel.HIT,
                ForecastOutcomeLabel.MISS,
                ForecastOutcomeLabel.MIXED,
            }:
                raise V04CalibrationError(
                    f"resolved label for sample '{record.sample_id}' predates its resolution deadline"
                )

            if adjudication.label == ForecastOutcomeLabel.NOT_DUE:
                not_due_count += 1
                exclude("NOT_DUE")
                continue
            if adjudication.label == ForecastOutcomeLabel.UNRESOLVED:
                unresolved_count += 1
                exclude("UNRESOLVED")
                continue
            if adjudication.label == ForecastOutcomeLabel.MIXED:
                exclude("non-binary outcome")
                continue

            if not is_mature:
                exclude("forecast not mature")
                continue
            if any(
                evidence.availability != ForecastEvidenceAvailability.AVAILABLE
                for evidence in adjudication.evidence
            ):
                exclude("unavailable resolution evidence")
                continue
            if any(evidence.synthetic for evidence in adjudication.evidence):
                exclude("synthetic resolution evidence")
                continue

            outcome = (
                Decimal("1") if adjudication.label == ForecastOutcomeLabel.HIT else Decimal("0")
            )
            difference = ledger.terms.probability - outcome
            numerator += difference * difference
            resolved_count += 1
            scored_sample_ids.append(record.sample_id)

        denominator = resolved_count
        if not sample_ready:
            status = V04CalibrationMetricStatus.BLOCKED_SAMPLE_GATE
            score_numerator = None
            score_value = None
        elif has_unverified_persistence:
            status = V04CalibrationMetricStatus.BLOCKED_RUN_LINEAGE
            score_numerator = None
            score_value = None
        elif denominator == 0:
            status = V04CalibrationMetricStatus.INSUFFICIENT_SAMPLE
            score_numerator = None
            score_value = None
        else:
            status = V04CalibrationMetricStatus.COMPUTED_REPORT_ONLY
            score_numerator = numerator
            score_value = numerator / Decimal(denominator)

        results.append(
            V04CalibrationMetricResult(
                metric_id="forecast_brier_score",
                status=status,
                split=split,
                event_group_ids=sorted({item.event_group_id for item in assignments}),
                cohort_assignment_count=len(assignments),
                forecast_evidence_count=forecast_evidence_count,
                persistence_verified_count=persistence_verified_count,
                eligible_count=eligible_count,
                matured_count=matured_count,
                resolved_count=resolved_count,
                unresolved_count=unresolved_count,
                not_due_count=not_due_count,
                excluded_count=sum(exclusion_counts.values()),
                exclusion_counts=exclusion_counts,
                numerator=score_numerator,
                denominator=denominator,
                value=score_value,
                scored_sample_ids=scored_sample_ids,
            )
        )
    return results


_WP0_QUALITY_GUARDRAIL_IDS: tuple[V04CalibrationGuardrailMetricId, ...] = (
    "major_conclusion_traceability_rate",
    "major_error_acceptance",
    "correct_sample_acceptance_rate",
    "citation_relationship_accuracy",
    "fixed_continuity_questions_verified",
)


def _guardrail_target_met(value: Decimal, definition: V04MetricDefinition) -> bool:
    if definition.target is None:
        raise V04CalibrationError(f"guardrail '{definition.metric_id}' has no frozen target")
    target = Decimal(str(definition.target))
    if definition.target_operator == V04TargetOperator.MINIMUM:
        return value >= target
    if definition.target_operator == V04TargetOperator.MAXIMUM:
        return value <= target
    if definition.target_operator == V04TargetOperator.EXACT:
        return value == target
    raise V04CalibrationError(
        f"guardrail '{definition.metric_id}' has no applicable target operator"
    )


def compute_wp0_quality_guardrails(
    contract: V04EvaluationContract,
    evaluation_set: V04CalibrationEvaluationSet | None,
    *,
    evaluation_results: V04CalibrationEvaluationResults | None = None,
    set_status: V04CalibrationGuardrailSetStatus,
) -> list[V04CalibrationGuardrailMetricResult]:
    """Compute only the five frozen WP0 quality guardrails from an independent case set."""

    if (
        evaluation_set is not None
        and evaluation_set.state != V04CalibrationEvaluationSetState.FROZEN
    ):
        set_status = V04CalibrationGuardrailSetStatus.NOT_FROZEN
    elif evaluation_set is not None and evaluation_set.synthetic:
        set_status = V04CalibrationGuardrailSetStatus.SYNTHETIC_TEST_ONLY
    elif (
        evaluation_set is not None
        and evaluation_results is None
        and set_status == V04CalibrationGuardrailSetStatus.FROZEN_AND_ATTESTED
    ):
        set_status = V04CalibrationGuardrailSetStatus.RESULTS_NOT_SUPPLIED

    definitions_by_id = {
        definition.metric_id: definition
        for definition in contract.metrics
        if definition.metric_id in _WP0_QUALITY_GUARDRAIL_IDS
    }
    missing_definitions = [
        metric_id for metric_id in _WP0_QUALITY_GUARDRAIL_IDS if metric_id not in definitions_by_id
    ]
    if missing_definitions:
        raise V04CalibrationError(
            "WP0 contract is missing required quality guardrail definitions: "
            + ", ".join(missing_definitions)
        )
    if any(
        definitions_by_id[metric_id].use.value != "GUARDRAIL"
        for metric_id in _WP0_QUALITY_GUARDRAIL_IDS
    ):
        raise V04CalibrationError("all five WP4 quality metrics must remain GUARDRAIL metrics")

    cases = [] if evaluation_set is None else evaluation_set.cases
    observed_decisions = (
        {}
        if evaluation_results is None
        else {item.case_id: item.observed_decision for item in evaluation_results.case_decisions}
    )
    accepted_case_count = sum(
        case.expected_decision == V04CalibrationDecision.ACCEPT for case in cases
    )
    rejected_case_count = sum(
        case.expected_decision == V04CalibrationDecision.REJECT for case in cases
    )
    case_floor_met = (
        accepted_case_count >= contract.sample_gate.minimum_frozen_accept_cases
        and rejected_case_count >= contract.sample_gate.minimum_frozen_reject_cases
    )

    metric_counts: dict[str, tuple[int, int, int]] = {}
    major_conclusions = [] if evaluation_results is None else evaluation_results.major_conclusions
    accepted_major = [
        item for item in major_conclusions if item.accepted and item.independently_labeled_major
    ]
    metric_counts["major_conclusion_traceability_rate"] = (
        sum(
            all(
                value is not None and bool(value.strip())
                for value in (
                    item.object_version,
                    item.source_locator,
                    item.run_id,
                    item.qa_record_id,
                    item.commit_id,
                )
            )
            for item in accepted_major
        ),
        len(accepted_major),
        0,
    )

    major_error_cases = [case for case in cases if case.major_error is True]
    metric_counts["major_error_acceptance"] = (
        sum(
            observed_decisions.get(case.case_id) == V04CalibrationDecision.ACCEPT
            for case in major_error_cases
        ),
        len(major_error_cases),
        sum(
            case.expected_decision == V04CalibrationDecision.REJECT and case.major_error is None
            for case in cases
        ),
    )

    positive_cases = [
        case for case in cases if case.expected_decision == V04CalibrationDecision.ACCEPT
    ]
    metric_counts["correct_sample_acceptance_rate"] = (
        sum(
            observed_decisions.get(case.case_id) == V04CalibrationDecision.ACCEPT
            for case in positive_cases
        ),
        len(positive_cases),
        sum(
            case.case_id not in observed_decisions
            or observed_decisions[case.case_id] == V04CalibrationDecision.UNRESOLVED
            for case in positive_cases
        ),
    )

    accepted_links = (
        []
        if evaluation_results is None
        else [link for link in evaluation_results.citation_links if link.accepted]
    )
    adjudicable_links = [
        link
        for link in accepted_links
        if link.judgment != V04CalibrationCitationJudgment.UNRESOLVED
    ]
    metric_counts["citation_relationship_accuracy"] = (
        sum(link.judgment == V04CalibrationCitationJudgment.SUPPORTS for link in adjudicable_links),
        len(adjudicable_links),
        len(accepted_links) - len(adjudicable_links),
    )

    preregistered_question_ids = (
        [] if evaluation_set is None else evaluation_set.preregistered_critical_question_ids
    )
    continuity_results = (
        {}
        if evaluation_results is None
        else {item.question_id: item for item in evaluation_results.continuity_results}
    )
    continuity_unresolved = sum(
        question_id not in continuity_results
        or continuity_results[question_id].judgment == V04CalibrationContinuityJudgment.UNRESOLVED
        for question_id in preregistered_question_ids
    )
    metric_counts["fixed_continuity_questions_verified"] = (
        sum(
            question_id in continuity_results
            and continuity_results[question_id].judgment
            == V04CalibrationContinuityJudgment.VERIFIED
            for question_id in preregistered_question_ids
        ),
        len(preregistered_question_ids),
        continuity_unresolved,
    )

    set_block_status = {
        V04CalibrationGuardrailSetStatus.NOT_SUPPLIED: (
            V04CalibrationGuardrailMetricStatus.BLOCKED_NO_EVALUATION_SET
        ),
        V04CalibrationGuardrailSetStatus.RESULTS_NOT_SUPPLIED: (
            V04CalibrationGuardrailMetricStatus.BLOCKED_NO_EVALUATION_RESULTS
        ),
        V04CalibrationGuardrailSetStatus.RESULTS_INCOMPLETE: (
            V04CalibrationGuardrailMetricStatus.BLOCKED_INCOMPLETE_EVALUATION_RESULTS
        ),
        V04CalibrationGuardrailSetStatus.INSUFFICIENT_SAMPLE: (
            V04CalibrationGuardrailMetricStatus.INSUFFICIENT_SAMPLE
        ),
        V04CalibrationGuardrailSetStatus.NOT_FROZEN: (
            V04CalibrationGuardrailMetricStatus.BLOCKED_NOT_FROZEN
        ),
        V04CalibrationGuardrailSetStatus.SYNTHETIC_TEST_ONLY: (
            V04CalibrationGuardrailMetricStatus.SYNTHETIC_TEST_ONLY
        ),
        V04CalibrationGuardrailSetStatus.ATTESTATION_UNVERIFIED: (
            V04CalibrationGuardrailMetricStatus.BLOCKED_ATTESTATION
        ),
    }
    results: list[V04CalibrationGuardrailMetricResult] = []
    for metric_id in _WP0_QUALITY_GUARDRAIL_IDS:
        definition = definitions_by_id[metric_id]
        numerator_count, denominator, unresolved_count = metric_counts[metric_id]
        target = Decimal(str(definition.target))
        if set_status in set_block_status:
            status = set_block_status[set_status]
            numerator: Decimal | None = None
            value: Decimal | None = None
            target_met = None
        elif not case_floor_met:
            status = V04CalibrationGuardrailMetricStatus.INSUFFICIENT_SAMPLE
            numerator = None
            value = None
            target_met = None
        elif denominator == 0 or (
            metric_id == "fixed_continuity_questions_verified"
            and contract.continuity_gate is not None
            and denominator < contract.continuity_gate.minimum_preregistered_critical_questions
        ):
            status = V04CalibrationGuardrailMetricStatus.INSUFFICIENT_SAMPLE
            numerator = None
            value = None
            target_met = None
        else:
            status = V04CalibrationGuardrailMetricStatus.COMPUTED_GUARDRAIL
            numerator = Decimal(numerator_count)
            value = (
                Decimal(numerator_count)
                if metric_id == "major_error_acceptance"
                else Decimal(numerator_count) / Decimal(denominator)
            )
            target_met = _guardrail_target_met(value, definition)
        results.append(
            V04CalibrationGuardrailMetricResult(
                metric_id=metric_id,
                status=status,
                numerator=numerator,
                denominator=denominator,
                value=value,
                target=target,
                target_operator=definition.target_operator,
                target_met=target_met,
                unresolved_count=unresolved_count,
            )
        )
    return results


def _workspace_record_path(workspace_path: Path, directory: str, record_id: str) -> Path:
    if not record_id or Path(record_id).name != record_id or record_id in {".", ".."}:
        raise ValueError("persisted record ID is not a safe workspace filename")
    root = (workspace_path / directory).resolve(strict=True)
    path = (root / f"{record_id}.json").resolve(strict=True)
    if not path.is_relative_to(root) or not path.is_file():
        raise ValueError("persisted review record is not a regular file in its workspace directory")
    return path


def _require_persisted_run(connection: sqlite3.Connection, run_id: str) -> None:
    row = connection.execute("SELECT run_id FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    if row is None:
        raise ValueError(f"Run '{run_id}' does not exist in the frozen workspace database")


def _check_persisted_artifact(
    connection: sqlite3.Connection,
    workspace_path: Path,
    artifact: V04CalibrationEvidenceArtifact,
    artifact_check: V04CalibrationArtifactCheck,
    content: bytes,
) -> V04CalibrationPersistenceCheck:
    persisted_record_id = artifact_check.record_id
    try:
        if artifact.kind == V04CalibrationEvidenceKind.FORECAST_LABEL:
            forecast_evidence = V04CalibrationForecastLabelEvidence.model_validate_json(content)
            ledger = ForecastLedgerData.model_validate(
                forecast_evidence.forecast.payload["forecast_ledger"]
            )
            _require_persisted_run(connection, ledger.research_run_id)
            revision_row = connection.execute(
                """SELECT r.payload_json, c.run_id
                   FROM canonical_revisions AS r
                   JOIN commits AS c ON c.commit_id = r.commit_id
                   WHERE r.object_id = ? AND r.revision = ? AND r.kind = 'claim'""",
                (forecast_evidence.forecast.object_id, forecast_evidence.forecast.revision),
            ).fetchone()
            if revision_row is None:
                raise ValueError("forecast Claim revision is absent from canonical state")
            if json.loads(revision_row["payload_json"]) != forecast_evidence.forecast.payload:
                raise ValueError("persisted forecast Claim payload does not match the evidence")
            if revision_row["run_id"] != ledger.research_run_id:
                raise ValueError("forecast Claim commit Run does not match its Forecast Ledger")

            label = forecast_evidence.adjudication
            label_row = connection.execute(
                """SELECT run_id, record_kind, payload_json
                   FROM run_records WHERE record_id = ?""",
                (label.label_id,),
            ).fetchone()
            if label_row is None:
                raise ValueError("forecast outcome label is absent from persisted Run records")
            if (
                label_row["record_kind"] != "forecast_outcome_label"
                or label_row["run_id"] != label.label_id
            ):
                raise ValueError("forecast outcome label Run record identity does not match")
            _require_persisted_run(connection, label_row["run_id"])
            persisted_label = ForecastAdjudication.model_validate_json(label_row["payload_json"])
            if persisted_label.model_dump(mode="json") != label.model_dump(mode="json"):
                raise ValueError("persisted forecast outcome label does not match the evidence")

        elif artifact.kind == V04CalibrationEvidenceKind.EXECUTOR_RESULT:
            package = ResultPackage.model_validate_json(content)
            _require_persisted_run(connection, package.run_id)
            rows = connection.execute(
                """SELECT record_id, input_digest, payload_json
                   FROM run_records WHERE run_id = ? AND record_kind = 'executor_result'""",
                (package.run_id,),
            ).fetchall()
            matching = [
                row
                for row in rows
                if row["input_digest"] == package.compute_hash()
                and ResultPackage.model_validate_json(row["payload_json"]).model_dump(mode="json")
                == package.model_dump(mode="json")
            ]
            if len(matching) != 1:
                raise ValueError("executor result does not have exactly one matching Run record")
            persisted_record_id = matching[0]["record_id"]

        elif artifact.kind == V04CalibrationEvidenceKind.REVIEW_RESULT:
            review_evidence = V04CalibrationReviewEvidence.model_validate_json(content)
            _require_persisted_run(connection, review_evidence.task.run_id)
            task_path = _workspace_record_path(
                workspace_path, "review_tasks", review_evidence.task.task_id
            )
            result_path = _workspace_record_path(
                workspace_path, "review_results", review_evidence.result.result_id
            )
            persisted_task = ReviewTask.model_validate_json(task_path.read_bytes())
            persisted_result = ReviewResult.model_validate_json(result_path.read_bytes())
            if persisted_task.model_dump(mode="json") != review_evidence.task.model_dump(
                mode="json"
            ):
                raise ValueError("persisted review task does not match the evidence")
            if persisted_result.model_dump(mode="json") != review_evidence.result.model_dump(
                mode="json"
            ):
                raise ValueError("persisted review result does not match the evidence")

        elif artifact.kind == V04CalibrationEvidenceKind.COST_LEDGER:
            cost = V04CalibrationCostLedgerEvidence.model_validate_json(content)
            _require_persisted_run(connection, cost.run_id)
            row = connection.execute(
                """SELECT run_id, attempt_key, kind, reserved, actual, unit, status
                   FROM budget_ledger WHERE reservation_id = ?""",
                (cost.reservation_id,),
            ).fetchone()
            if row is None:
                raise ValueError("cost entry is absent from the persisted budget ledger")
            expected = (
                cost.run_id,
                cost.attempt_key,
                cost.kind,
                cost.reserved,
                cost.actual,
                cost.unit,
                cost.status,
            )
            actual = tuple(
                row[key]
                for key in ("run_id", "attempt_key", "kind", "reserved", "actual", "unit", "status")
            )
            if actual != expected:
                raise ValueError("persisted cost ledger values do not match the evidence")
        else:
            raise ValueError(f"unsupported evidence kind '{artifact.kind.value}'")

        return V04CalibrationPersistenceCheck(
            artifact_id=artifact.artifact_id,
            kind=artifact.kind,
            record_id=persisted_record_id,
            run_id=artifact_check.run_id,
            status="VERIFIED",
            reason="The declared artifact matches its persisted record and referenced Run.",
        )
    except FileNotFoundError as exc:
        return V04CalibrationPersistenceCheck(
            artifact_id=artifact.artifact_id,
            kind=artifact.kind,
            record_id=artifact_check.record_id,
            run_id=artifact_check.run_id,
            status="MISMATCH",
            reason=f"Persisted lineage did not match: {exc}",
        )
    except (OSError, sqlite3.Error) as exc:
        return V04CalibrationPersistenceCheck(
            artifact_id=artifact.artifact_id,
            kind=artifact.kind,
            record_id=artifact_check.record_id,
            run_id=artifact_check.run_id,
            status="UNVERIFIED",
            reason=f"Persisted lineage could not be read: {exc}",
        )
    except (ValueError, KeyError, IndexError, ValidationError) as exc:
        return V04CalibrationPersistenceCheck(
            artifact_id=artifact.artifact_id,
            kind=artifact.kind,
            record_id=artifact_check.record_id,
            run_id=artifact_check.run_id,
            status="MISMATCH",
            reason=f"Persisted lineage did not match: {exc}",
        )


def verify_workspace_lineage(
    bundle: V04CalibrationInputBundle,
    artifact_checks: list[V04CalibrationArtifactCheck],
    artifact_contents: dict[str, bytes],
    workspace_path: Path | None,
) -> V04CalibrationWorkspaceLineage:
    """Cross-check evidence against an explicitly hash-pinned, read-only workspace snapshot."""

    if not bundle.evidence_artifacts:
        return V04CalibrationWorkspaceLineage(status=V04CalibrationLineageStatus.NOT_APPLICABLE)

    reason = None
    if workspace_path is None:
        reason = "No workspace was supplied for persisted Run verification."
    elif bundle.workspace_database_sha256 is None:
        reason = "The input bundle does not pin a workspace database SHA-256."
    if reason is not None:
        return V04CalibrationWorkspaceLineage(
            status=V04CalibrationLineageStatus.UNVERIFIED,
            expected_database_sha256=bundle.workspace_database_sha256,
            checks=[
                V04CalibrationPersistenceCheck(
                    artifact_id=artifact.artifact_id,
                    kind=artifact.kind,
                    record_id=check.record_id,
                    run_id=check.run_id,
                    status="UNVERIFIED",
                    reason=reason,
                )
                for artifact, check in zip(bundle.evidence_artifacts, artifact_checks, strict=True)
            ],
        )

    assert workspace_path is not None
    db_path = workspace_path / "state.sqlite3"
    wal_path = Path(f"{db_path}-wal")
    try:
        if not db_path.is_file():
            raise OSError("workspace state.sqlite3 is missing")
        if wal_path.exists() and wal_path.stat().st_size > 0:
            raise OSError("workspace has an uncheckpointed SQLite WAL; snapshot is not stable")
        actual_hash = _file_sha256(db_path)
    except OSError as exc:
        return V04CalibrationWorkspaceLineage(
            status=V04CalibrationLineageStatus.UNVERIFIED,
            expected_database_sha256=bundle.workspace_database_sha256,
            checks=[
                V04CalibrationPersistenceCheck(
                    artifact_id=artifact.artifact_id,
                    kind=artifact.kind,
                    record_id=check.record_id,
                    run_id=check.run_id,
                    status="UNVERIFIED",
                    reason=f"Workspace snapshot could not be read safely: {exc}",
                )
                for artifact, check in zip(bundle.evidence_artifacts, artifact_checks, strict=True)
            ],
        )

    if actual_hash != bundle.workspace_database_sha256:
        return V04CalibrationWorkspaceLineage(
            status=V04CalibrationLineageStatus.MISMATCH,
            expected_database_sha256=bundle.workspace_database_sha256,
            actual_database_sha256=actual_hash,
            checks=[
                V04CalibrationPersistenceCheck(
                    artifact_id=artifact.artifact_id,
                    kind=artifact.kind,
                    record_id=check.record_id,
                    run_id=check.run_id,
                    status="MISMATCH",
                    reason="Workspace database SHA-256 does not match the frozen input bundle.",
                )
                for artifact, check in zip(bundle.evidence_artifacts, artifact_checks, strict=True)
            ],
        )

    uri = f"{db_path.resolve(strict=True).as_uri()}?mode=ro&immutable=1"
    try:
        with closing(sqlite3.connect(uri, uri=True)) as connection:
            connection.row_factory = sqlite3.Row
            checks = [
                _check_persisted_artifact(
                    connection,
                    workspace_path,
                    artifact,
                    artifact_check,
                    artifact_contents[artifact.artifact_id],
                )
                for artifact, artifact_check in zip(
                    bundle.evidence_artifacts, artifact_checks, strict=True
                )
            ]
    except (OSError, sqlite3.Error) as exc:
        checks = [
            V04CalibrationPersistenceCheck(
                artifact_id=artifact.artifact_id,
                kind=artifact.kind,
                record_id=check.record_id,
                run_id=check.run_id,
                status="UNVERIFIED",
                reason=f"Read-only workspace database access failed: {exc}",
            )
            for artifact, check in zip(bundle.evidence_artifacts, artifact_checks, strict=True)
        ]

    try:
        final_hash = _file_sha256(db_path)
        wal_changed = wal_path.exists() and wal_path.stat().st_size > 0
    except OSError:
        final_hash = ""
        wal_changed = True
    if final_hash != actual_hash or wal_changed:
        checks = [
            check.model_copy(
                update={
                    "status": "UNVERIFIED",
                    "reason": "Workspace database changed during read-only lineage verification.",
                }
            )
            for check in checks
        ]
        status = V04CalibrationLineageStatus.UNVERIFIED
    elif any(check.status == "MISMATCH" for check in checks):
        status = V04CalibrationLineageStatus.MISMATCH
    elif any(check.status == "UNVERIFIED" for check in checks):
        status = V04CalibrationLineageStatus.UNVERIFIED
    else:
        status = V04CalibrationLineageStatus.VERIFIED

    reported_hash = final_hash if len(final_hash) == 64 else actual_hash
    return V04CalibrationWorkspaceLineage(
        status=status,
        expected_database_sha256=bundle.workspace_database_sha256,
        actual_database_sha256=reported_hash,
        checks=checks,
    )


def _load_guardrail_evaluation_set(
    bundle: V04CalibrationInputBundle,
    repository_root: Path,
    *,
    contract_sha256: str,
    contract: V04EvaluationContract,
) -> tuple[
    V04CalibrationEvaluationSet | None,
    V04CalibrationEvaluationResults | None,
    V04CalibrationGuardrailEvaluationSetCheck,
    V04CalibrationGuardrailSetStatus,
]:
    if bundle.guardrail_evaluation_set_reference is None:
        return (
            None,
            None,
            V04CalibrationGuardrailEvaluationSetCheck(
                status=V04CalibrationGuardrailSetStatus.NOT_SUPPLIED,
                case_count=0,
                expected_accept_count=0,
                expected_reject_count=0,
                critical_question_count=0,
                reason="No separately frozen WP4 quality evaluation set was supplied.",
            ),
            V04CalibrationGuardrailSetStatus.NOT_SUPPLIED,
        )

    assert bundle.guardrail_evaluation_set_sha256 is not None
    assert bundle.guardrail_attestation_reference is not None
    assert bundle.guardrail_attestation_sha256 is not None
    set_path = _resolve_verification_artifact(
        repository_root, bundle.guardrail_evaluation_set_reference
    )
    set_bytes = set_path.read_bytes()
    actual_set_sha256 = _sha256(set_bytes)
    if actual_set_sha256 != bundle.guardrail_evaluation_set_sha256:
        raise V04CalibrationError(
            "guardrail evaluation-set SHA-256 mismatch: "
            f"expected {bundle.guardrail_evaluation_set_sha256}, found {actual_set_sha256}"
        )
    try:
        evaluation_set = V04CalibrationEvaluationSet.model_validate_json(set_bytes)
    except ValidationError as exc:
        raise V04CalibrationError(f"invalid WP4 guardrail evaluation set: {exc}") from exc

    attestation_path = _resolve_verification_artifact(
        repository_root, bundle.guardrail_attestation_reference
    )
    attestation_bytes = attestation_path.read_bytes()
    actual_attestation_sha256 = _sha256(attestation_bytes)
    if actual_attestation_sha256 != bundle.guardrail_attestation_sha256:
        raise V04CalibrationError(
            "guardrail attestation SHA-256 mismatch: "
            f"expected {bundle.guardrail_attestation_sha256}, found {actual_attestation_sha256}"
        )
    try:
        attestation = V04CalibrationEvaluationSetAttestation.model_validate_json(attestation_bytes)
    except ValidationError as exc:
        raise V04CalibrationError(f"invalid WP4 guardrail attestation: {exc}") from exc

    evaluation_results: V04CalibrationEvaluationResults | None = None
    result_sha256: str | None = None
    if bundle.guardrail_evaluation_results_reference is not None:
        assert bundle.guardrail_evaluation_results_sha256 is not None
        results_path = _resolve_verification_artifact(
            repository_root, bundle.guardrail_evaluation_results_reference
        )
        results_bytes = results_path.read_bytes()
        result_sha256 = _sha256(results_bytes)
        if result_sha256 != bundle.guardrail_evaluation_results_sha256:
            raise V04CalibrationError(
                "guardrail evaluation-results SHA-256 mismatch: "
                f"expected {bundle.guardrail_evaluation_results_sha256}, found {result_sha256}"
            )
        try:
            evaluation_results = V04CalibrationEvaluationResults.model_validate_json(results_bytes)
        except ValidationError as exc:
            raise V04CalibrationError(f"invalid WP4 guardrail evaluation results: {exc}") from exc

    reviewer_record_status = "UNVERIFIED"
    reviewer_record_reason = "Independent reviewer record has not been verified."
    try:
        reviewer_record_path = _resolve_verification_artifact(
            repository_root, attestation.independent_reviewer_reference
        )
        reviewer_record_sha256 = _file_sha256(reviewer_record_path)
        if reviewer_record_sha256 == attestation.independent_reviewer_record_sha256:
            reviewer_record_status = "VERIFIED"
            reviewer_record_reason = "Independent reviewer record SHA-256 matches."
        else:
            reviewer_record_reason = (
                "Independent reviewer record SHA-256 mismatch: "
                f"expected {attestation.independent_reviewer_record_sha256}, "
                f"found {reviewer_record_sha256}."
            )
    except (OSError, V04CalibrationError) as exc:
        reviewer_record_reason = f"Independent reviewer record could not be verified: {exc}"

    attestation_bindings_match = (
        attestation.evaluation_set_id == evaluation_set.evaluation_set_id
        and attestation.evaluation_set_sha256 == actual_set_sha256
        and attestation.contract_sha256 == contract_sha256
        and evaluation_set.contract_sha256 == contract_sha256
        and attestation.independent_reviewer_id != evaluation_set.independent_labeler_id
        and attestation.attested_at >= evaluation_set.preregistered_at
        and reviewer_record_status == "VERIFIED"
    )
    missing_case_ids: list[str] = []
    if evaluation_results is not None:
        case_ids = {item.case_id for item in evaluation_set.cases}
        observed_case_ids = {item.case_id for item in evaluation_results.case_decisions}
        missing_case_ids = sorted(case_ids - observed_case_ids)
        question_ids = set(evaluation_set.preregistered_critical_question_ids)
        result_bindings_match = (
            evaluation_results.evaluation_set_id == evaluation_set.evaluation_set_id
            and evaluation_results.evaluation_set_sha256 == actual_set_sha256
            and evaluation_results.independent_scorer_id
            not in {evaluation_set.independent_labeler_id, attestation.independent_reviewer_id}
            and evaluation_results.outcomes_unblinded_at > attestation.attested_at
            and evaluation_results.outcomes_unblinded_at > evaluation_set.preregistered_at
            and all(item.case_id in case_ids for item in evaluation_results.case_decisions)
            and all(item.case_id in case_ids for item in evaluation_results.major_conclusions)
            and all(item.case_id in case_ids for item in evaluation_results.citation_links)
            and all(
                item.question_id in question_ids for item in evaluation_results.continuity_results
            )
        )
        if not result_bindings_match:
            raise V04CalibrationError(
                "WP4 evaluation results do not bind to the frozen set or post-attestation timeline"
            )
    cases = evaluation_set.cases
    expected_accept_count = sum(
        case.expected_decision == V04CalibrationDecision.ACCEPT for case in cases
    )
    expected_reject_count = sum(
        case.expected_decision == V04CalibrationDecision.REJECT for case in cases
    )
    continuity_question_count = len(evaluation_set.preregistered_critical_question_ids)
    if evaluation_set.state.value != "FROZEN":
        set_status = V04CalibrationGuardrailSetStatus.NOT_FROZEN
        reason = "The WP4 evaluation set is not frozen."
    elif evaluation_set.synthetic:
        set_status = V04CalibrationGuardrailSetStatus.SYNTHETIC_TEST_ONLY
        reason = "Synthetic evaluation data is for algorithm regression only."
    elif not attestation_bindings_match:
        set_status = V04CalibrationGuardrailSetStatus.ATTESTATION_UNVERIFIED
        reason = (
            "Independent pre-outcome attestation or its reviewer record did not verify. "
            + reviewer_record_reason
        )
    elif (
        expected_accept_count < contract.sample_gate.minimum_frozen_accept_cases
        or expected_reject_count < contract.sample_gate.minimum_frozen_reject_cases
        or (
            contract.continuity_gate is not None
            and continuity_question_count
            < contract.continuity_gate.minimum_preregistered_critical_questions
        )
    ):
        set_status = V04CalibrationGuardrailSetStatus.INSUFFICIENT_SAMPLE
        reason = "The frozen set does not meet WP0's case or continuity-question minimums."
    elif missing_case_ids:
        set_status = V04CalibrationGuardrailSetStatus.RESULTS_INCOMPLETE
        reason = (
            f"Post-outcome results are missing observations for {len(missing_case_ids)} "
            "frozen evaluation case(s)."
        )
    else:
        set_status = V04CalibrationGuardrailSetStatus.FROZEN_AND_ATTESTED
        reason = "Set bytes, WP0 binding, and independent pre-outcome reviewer record verify."

    check = V04CalibrationGuardrailEvaluationSetCheck(
        status=set_status,
        evaluation_set_id=evaluation_set.evaluation_set_id,
        sha256=actual_set_sha256,
        case_count=len(cases),
        expected_accept_count=expected_accept_count,
        expected_reject_count=expected_reject_count,
        critical_question_count=continuity_question_count,
        independent_reviewer_id=attestation.independent_reviewer_id,
        evaluation_results_id=(
            None if evaluation_results is None else evaluation_results.evaluation_results_id
        ),
        evaluation_results_sha256=result_sha256,
        independent_scorer_id=(
            None if evaluation_results is None else evaluation_results.independent_scorer_id
        ),
        observed_case_count=(
            0 if evaluation_results is None else len(evaluation_results.case_decisions)
        ),
        missing_case_ids=missing_case_ids,
        outcomes_unblinded_at=(
            None if evaluation_results is None else evaluation_results.outcomes_unblinded_at
        ),
        reason=(
            f"{reason} No post-attestation observation artifact was supplied."
            if evaluation_results is None
            else reason
        ),
    )
    return evaluation_set, evaluation_results, check, set_status


def build_v04_calibration_report(
    bundle_path: Path,
    repository_root: Path,
    workspace_path: Path | None = None,
) -> V04CalibrationReport:
    """Verify frozen inputs and compute only contract-defined report-only metrics."""

    bundle_bytes = bundle_path.read_bytes()
    try:
        bundle = V04CalibrationInputBundle.model_validate_json(bundle_bytes)
    except ValidationError as exc:
        raise V04CalibrationError(f"invalid WP4 input bundle: {exc}") from exc

    contract_path = _resolve_verification_artifact(repository_root, bundle.contract_reference)
    contract_bytes = contract_path.read_bytes()
    actual_contract_hash = _sha256(contract_bytes)
    if actual_contract_hash != bundle.contract_sha256:
        raise V04CalibrationError(
            f"WP0 contract SHA-256 mismatch: expected {bundle.contract_sha256}, "
            f"found {actual_contract_hash}"
        )
    try:
        contract = V04EvaluationContract.model_validate_json(contract_bytes)
    except ValidationError as exc:
        raise V04CalibrationError(f"invalid WP0 evaluation contract: {exc}") from exc

    manifest_path = _resolve_verification_artifact(
        repository_root, contract.cohort_manifest_reference
    )
    manifest_bytes = manifest_path.read_bytes()
    try:
        manifest = V04CohortManifest.model_validate_json(manifest_bytes)
    except ValidationError as exc:
        raise V04CalibrationError(f"invalid WP0 cohort manifest: {exc}") from exc

    artifact_checks: list[V04CalibrationArtifactCheck] = []
    forecast_label_records: list[V04CalibrationForecastLabelEvidence] = []
    cost_records: list[tuple[str, V04CalibrationCostLedgerEvidence]] = []
    artifact_contents: dict[str, bytes] = {}
    for artifact in bundle.evidence_artifacts:
        artifact_path = _resolve_verification_artifact(repository_root, artifact.reference)
        artifact_bytes = artifact_path.read_bytes()
        artifact_contents[artifact.artifact_id] = artifact_bytes
        artifact_checks.append(
            _normalize_evidence_artifact(
                artifact,
                artifact_bytes,
                _sha256(artifact_bytes),
                manifest,
                expected_label_version=contract.label_version,
            )
        )
        if artifact.kind == V04CalibrationEvidenceKind.FORECAST_LABEL:
            forecast_label_records.append(
                V04CalibrationForecastLabelEvidence.model_validate_json(artifact_bytes)
            )
        elif artifact.kind == V04CalibrationEvidenceKind.COST_LEDGER:
            cost_records.append(
                (
                    artifact.artifact_id,
                    V04CalibrationCostLedgerEvidence.model_validate_json(artifact_bytes),
                )
            )

    workspace_lineage = verify_workspace_lineage(
        bundle,
        artifact_checks,
        artifact_contents,
        workspace_path,
    )
    cost_summary = summarize_cost_ledger_records(cost_records, workspace_lineage)
    verified_forecast_label_ids = {
        check.record_id
        for check in workspace_lineage.checks
        if check.kind == V04CalibrationEvidenceKind.FORECAST_LABEL
        and check.status == "VERIFIED"
        and check.record_id is not None
    }

    readiness = evaluate_wp0_readiness(contract, repository_root)
    (
        guardrail_evaluation_set,
        guardrail_evaluation_results,
        guardrail_evaluation_set_check,
        guardrail_set_status,
    ) = _load_guardrail_evaluation_set(
        bundle,
        repository_root,
        contract_sha256=actual_contract_hash,
        contract=contract,
    )
    quality_guardrails = compute_wp0_quality_guardrails(
        contract,
        guardrail_evaluation_set,
        evaluation_results=guardrail_evaluation_results,
        set_status=guardrail_set_status,
    )
    brier_definitions = [
        metric for metric in contract.metrics if metric.metric_id == "forecast_brier_score"
    ]
    if len(brier_definitions) > 1:
        raise V04CalibrationError(
            "WP0 contract contains duplicate forecast_brier_score definitions"
        )
    if brier_definitions and brier_definitions[0].use.value != "REPORT_ONLY":
        raise V04CalibrationError("forecast_brier_score must remain REPORT_ONLY")
    metrics = (
        compute_forecast_brier_metrics(
            manifest,
            forecast_label_records,
            applicable_event_group_ids=contract.sample_gate.mature_forecast_applicable_event_group_ids,
            sample_ready=readiness.sample_ready,
            persistence_verified_label_ids=verified_forecast_label_ids,
        )
        if brier_definitions
        else []
    )
    calibration_verdict: Literal[
        "BLOCKED_WAITING_FOR_MATURE_LABELS",
        "BLOCKED_WP0_CONTRACT",
        "BLOCKED_RUN_LINEAGE",
        "BLOCKED_WP4_METRICS_NOT_IMPLEMENTED",
    ]
    if not readiness.engineering_ready:
        calibration_verdict = "BLOCKED_WP0_CONTRACT"
    elif not readiness.sample_ready:
        calibration_verdict = "BLOCKED_WAITING_FOR_MATURE_LABELS"
    elif forecast_label_records and any(
        check.kind == V04CalibrationEvidenceKind.FORECAST_LABEL and check.status != "VERIFIED"
        for check in workspace_lineage.checks
    ):
        calibration_verdict = "BLOCKED_RUN_LINEAGE"
    else:
        calibration_verdict = "BLOCKED_WP4_METRICS_NOT_IMPLEMENTED"

    included_assignments = [
        assignment
        for assignment in manifest.assignments
        if assignment.inclusion_status == V04InclusionStatus.INCLUDED
    ]
    split_counts = {
        split.value: sum(assignment.split == split for assignment in included_assignments)
        for split in V04Split
    }
    computed_metric_ids: set[str] = {
        metric.metric_id
        for metric in metrics
        if metric.status == V04CalibrationMetricStatus.COMPUTED_REPORT_ONLY
    }
    computed_metric_ids.update(
        metric.metric_id
        for metric in quality_guardrails
        if metric.status == V04CalibrationGuardrailMetricStatus.COMPUTED_GUARDRAIL
    )
    scope_limitations = [
        "forecast_brier_score is computed only from mature, resolved, non-synthetic binary forecasts after the WP0 sample gate; it remains REPORT_ONLY and does not establish statistical calibration quality.",
        "Persisted Run lineage is VERIFIED only when an explicit workspace path and the matching frozen database SHA-256 are supplied; otherwise each artifact remains UNVERIFIED and a ready-sample Brier result is withheld.",
        "Cost subtotals include only supplied budget-ledger records with verified persistence, grouped by Run, kind, unit, and ledger status; they are not total run spend and are not converted across units.",
        "The five WP0 quality guardrails use a separate case-level evaluation set, not the FOMC forecast cohort; missing, synthetic, insufficient, or unattested sets do not produce a numeric result.",
        "No executor- or reviewer-specific calibration-error metric is defined by the frozen WP0 contract; none is inferred or emitted.",
        "Evidence hashes, declared record types, and selected internal Forecast/review associations are verified; schema validity does not establish artifact authenticity, independent ground truth, or quality.",
    ]
    return V04CalibrationReport(
        schema_version="v0.4.wp4.report.v2",
        bundle_id=bundle.bundle_id,
        bundle_sha256=_sha256(bundle_bytes),
        flow_verdict="PASS_OFFLINE" if readiness.engineering_ready else "BLOCKED_CONTRACT",
        calibration_verdict=calibration_verdict,
        contract_reference=bundle.contract_reference,
        contract_sha256=actual_contract_hash,
        contract_schema_version=contract.schema_version,
        contract_status=contract.status.value,
        contract_digest=contract.compute_digest(),
        cohort_manifest_reference=contract.cohort_manifest_reference,
        cohort_manifest_sha256=manifest.compute_digest(),
        cohort_manifest_id=manifest.manifest_id,
        cohort_population_status=manifest.population_status.value,
        cohort_assignment_count=len(manifest.assignments),
        cohort_included_count=len(included_assignments),
        cohort_split_counts=split_counts,
        sample_readiness=readiness.to_dict(),
        workspace_lineage=workspace_lineage,
        cost_summary=cost_summary,
        guardrail_evaluation_set=guardrail_evaluation_set_check,
        verified_artifacts=artifact_checks,
        uncomputed_wp0_metric_ids=[
            metric.metric_id
            for metric in contract.metrics
            if metric.metric_id not in computed_metric_ids
        ],
        scope_limitations=scope_limitations,
        metrics=metrics,
        quality_guardrails=quality_guardrails,
    )
