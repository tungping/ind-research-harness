"""Artifact-backed WP0 engineering and sample readiness checks for MVP v0.4."""

from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

from pydantic import ValidationError

from irh.contracts.v04_evaluation import (
    V04CohortManifest,
    V04ContractStatus,
    V04EvaluationContract,
    V04ManifestPopulationStatus,
    V04MatureForecastThresholdEvidence,
    V04PreregistrationAttestation,
)

_SAMPLE_ONLY_CONTRACT_BLOCKERS = frozenset(
    {
        "mature_forecast_sample_minimum_not_frozen",
        "mature_forecast_threshold_not_frozen",
        "cohort_manifest_not_populated",
        "mature_forecast_preregistration_attestation_missing",
        "mature_forecast_sample_not_mature",
        "f8_independent_acceptance_reference_missing",
    }
)


@dataclass(frozen=True)
class WP0ReadinessCheck:
    check_id: str
    scope: Literal["ENGINEERING", "SAMPLE", "RECONCILIATION"]
    passed: bool
    reference: str | None
    detail: str


@dataclass(frozen=True)
class WP0ReadinessResult:
    engineering_ready: bool
    sample_ready: bool
    reconciliation_ready: bool
    contract_ready: bool
    declared_contract_status: str
    engineering_blockers: tuple[str, ...]
    sample_blockers: tuple[str, ...]
    reconciliation_blockers: tuple[str, ...]
    checks: tuple[WP0ReadinessCheck, ...]

    @property
    def engineering_status(self) -> str:
        return "WP0_ENGINEERING_READY" if self.engineering_ready else "BLOCKED_CONTRACT"

    @property
    def sample_status(self) -> str:
        if not self.engineering_ready:
            return "BLOCKED"
        return "SAMPLE_READY" if self.sample_ready else "WAITING_FOR_MATURE_SAMPLE"

    @property
    def reconciliation_status(self) -> str:
        return "RECONCILED" if self.reconciliation_ready else "WAITING_FOR_INDEPENDENT_F8"

    def to_dict(self) -> dict[str, object]:
        return {
            "engineering_status": self.engineering_status,
            "engineering_ready": self.engineering_ready,
            "engineering_blockers": list(self.engineering_blockers),
            "sample_status": self.sample_status,
            "sample_ready": self.sample_ready,
            "sample_blockers": list(self.sample_blockers),
            "reconciliation_status": self.reconciliation_status,
            "reconciliation_ready": self.reconciliation_ready,
            "reconciliation_blockers": list(self.reconciliation_blockers),
            "declared_contract_status": self.declared_contract_status,
            "contract_ready": self.contract_ready,
            "checks": [asdict(check) for check in self.checks],
        }


def _resolve_verification_artifact(repository_root: Path, reference: str) -> Path:
    """Resolve a repository-local verification artifact without allowing escapes."""

    relative = Path(reference)
    if (
        relative.is_absolute()
        or ".." in relative.parts
        or relative.parts[:2] != ("docs", "verification")
    ):
        raise ValueError("artifact reference must be a repository-local docs/verification path")

    root = repository_root.resolve(strict=True)
    artifact = (root / relative).resolve(strict=True)
    try:
        artifact.relative_to(root)
    except ValueError as exc:
        raise ValueError("artifact reference resolves outside the repository") from exc
    if not artifact.is_file():
        raise ValueError("artifact reference does not identify a regular file")
    return artifact


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def evaluate_wp0_readiness(
    contract: V04EvaluationContract, repository_root: Path
) -> WP0ReadinessResult:
    """Separate offline WP0 engineering readiness from real-sample readiness.

    Local hashes establish artifact persistence and scope binding only. They do
    not prove that a stated preregistration timestamp or reviewer identity is
    authentic; a sample-ready decision still requires independent review of the
    referenced pre-outcome attestation.
    """

    engineering_blockers: list[str] = []
    sample_blockers: list[str] = []
    reconciliation_blockers: list[str] = []
    checks: list[WP0ReadinessCheck] = []

    def record(
        check_id: str,
        passed: bool,
        reference: str | None,
        detail: str,
        *,
        scope: Literal["ENGINEERING", "SAMPLE", "RECONCILIATION"],
    ) -> None:
        checks.append(WP0ReadinessCheck(check_id, scope, passed, reference, detail))
        if not passed:
            target = {
                "ENGINEERING": engineering_blockers,
                "SAMPLE": sample_blockers,
                "RECONCILIATION": reconciliation_blockers,
            }[scope]
            target.append(check_id)

    unknown_contract_blockers = set(contract.blockers) - _SAMPLE_ONLY_CONTRACT_BLOCKERS
    contract_scope_valid = not unknown_contract_blockers
    record(
        "contract_engineering_scope",
        contract_scope_valid,
        None,
        "contract blockers are limited to declared later-sample/F8 gates"
        if contract_scope_valid
        else f"unclassified contract blockers: {sorted(unknown_contract_blockers)}",
        scope="ENGINEERING",
    )
    for blocker in sorted(set(contract.blockers) & _SAMPLE_ONLY_CONTRACT_BLOCKERS):
        if (
            blocker == "mature_forecast_preregistration_attestation_missing"
            and contract.sample_gate.preregistration_attestation_reference
            and contract.sample_gate.preregistration_attestation_sha256
        ):
            continue
        record(
            f"contract_declares_{blocker}",
            False,
            None,
            "the frozen contract explicitly retains this later sample or reconciliation blocker",
            scope="RECONCILIATION" if blocker.startswith("f8_") else "SAMPLE",
        )

    manifest: V04CohortManifest | None = None
    try:
        manifest_path = _resolve_verification_artifact(
            repository_root, contract.cohort_manifest_reference
        )
        manifest = V04CohortManifest.model_validate_json(manifest_path.read_text(encoding="utf-8"))
        record(
            "cohort_manifest_schema_version",
            manifest.contract_schema_version == contract.schema_version,
            contract.cohort_manifest_reference,
            f"manifest schema version is {manifest.contract_schema_version}",
            scope="ENGINEERING",
        )
        manifest_digest = manifest.compute_digest()
        record(
            "cohort_manifest_canonical_sha256",
            manifest_digest == contract.cohort_manifest_sha256,
            contract.cohort_manifest_reference,
            f"canonical SHA-256 is {manifest_digest}",
            scope="ENGINEERING",
        )
        populated = manifest.population_status == V04ManifestPopulationStatus.POPULATED and bool(
            manifest.assignments
        )
        record(
            "cohort_manifest_populated",
            populated,
            contract.cohort_manifest_reference,
            f"population status is {manifest.population_status.value} with "
            f"{len(manifest.assignments)} assignment(s)",
            scope="SAMPLE",
        )
    except (OSError, ValueError, ValidationError) as exc:
        record(
            "cohort_manifest_artifact_invalid",
            False,
            contract.cohort_manifest_reference,
            f"manifest could not be verified: {exc}",
            scope="ENGINEERING",
        )
        record(
            "cohort_manifest_populated",
            False,
            contract.cohort_manifest_reference,
            "sample population cannot be ready without a valid manifest",
            scope="SAMPLE",
        )

    sample_gate = contract.sample_gate
    evidence_reference = sample_gate.mature_forecast_threshold_evidence_reference
    threshold_evidence: V04MatureForecastThresholdEvidence | None = None
    if sample_gate.minimum_mature_resolved_forecasts is None:
        record(
            "mature_forecast_threshold_frozen",
            False,
            evidence_reference,
            "no positive mature-forecast sample minimum is frozen",
            scope="SAMPLE",
        )
    elif not evidence_reference or not sample_gate.mature_forecast_threshold_evidence_sha256:
        record(
            "mature_forecast_threshold_evidence_missing",
            False,
            evidence_reference,
            "frozen threshold lacks a hash-bound evidence artifact",
            scope="SAMPLE",
        )
    else:
        try:
            evidence_path = _resolve_verification_artifact(repository_root, evidence_reference)
            actual_sha256 = _sha256(evidence_path)
            evidence_hash_matches = (
                actual_sha256 == sample_gate.mature_forecast_threshold_evidence_sha256
            )
            record(
                "mature_forecast_threshold_evidence_sha256",
                evidence_hash_matches,
                evidence_reference,
                f"actual SHA-256 is {actual_sha256}",
                scope="SAMPLE",
            )
            threshold_evidence = V04MatureForecastThresholdEvidence.model_validate_json(
                evidence_path.read_text(encoding="utf-8")
            )
            value_matches = (
                threshold_evidence.minimum_mature_resolved_forecasts
                == sample_gate.minimum_mature_resolved_forecasts
            )
            record(
                "mature_forecast_threshold_value_binding",
                value_matches,
                evidence_reference,
                "evidence threshold matches the contract"
                if value_matches
                else "evidence threshold differs from the contract",
                scope="SAMPLE",
            )
            groups_match = set(threshold_evidence.applicable_event_group_ids) == set(
                sample_gate.mature_forecast_applicable_event_group_ids
            )
            record(
                "mature_forecast_threshold_group_binding",
                groups_match,
                evidence_reference,
                "evidence applicable groups exactly match the declared full group scope"
                if groups_match
                else "evidence applicable groups differ from the declared full group scope",
                scope="SAMPLE",
            )
            record(
                "mature_forecast_threshold_timestamp_format",
                threshold_evidence.preregistered_at.tzinfo is not None
                and threshold_evidence.preregistered_at.utcoffset() is not None,
                evidence_reference,
                "declared timestamp is timezone-aware; this check alone does not establish preregistration",
                scope="SAMPLE",
            )
            if manifest is not None:
                included_groups = {
                    assignment.event_group_id
                    for assignment in manifest.assignments
                    if assignment.inclusion_status.value == "INCLUDED"
                }
                exact_group_coverage = included_groups == set(
                    sample_gate.mature_forecast_applicable_event_group_ids
                )
                record(
                    "mature_forecast_threshold_groups_in_manifest",
                    exact_group_coverage,
                    contract.cohort_manifest_reference,
                    "included cohort groups exactly cover the frozen applicable groups"
                    if exact_group_coverage
                    else "included cohort groups do not exactly cover the frozen applicable groups",
                    scope="SAMPLE",
                )
            basis_path = _resolve_verification_artifact(
                repository_root, threshold_evidence.basis_reference
            )
            basis_sha256 = _sha256(basis_path)
            record(
                "mature_forecast_threshold_basis_sha256",
                basis_sha256 == threshold_evidence.basis_sha256,
                threshold_evidence.basis_reference,
                f"actual SHA-256 is {basis_sha256}",
                scope="SAMPLE",
            )
        except (OSError, ValueError, ValidationError) as exc:
            record(
                "mature_forecast_threshold_evidence_invalid",
                False,
                evidence_reference,
                f"threshold evidence could not be verified: {exc}",
                scope="SAMPLE",
            )

    attestation_reference = sample_gate.preregistration_attestation_reference
    attestation_sha256 = sample_gate.preregistration_attestation_sha256
    if not attestation_reference or not attestation_sha256:
        record(
            "mature_forecast_preregistration_attestation_missing",
            False,
            attestation_reference,
            "no independent pre-outcome attestation binds the contract, threshold, cohort, and groups",
            scope="SAMPLE",
        )
    else:
        try:
            attestation_path = _resolve_verification_artifact(
                repository_root, attestation_reference
            )
            actual_attestation_sha256 = _sha256(attestation_path)
            record(
                "mature_forecast_preregistration_attestation_sha256",
                actual_attestation_sha256 == attestation_sha256,
                attestation_reference,
                f"actual SHA-256 is {actual_attestation_sha256}",
                scope="SAMPLE",
            )
            attestation = V04PreregistrationAttestation.model_validate_json(
                attestation_path.read_text(encoding="utf-8")
            )
            record(
                "mature_forecast_preregistration_contract_binding",
                attestation.contract_schema_version == contract.schema_version
                and attestation.contract_basis_sha256
                == contract.compute_preregistration_basis_digest(),
                attestation_reference,
                "attestation binds this contract's frozen preregistration basis"
                if attestation.contract_basis_sha256
                == contract.compute_preregistration_basis_digest()
                else "attestation does not bind this contract's frozen preregistration basis",
                scope="SAMPLE",
            )
            expected_threshold_hash = sample_gate.mature_forecast_threshold_evidence_sha256
            record(
                "mature_forecast_preregistration_threshold_binding",
                attestation.threshold_evidence_sha256 == expected_threshold_hash,
                attestation_reference,
                "attestation binds the declared threshold artifact"
                if attestation.threshold_evidence_sha256 == expected_threshold_hash
                else "attestation threshold hash differs from the contract",
                scope="SAMPLE",
            )
            record(
                "mature_forecast_preregistration_cohort_binding",
                attestation.cohort_manifest_sha256 == contract.cohort_manifest_sha256,
                attestation_reference,
                "attestation binds the declared cohort manifest"
                if attestation.cohort_manifest_sha256 == contract.cohort_manifest_sha256
                else "attestation cohort hash differs from the contract",
                scope="SAMPLE",
            )
            expected_groups = set(sample_gate.mature_forecast_applicable_event_group_ids)
            record(
                "mature_forecast_preregistration_group_binding",
                set(attestation.applicable_event_group_ids) == expected_groups
                and threshold_evidence is not None
                and set(attestation.applicable_event_group_ids)
                == set(threshold_evidence.applicable_event_group_ids),
                attestation_reference,
                "attestation binds the complete declared group set"
                if set(attestation.applicable_event_group_ids) == expected_groups
                else "attestation group scope differs from the threshold/contract scope",
                scope="SAMPLE",
            )
            preregistration_time_matches = (
                threshold_evidence is not None
                and attestation.preregistered_at == threshold_evidence.preregistered_at
            )
            record(
                "mature_forecast_preregistration_time_binding",
                preregistration_time_matches,
                attestation_reference,
                "attestation confirms the declared threshold freeze time"
                if preregistration_time_matches
                else "attestation timestamp differs from the threshold declaration",
                scope="SAMPLE",
            )
            record(
                "mature_forecast_preregistration_pre_outcome_order",
                attestation.outcomes_unblinded_at is None
                or attestation.attested_at < attestation.outcomes_unblinded_at,
                attestation_reference,
                "independent attestation precedes outcome unblinding"
                if attestation.outcomes_unblinded_at is None
                or attestation.attested_at < attestation.outcomes_unblinded_at
                else "independent attestation is not earlier than outcome unblinding",
                scope="SAMPLE",
            )
            if attestation.independent_reviewer_reference.startswith("https://"):
                record(
                    "mature_forecast_independent_review_record_external_unverified",
                    False,
                    attestation.independent_reviewer_reference,
                    "external reviewer record is not a locally pinned verification artifact",
                    scope="SAMPLE",
                )
            else:
                reviewer_record_path = _resolve_verification_artifact(
                    repository_root, attestation.independent_reviewer_reference
                )
                reviewer_record_sha256 = _sha256(reviewer_record_path)
                record(
                    "mature_forecast_independent_review_record_sha256",
                    reviewer_record_sha256 == attestation.independent_reviewer_record_sha256,
                    attestation.independent_reviewer_reference,
                    f"actual SHA-256 is {reviewer_record_sha256}",
                    scope="SAMPLE",
                )
        except (OSError, ValueError, ValidationError) as exc:
            record(
                "mature_forecast_preregistration_attestation_invalid",
                False,
                attestation_reference,
                f"pre-outcome attestation could not be verified: {exc}",
                scope="SAMPLE",
            )

    f8 = contract.f8_reconciliation
    if f8.reconciliation_status != "RECONCILED":
        record(
            "f8_reconciliation_not_reconciled",
            False,
            f8.independent_acceptance_reference,
            f"reconciliation status is {f8.reconciliation_status}",
            scope="RECONCILIATION",
        )
    if f8.independent_acceptance_reference is None:
        record(
            "f8_independent_acceptance_reference_missing",
            False,
            None,
            "no persistent independent F8 acceptance reference is declared",
            scope="RECONCILIATION",
        )
    elif f8.independent_acceptance_reference.startswith("https://"):
        record(
            "f8_independent_acceptance_external_unverified",
            False,
            f8.independent_acceptance_reference,
            "external URL is not a locally pinned verification artifact",
            scope="RECONCILIATION",
        )
    else:
        try:
            f8_path = _resolve_verification_artifact(
                repository_root, f8.independent_acceptance_reference
            )
            actual_sha256 = _sha256(f8_path)
            record(
                "f8_independent_acceptance_sha256_mismatch"
                if actual_sha256 != f8.independent_acceptance_sha256
                else "f8_independent_acceptance_artifact_integrity",
                actual_sha256 == f8.independent_acceptance_sha256,
                f8.independent_acceptance_reference,
                f"actual SHA-256 is {actual_sha256}",
                scope="RECONCILIATION",
            )
        except (OSError, ValueError) as exc:
            record(
                "f8_independent_acceptance_artifact_missing",
                False,
                f8.independent_acceptance_reference,
                f"acceptance artifact could not be verified: {exc}",
                scope="RECONCILIATION",
            )

    engineering_unique = tuple(dict.fromkeys(engineering_blockers))
    sample_unique = tuple(dict.fromkeys(sample_blockers))
    reconciliation_unique = tuple(dict.fromkeys(reconciliation_blockers))
    engineering_ready = not engineering_unique
    sample_ready = engineering_ready and not sample_unique
    reconciliation_ready = not reconciliation_unique
    contract_ready = (
        engineering_ready
        and sample_ready
        and reconciliation_ready
        and contract.status == V04ContractStatus.READY
        and not contract.blockers
    )
    return WP0ReadinessResult(
        engineering_ready=engineering_ready,
        sample_ready=sample_ready,
        reconciliation_ready=reconciliation_ready,
        contract_ready=contract_ready,
        declared_contract_status=contract.status.value,
        engineering_blockers=engineering_unique,
        sample_blockers=sample_unique,
        reconciliation_blockers=reconciliation_unique,
        checks=tuple(checks),
    )
