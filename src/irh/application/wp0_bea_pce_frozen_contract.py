"""Read-only validation of the versioned prospective WP0 BEA PCE package."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from irh.contracts.v04_evaluation import (
    V04CohortManifest,
    V04EvaluationContract,
    V04MatureForecastThresholdEvidence,
    V04PreregistrationAttestation,
)

_EXECUTION_REFERENCE = (
    "docs/verification/contracts/v0.4/MVP-0.4-WP0-nonproduction-bea-pce-execution-v2.json"
)
_OWNER_DECISIONS_REFERENCE = (
    "docs/verification/evidence/v0.4/WP0/2026-09-26-bea-pce-prereg-v2/owner-decisions.json"
)
_CANDIDATE_FREEZE_REFERENCE = (
    "docs/verification/evidence/v0.4/WP0/2026-09-26-bea-pce-prereg-v2/candidate-freeze.md"
)
_BASE_EXECUTION_REFERENCE = (
    "docs/verification/contracts/v0.4/MVP-0.4-WP0-nonproduction-bea-pce-execution-v1.json"
)
_SAMPLE_ID = "wp0-np-bea-pce-2026-08-mom-01"
_EVENT_GROUP_ID = "us-bea-pce-2026-08-price-index-release"
_INPUT_CUTOFF = "2026-09-29T23:59:59+08:00"
_COMPLETION_DEADLINE = "2026-09-30T19:30:00+08:00"
_PROVIDER = "cline"
_MODEL = "cline-free/deepseek-v4.1-flash"


IGNORED_RUNTIME_BASENAMES = frozenset({".DS_Store"})
IGNORED_RUNTIME_DIRECTORIES = frozenset({"__pycache__"})
IGNORED_RUNTIME_SUFFIXES = frozenset({".pyc", ".pyo"})


def excluded_runtime_path(relative: Path) -> bool:
    """Return whether a runtime candidate is ignored/generated metadata.

    Mirrors the collection policy in ``scripts/build_wp0_bea_pce_api_prep_08.py``
    so platform metadata can never become a contract-bound runtime file.
    """

    return (
        relative.name in IGNORED_RUNTIME_BASENAMES
        or any(part in IGNORED_RUNTIME_DIRECTORIES for part in relative.parts)
        or relative.suffix in IGNORED_RUNTIME_SUFFIXES
    )


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _required_sha256(value: object, label: str) -> str:
    if (
        not isinstance(value, str)
        or len(value) != 64
        or any(character not in "0123456789abcdef" for character in value)
    ):
        raise ValueError(f"BEA PCE evaluation binding requires a valid SHA-256 for {label}.")
    return value


def _required_reference(value: object, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"BEA PCE evaluation binding requires a reference for {label}.")
    return value


def _read_artifact(
    repository_root: Path,
    reference: str,
    expected_sha256: str | None = None,
) -> bytes:
    root = repository_root.resolve(strict=True)
    relative = Path(reference)
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError(f"Frozen artifact reference is not repository-relative: {reference}")
    path = root / relative
    resolved = path.resolve(strict=True)
    if (
        not resolved.is_relative_to(root)
        or not resolved.is_file()
        or _path_has_symlink_component(path, root)
    ):
        raise ValueError(f"Frozen artifact is not a regular in-repository file: {reference}")
    data = resolved.read_bytes()
    if expected_sha256 is not None and _sha256(data) != expected_sha256:
        raise ValueError(f"Frozen artifact SHA-256 mismatch: {reference}")
    return data


def _read_json(
    repository_root: Path, reference: str, expected_sha256: str | None = None
) -> dict[str, Any]:
    try:
        payload = json.loads(_read_artifact(repository_root, reference, expected_sha256))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Frozen JSON artifact is invalid: {reference}") from exc
    if not isinstance(payload, dict):
        raise ValueError(f"Frozen JSON artifact must be an object: {reference}")
    return payload


def _path_has_symlink_component(path: Path, repository_root: Path) -> bool:
    """Return whether a repository path or one of its parents is a symlink."""

    current = path
    while True:
        if current.is_symlink():
            return True
        if current == repository_root:
            return False
        if repository_root not in current.parents:
            return True
        current = current.parent


def _validate_runtime_roots(
    repository_root: Path,
    runtime_roots: list[Any],
    named_paths: set[str],
) -> None:
    """Require every regular file under each declared runtime root in the manifest."""

    discovered_paths: set[str] = set()
    root = repository_root.resolve(strict=True)
    for root_value in runtime_roots:
        if not isinstance(root_value, str) or not root_value:
            raise ValueError("Implementation bundle runtime root must be a non-empty path.")
        relative = Path(root_value)
        if relative.is_absolute() or ".." in relative.parts or "\\" in root_value:
            raise ValueError(
                f"Implementation bundle runtime root escapes the repository: {root_value}"
            )
        path = root / relative
        resolved = path.resolve(strict=True)
        if (
            not resolved.is_relative_to(root)
            or not resolved.is_dir()
            or _path_has_symlink_component(path, root)
        ):
            raise ValueError(
                f"Implementation bundle runtime root is not a regular directory: {root_value}"
            )
        for candidate in sorted(resolved.rglob("*")):
            if candidate.is_symlink():
                raise ValueError(
                    "Implementation bundle runtime tree contains a symlink: "
                    f"{candidate.relative_to(root).as_posix()}"
                )
            if excluded_runtime_path(candidate.relative_to(root)):
                continue
            if not candidate.is_file():
                continue
            discovered_paths.add(candidate.relative_to(root).as_posix())

    missing_paths = sorted(discovered_paths - named_paths)
    if missing_paths:
        preview = ", ".join(missing_paths[:8])
        suffix = " ..." if len(missing_paths) > 8 else ""
        raise ValueError("Implementation bundle omits runtime-tree files: " + preview + suffix)


def _validate_implementation_bundle_manifest(
    repository_root: Path,
    manifest: dict[str, Any],
) -> None:
    """Verify every source/test byte named by an implementation package.

    The execution contract hashes the manifest, but the runner executes the current
    checkout. Checking the manifest entries here makes package drift fail before any
    preflight can be treated as an exact implementation snapshot.
    """

    entries: list[dict[str, Any]] = []
    for field in ("implementation_files", "test_files"):
        value = manifest.get(field)
        if not isinstance(value, list):
            raise ValueError(f"Implementation bundle manifest field is not a list: {field}")
        entries.extend(value)
    if not entries:
        raise ValueError("Implementation bundle manifest contains no source or test files.")

    seen_paths: set[str] = set()
    root = repository_root.resolve(strict=True)
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("Implementation bundle manifest entry must be an object.")
        relative_value = entry.get("path")
        expected_sha256 = entry.get("sha256")
        if not isinstance(relative_value, str) or not relative_value:
            raise ValueError("Implementation bundle manifest entry has no relative path.")
        if (
            not isinstance(expected_sha256, str)
            or len(expected_sha256) != 64
            or any(character not in "0123456789abcdef" for character in expected_sha256)
        ):
            raise ValueError(
                f"Implementation bundle entry has an invalid SHA-256: {relative_value}"
            )
        relative = Path(relative_value)
        if relative.is_absolute() or ".." in relative.parts or "\\" in relative_value:
            raise ValueError(f"Implementation bundle path escapes the repository: {relative_value}")
        path = root / relative
        resolved = path.resolve(strict=True)
        if not resolved.is_relative_to(root):
            raise ValueError(f"Implementation bundle path is not a regular file: {relative_value}")
        normalized_value = resolved.relative_to(root).as_posix()
        if normalized_value in seen_paths:
            raise ValueError(f"Implementation bundle contains a duplicate path: {relative_value}")
        seen_paths.add(normalized_value)

        if (
            not resolved.is_relative_to(root)
            or not resolved.is_file()
            or _path_has_symlink_component(path, root)
        ):
            raise ValueError(f"Implementation bundle path is not a regular file: {relative_value}")
        actual_sha256 = _sha256(resolved.read_bytes())
        if actual_sha256 != expected_sha256:
            raise ValueError(
                "Implementation bundle file SHA-256 mismatch: "
                f"{relative_value} (expected {expected_sha256}, got {actual_sha256})"
            )

    runtime_roots = manifest.get("runtime_roots")
    if runtime_roots is not None:
        if not isinstance(runtime_roots, list) or not runtime_roots:
            raise ValueError("Implementation bundle runtime_roots must be a non-empty list.")
        _validate_runtime_roots(root, runtime_roots, seen_paths)


def verify_frozen_wp0_bea_pce_contracts(
    repository_root: Path | None = None,
) -> tuple[
    Path,
    dict[str, Any],
    V04EvaluationContract,
    V04CohortManifest,
    V04MatureForecastThresholdEvidence,
    list[str],
]:
    """Verify PCE v2 byte bindings and return its honest current blockers.

    This verifier intentionally does not activate Policy, authorize a provider call,
    perform network checks, or turn a blocked evaluation contract into a ready one.
    """

    root = (repository_root or Path(__file__).resolve().parents[3]).resolve(strict=True)
    execution = _read_json(root, _EXECUTION_REFERENCE)
    if (
        execution.get("schema_version") != "mvp-0.4.wp0.provider-execution-amendment.v2"
        or execution.get("execution_contract_id")
        != "wp0-nonproduction-bea-pce-2026-09-single-attempt-v2"
    ):
        raise ValueError("BEA PCE execution-v2 identity is invalid.")

    for key, reference in (
        ("owner_decision_record", _OWNER_DECISIONS_REFERENCE),
        ("candidate_freeze", _CANDIDATE_FREEZE_REFERENCE),
    ):
        item = execution.get(key)
        if not isinstance(item, dict) or item.get("reference") != reference:
            raise ValueError(f"BEA PCE execution contract has an invalid {key} reference.")
        _read_artifact(root, reference, item.get("raw_sha256"))

    base = execution.get("base_execution_contract")
    supersedes = execution.get("supersedes_previous_execution_contract")
    expected_base_sha = "8e3595cbd5d7befd27c71afce397541625e0158246825c11ac00707e1edcbe6d"
    expected_base = {"reference": _BASE_EXECUTION_REFERENCE, "raw_sha256": expected_base_sha}
    if (
        base != expected_base
        or not isinstance(supersedes, dict)
        or supersedes.get("reference") != _BASE_EXECUTION_REFERENCE
        or supersedes.get("raw_sha256") != expected_base_sha
        or not supersedes.get("supersession_note")
    ):
        raise ValueError("BEA PCE v2 must preserve and explicitly supersede the exact v1 bytes.")
    previous = _read_json(root, _BASE_EXECUTION_REFERENCE, expected_base_sha)
    if (
        previous.get("execution_contract_id")
        != "wp0-nonproduction-bea-pce-2026-09-single-attempt-v1"
    ):
        raise ValueError("Preserved BEA PCE v1 identity does not match the declared predecessor.")

    owner = _read_json(
        root,
        _OWNER_DECISIONS_REFERENCE,
        execution["owner_decision_record"]["raw_sha256"],
    )
    candidate = _read_artifact(
        root,
        _CANDIDATE_FREEZE_REFERENCE,
        execution["candidate_freeze"]["raw_sha256"],
    ).decode("utf-8")
    sample = execution.get("sample")
    forecast = execution.get("forecast")
    provider = execution.get("provider_call")
    if (
        not isinstance(sample, dict)
        or not isinstance(forecast, dict)
        or not isinstance(provider, dict)
    ):
        raise ValueError("BEA PCE execution contract is missing required sections.")
    if (
        sample.get("sample_id") != _SAMPLE_ID
        or sample.get("event_group_id") != _EVENT_GROUP_ID
        or owner.get("candidate") != {"sample_id": _SAMPLE_ID, "event_group_id": _EVENT_GROUP_ID}
        or _SAMPLE_ID not in candidate
        or _EVENT_GROUP_ID not in candidate
    ):
        raise ValueError("BEA PCE candidate identity is inconsistent across frozen artifacts.")
    approved = owner.get("approved_decisions", {})
    boundary = approved.get("attempt_boundary", {})
    if (
        forecast.get("input_cutoff") != _INPUT_CUTOFF
        or forecast.get("forecast_completion_deadline") != _COMPLETION_DEADLINE
        or approved.get("input_cutoff") != _INPUT_CUTOFF
        or approved.get("forecast_completion_deadline") != _COMPLETION_DEADLINE
        or provider.get("cli_provider") != _PROVIDER
        or provider.get("model_id") != _MODEL
        or provider.get("maximum_irh_to_cline_cli_processes") != 1
        or provider.get("irh_retry_allowed") is not False
        or provider.get("model_fallback_allowed") is not False
        or boundary.get("maximum_irh_to_cline_cli_processes") != 1
        or boundary.get("irh_retry_or_fallback") is not False
    ):
        raise ValueError("BEA PCE timing or one-CLI-process owner boundary has drifted.")
    if owner.get("authorization_boundary", {}).get("provider_call_authorized_now") is not False:
        raise ValueError(
            "Candidate owner decision must not be interpreted as provider-call authority."
        )

    evaluation_binding = execution.get("evaluation_binding")
    if not isinstance(evaluation_binding, dict):
        raise ValueError("BEA PCE execution contract has no evaluation binding.")
    evaluation_reference = _required_reference(
        evaluation_binding.get("evaluation_contract_reference"), "evaluation contract"
    )
    cohort_reference = _required_reference(
        evaluation_binding.get("cohort_manifest_reference"), "cohort manifest"
    )
    threshold_reference = _required_reference(
        evaluation_binding.get("threshold_evidence_reference"), "threshold evidence"
    )
    if not all(
        isinstance(value, str)
        for value in (evaluation_reference, cohort_reference, threshold_reference)
    ):
        raise ValueError("BEA PCE evaluation binding references are incomplete.")
    evaluation_hash = _required_sha256(
        evaluation_binding.get("evaluation_contract_sha256"), "evaluation contract"
    )
    cohort_hash = _required_sha256(
        evaluation_binding.get("cohort_manifest_sha256"), "cohort manifest"
    )
    threshold_hash = _required_sha256(
        evaluation_binding.get("threshold_evidence_sha256"), "threshold evidence"
    )
    identity_reference = evaluation_binding.get("workspace_identity_reference")
    identity_hash = evaluation_binding.get("workspace_identity_sha256")
    implementation_reference = evaluation_binding.get("implementation_bundle_reference")
    implementation_hash = evaluation_binding.get("implementation_bundle_sha256")
    if not all(
        isinstance(value, str) and len(value) == 64
        for value in (evaluation_hash, cohort_hash, threshold_hash)
    ):
        raise ValueError("BEA PCE evaluation binding requires exact raw SHA-256 values.")
    if not isinstance(identity_reference, str) or not isinstance(identity_hash, str):
        raise ValueError(
            "BEA PCE candidate must hash-bind a PCE-specific workspace identity record."
        )
    identity = _read_json(root, identity_reference, identity_hash)

    evaluation_raw = _read_artifact(root, evaluation_reference, evaluation_hash)
    cohort_raw = _read_artifact(root, cohort_reference, cohort_hash)
    threshold_raw = _read_artifact(root, threshold_reference, threshold_hash)
    try:
        evaluation = V04EvaluationContract.model_validate_json(evaluation_raw)
        cohort = V04CohortManifest.model_validate_json(cohort_raw)
        threshold = V04MatureForecastThresholdEvidence.model_validate_json(threshold_raw)
    except ValidationError as exc:
        raise ValueError(f"BEA PCE evaluation binding is invalid: {exc}") from exc

    if (
        evaluation.contract_id != "mvp-0.4-wp0-nonproduction-bea-pce-2026-08"
        or evaluation.status.value != "BLOCKED_CONTRACT"
        or threshold.contract_schema_version != evaluation.schema_version
        or evaluation.cohort_manifest_reference != cohort_reference
        or evaluation.cohort_manifest_sha256 != cohort_hash
        or cohort.contract_schema_version != evaluation.schema_version
        or cohort.manifest_id != "mvp-0.4-wp0-bea-pce-aug-2026-cohort-v1"
        or len(cohort.assignments) != 1
        or cohort.assignments[0].sample_id != _SAMPLE_ID
        or cohort.assignments[0].event_group_id != _EVENT_GROUP_ID
        or cohort.assignments[0].inclusion_status.value != "INCLUDED"
        or sample.get("split") != "DEVELOPMENT"
        or cohort.assignments[0].split is None
        or cohort.assignments[0].split.value != sample["split"]
        or cohort.assignments[0].cutoff_at != datetime.fromisoformat(_INPUT_CUTOFF)
        or cohort.assignments[0].label_version != evaluation.label_version
        or cohort.assignments[0].policy_version != evaluation.policy_version
        or threshold.minimum_mature_resolved_forecasts != 1
        or threshold.applicable_event_group_ids != [_EVENT_GROUP_ID]
    ):
        raise ValueError("BEA PCE evaluation, cohort, and threshold identities do not agree.")

    blockers = list(evaluation.blockers)
    if not blockers:
        blockers.append("evaluation_contract_is_not_ready")
    attestation_reference = evaluation_binding.get("pre_result_attestation_reference")
    attestation_hash = evaluation_binding.get("pre_result_attestation_sha256")
    if attestation_hash is None:
        blockers.append("pre_result_attestation_not_independently_authored_or_bound")
    else:
        if not isinstance(attestation_reference, str) or not isinstance(attestation_hash, str):
            raise ValueError("BEA PCE attestation reference and SHA-256 must both be present.")
        attestation = V04PreregistrationAttestation.model_validate_json(
            _read_artifact(root, attestation_reference, attestation_hash)
        )
        if (
            attestation.contract_schema_version != evaluation.schema_version
            or attestation.preregistered_at != threshold.preregistered_at
            or attestation.contract_schema_version != threshold.contract_schema_version
            or attestation.contract_basis_sha256
            != evaluation.compute_preregistration_basis_digest()
            or attestation.threshold_evidence_sha256 != threshold_hash
            or attestation.cohort_manifest_sha256 != cohort_hash
            or attestation.applicable_event_group_ids != [_EVENT_GROUP_ID]
        ):
            raise ValueError("BEA PCE attestation does not bind this evaluation package.")
        _read_artifact(
            root,
            attestation.independent_reviewer_reference,
            attestation.independent_reviewer_record_sha256,
        )
    if not isinstance(implementation_hash, str) or len(implementation_hash) != 64:
        blockers.append("implementation_bundle_not_frozen")
    elif isinstance(implementation_reference, str):
        implementation_manifest = _read_json(root, implementation_reference, implementation_hash)
        _validate_implementation_bundle_manifest(root, implementation_manifest)
    else:
        raise ValueError("BEA PCE implementation bundle has a hash but no reference.")
    if identity.get("status") != "FROZEN" or not identity.get("workspace_id"):
        blockers.append("dedicated_pce_workspace_identity_not_yet_frozen")
    if execution.get("authorization_effect") != (
        "Candidate boundary decisions do not authorize policy activation or a provider attempt. "
        "No provider call may occur until exact final artifacts and implementation receive "
        "independent preflight review, call-time sources and the official free-model catalog are "
        "rechecked, and a separate one-call owner authorization is validated. Preserve all v1, "
        "FOMC, retrospective, and failed-run evidence unchanged."
    ):
        raise ValueError("BEA PCE execution contract authorization boundary has drifted.")
    blockers.extend(
        [
            "input_archive_manifest_not_yet_frozen_and_reviewed",
            "provider_call_requires_a_separate_exact_one_call_owner_authorization",
        ]
    )
    return root, execution, evaluation, cohort, threshold, sorted(set(blockers))
