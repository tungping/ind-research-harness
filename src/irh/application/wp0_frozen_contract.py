"""Read-only verification of the frozen WP0 execution-contract chain."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Any

_WP0_CUTOFF = datetime.fromisoformat("2026-10-26T23:59:59-04:00")
_WP0_HORIZON_START = datetime.fromisoformat("2026-10-27T00:00:00-04:00")
_WP0_RESOLUTION_DEADLINE = datetime.fromisoformat("2026-10-30T23:59:59-04:00")
_WP0_WORKSPACE_ID = "3337beca-ae43-52fd-b65c-ae980da0a1cb"
_WP0_POLICY_ID = "mvp-0.4-wp0-nonproduction-eval"
_WP0_POLICY_VERSION = "1.1"
_WP0_PROVIDER = "cline"
_WP0_MODEL = "cline-free/deepseek-v4.1-flash"
_WP0_SAMPLE_ID = "wp0-np-fomc-2026-10-28-upper-bound-01"
_WP0_EVENT_GROUP_ID = "us-fomc-2026-10-27-28-policy-decision"
_WP0_QUESTION = (
    "After the FOMC meeting scheduled for 2026-10-27/28, is the upper bound of the "
    "official federal funds target range below 4.00%?"
)
_WP0_EXECUTION_CONTRACT_REFERENCE = (
    "docs/verification/contracts/v0.4/MVP-0.4-WP0-nonproduction-fomc-execution-v7.json"
)
_WP0_EXECUTION_CONTRACT_SHA256 = "997074a9fc866103f86ce148397cb4615ea43f6574cdbc3f7e17ac9cf17011b7"
_WP0_PREVIOUS_GATE_CONTRACT_REFERENCE = (
    "docs/verification/contracts/v0.4/MVP-0.4-WP0-nonproduction-fomc-execution-v6.json"
)
_WP0_PREVIOUS_GATE_CONTRACT_SHA256 = (
    "cfbaff27772d1391c7e0cb8e47a273ad18e976c2d6675c546137ae01c4914db4"
)
_WP0_PREVIOUS_EXECUTION_CONTRACT_REFERENCE = (
    "docs/verification/contracts/v0.4/MVP-0.4-WP0-nonproduction-fomc-execution-v5.json"
)
_WP0_PREVIOUS_EXECUTION_CONTRACT_SHA256 = (
    "06680537ea4898539fccb5027019cdb47eeeec429da6840891d96bc5c8e393ca"
)
_WP0_BASE_EXECUTION_CONTRACT_REFERENCE = (
    "docs/verification/contracts/v0.4/MVP-0.4-WP0-nonproduction-fomc-execution-v4.json"
)
_WP0_BASE_EXECUTION_CONTRACT_SHA256 = (
    "01676277d71391855144643e5204152345cbfa921c7574f703b8ac8435c4414c"
)
_WP0_IDENTITY_RECONCILIATION_REFERENCE = (
    "docs/verification/evidence/v0.4/WP0/2026-09-24-workspace-identity-reconciliation-01/"
    "registration-v1-identity-reconciliation.json"
)
_WP0_IDENTITY_RECONCILIATION_SHA256 = (
    "0d6e897681e3586219bf83027bea24284ed87fa9b1b06d874179d511f2c70f25"
)
_WP0_ALLOWED_SOURCES = (
    ("E1", "https://www.federalreserve.gov/monetarypolicy.htm"),
    (
        "E2",
        "https://www.federalreserve.gov/newsevents/pressreleases/monetary20260916a.htm",
    ),
    (
        "E3",
        "https://www.federalreserve.gov/newsevents/pressreleases/monetary20260916a1.htm",
    ),
    ("E4", "https://www.federalreserve.gov/newsevents/pressreleases/2026-press-fomc.htm"),
)
_WP0_TIMESTAMP_SEMANTICS = {
    "manifest_schema_version": "mvp-0.4.wp0.forecast-input-archive.v2",
    "source_publication_date": (
        "A date explicitly stated in the source content; null when the source does not state a "
        "publication date. Do not infer it from HTTP metadata."
    ),
    "http_last_modified_at": (
        "The server-reported HTTP Last-Modified value, if present, retained as separate metadata "
        "only; it is not a publication timestamp and is not used to establish cutoff eligibility."
    ),
    "retrieved_at": (
        "The time the exact archived bytes identified by sha256 were retrieved from the "
        "allowlisted HTTPS URL in this archive run. It establishes that those bytes were observed "
        "by the retriever by that time; it is not a source publication timestamp."
    ),
    "cutoff_eligibility_rule": (
        "Every archived input must have retrieved_at at or before the frozen forecast cutoff. "
        "Source publication dates and HTTP Last-Modified values are provenance metadata only and "
        "cannot substitute for retrieved_at."
    ),
    "required_sources": (
        "The manifest must contain exactly one byte-verified item for every frozen allowlisted "
        "source URL."
    ),
}


def _repository_root() -> Path:
    """Return the checkout that owns the pinned WP0 contracts and evidence."""
    return Path(__file__).resolve().parents[3]


def _resolve_frozen_artifact(repository_root: Path, reference: str, expected_sha256: str) -> bytes:
    relative = Path(reference)
    if (
        relative.is_absolute()
        or ".." in relative.parts
        or relative.parts[:2] != ("docs", "verification")
    ):
        raise ValueError("Frozen WP0 references must stay under docs/verification.")
    target = repository_root / relative
    if target.is_symlink():
        raise ValueError(f"Frozen WP0 artifact must not be a symlink: {reference}")
    resolved = target.resolve(strict=True)
    if not resolved.is_relative_to(repository_root) or not resolved.is_file():
        raise ValueError(f"Frozen WP0 artifact is not a repository file: {reference}")
    raw = resolved.read_bytes()
    actual_sha256 = hashlib.sha256(raw).hexdigest()
    if actual_sha256 != expected_sha256:
        raise ValueError(f"Frozen WP0 artifact hash mismatch for {reference}: {actual_sha256}")
    return raw


def verify_frozen_wp0_contracts() -> tuple[Path, dict[str, Any]]:
    """Verify the v7→v6→v5→v4 chain and every frozen source/policy artifact."""
    repository_root = _repository_root()
    execution_raw = _resolve_frozen_artifact(
        repository_root,
        _WP0_EXECUTION_CONTRACT_REFERENCE,
        _WP0_EXECUTION_CONTRACT_SHA256,
    )
    try:
        timestamp_amendment = json.loads(execution_raw)
    except json.JSONDecodeError as exc:
        raise ValueError("Frozen WP0 execution amendment is not valid JSON.") from exc

    if (
        timestamp_amendment.get("schema_version") != "mvp-0.4.wp0.provider-execution-amendment.v1"
        or timestamp_amendment.get("execution_contract_id")
        != "wp0-nonproduction-fomc-2026-10-single-attempt-v7"
        or timestamp_amendment.get("status") != "WAITING_FOR_INDEPENDENT_REVIEW_AND_CUTOFF"
    ):
        raise ValueError("Frozen WP0 timestamp-provenance amendment identity or status is invalid.")
    expected_previous_gate = {
        "reference": _WP0_PREVIOUS_GATE_CONTRACT_REFERENCE,
        "raw_sha256": _WP0_PREVIOUS_GATE_CONTRACT_SHA256,
    }
    if (
        timestamp_amendment.get("base_execution_contract") != expected_previous_gate
        or timestamp_amendment.get("supersedes_previous_execution_contract")
        != expected_previous_gate
        or timestamp_amendment.get("forecast_input_timestamp_semantics") != _WP0_TIMESTAMP_SEMANTICS
        or timestamp_amendment.get("amendment_effect")
        != "Adds an explicit, typed distinction between a source-stated publication date, HTTP Last-Modified metadata, and retrieval time of the exact archived bytes. Only retrieved_at establishes pre-cutoff availability. All v6 question, sample, event, cutoff, resolution, provider, model, attempt, policy, and authorization terms remain unchanged."
        or timestamp_amendment.get("authorization_effect")
        != "This amendment does not authorize immediate execution, policy activation, or a provider attempt. Preserve all v6 single-attempt, receipt, cutoff, call-time review, current-catalog, workspace, and outcome-unpublished gates. The new timestamp semantics and validator require independent review before any real activation or provider attempt."
    ):
        raise ValueError("WP0 timestamp-provenance amendment is invalid or changes authorization.")

    previous_gate_raw = _resolve_frozen_artifact(
        repository_root,
        _WP0_PREVIOUS_GATE_CONTRACT_REFERENCE,
        _WP0_PREVIOUS_GATE_CONTRACT_SHA256,
    )
    try:
        gate_amendment = json.loads(previous_gate_raw)
    except json.JSONDecodeError as exc:
        raise ValueError("Frozen WP0 execution-v6 contract is not valid JSON.") from exc
    if (
        gate_amendment.get("schema_version") != "mvp-0.4.wp0.provider-execution-amendment.v1"
        or gate_amendment.get("execution_contract_id")
        != "wp0-nonproduction-fomc-2026-10-single-attempt-v6"
        or gate_amendment.get("status") != "WAITING_FOR_INDEPENDENT_GATE_ACCEPTANCE_AND_CUTOFF"
    ):
        raise ValueError("Frozen WP0 acceptance-gate amendment identity or status is invalid.")
    expected_previous_contract = {
        "reference": _WP0_PREVIOUS_EXECUTION_CONTRACT_REFERENCE,
        "raw_sha256": _WP0_PREVIOUS_EXECUTION_CONTRACT_SHA256,
    }
    if (
        gate_amendment.get("base_execution_contract") != expected_previous_contract
        or gate_amendment.get("supersedes_previous_execution_contract")
        != expected_previous_contract
    ):
        raise ValueError("WP0 acceptance-gate amendment does not bind exact execution-v5 bytes.")
    previous_raw = _resolve_frozen_artifact(
        repository_root,
        _WP0_PREVIOUS_EXECUTION_CONTRACT_REFERENCE,
        _WP0_PREVIOUS_EXECUTION_CONTRACT_SHA256,
    )
    try:
        amendment = json.loads(previous_raw)
    except json.JSONDecodeError as exc:
        raise ValueError("Frozen WP0 execution-v5 contract is not valid JSON.") from exc
    if (
        amendment.get("schema_version") != "mvp-0.4.wp0.provider-execution-amendment.v1"
        or amendment.get("execution_contract_id")
        != "wp0-nonproduction-fomc-2026-10-single-attempt-v5"
        or amendment.get("status") != "WAITING_FOR_CUTOFF_AND_CALL_TIME_PREFLIGHT"
    ):
        raise ValueError("Frozen WP0 execution-v5 amendment identity or status is invalid.")
    base_reference = amendment["base_execution_contract"]["reference"]
    if base_reference != _WP0_BASE_EXECUTION_CONTRACT_REFERENCE:
        raise ValueError("WP0 execution amendment references an unexpected base contract.")
    base_sha256 = amendment["base_execution_contract"]["raw_sha256"]
    if base_sha256 != _WP0_BASE_EXECUTION_CONTRACT_SHA256:
        raise ValueError("WP0 execution amendment base contract hash is not frozen.")
    base_raw = _resolve_frozen_artifact(repository_root, base_reference, base_sha256)
    try:
        execution = json.loads(base_raw)
    except json.JSONDecodeError as exc:
        raise ValueError("Frozen WP0 base execution contract is not valid JSON.") from exc

    previous_contract = amendment["supersedes_previous_execution_contract"]
    if previous_contract != {"reference": base_reference, "raw_sha256": base_sha256}:
        raise ValueError("WP0 execution amendment does not supersede its exact base contract.")

    identity = amendment["identity_reconciliation"]
    if (
        identity["reference"] != _WP0_IDENTITY_RECONCILIATION_REFERENCE
        or identity["raw_sha256"] != _WP0_IDENTITY_RECONCILIATION_SHA256
        or identity["registration_v1_reference"]
        != execution["policy"]["registration_evidence_reference"]
        or identity["registration_v1_sha256"] != execution["policy"]["registration_evidence_sha256"]
        or identity["previous_workspace_id"] != execution["policy"]["isolated_workspace_id"]
        or identity["selected_workspace_path"] != execution["policy"]["isolated_workspace_path"]
        or identity["selected_workspace_id"] != _WP0_WORKSPACE_ID
        or identity["review_status"] != "PENDING_INDEPENDENT_REVIEW"
        or identity["review_required_before_any_real_activation_or_provider_attempt"] is not True
    ):
        raise ValueError("WP0 execution amendment identity reconciliation is invalid.")
    identity_raw = _resolve_frozen_artifact(
        repository_root, identity["reference"], identity["raw_sha256"]
    )
    try:
        identity_record = json.loads(identity_raw)
    except json.JSONDecodeError as exc:
        raise ValueError("WP0 workspace identity reconciliation is not valid JSON.") from exc
    selected_workspace = identity_record["selected_workspace"]
    decision = identity_record["reconciliation_decision"]
    if (
        identity_record.get("schema_version") != "mvp-0.4.wp0.workspace-identity-reconciliation.v1"
        or identity_record.get("classification")
        != "IMPLEMENTER_READ_ONLY_RECONCILIATION_PENDING_INDEPENDENT_REVIEW"
        or selected_workspace["path"] != identity["selected_workspace_path"]
        or selected_workspace["workspace_id"] != _WP0_WORKSPACE_ID
        or decision["execution_v4_workspace_id"] != identity["previous_workspace_id"]
        or decision["selected_workspace_id"] != _WP0_WORKSPACE_ID
    ):
        raise ValueError("WP0 workspace identity reconciliation content is inconsistent.")

    forecast = execution["forecast"]
    call = execution["provider_call"]
    policy = execution["policy"]
    expected_unchanged_terms = {
        "evaluation_target_id": execution["evaluation_target_id"],
        "sample_id": forecast["sample_id"],
        "event_group_id": forecast["event_group_id"],
        "question": forecast["question"],
        "forecast_cutoff": forecast["forecast_cutoff"],
        "resolution_deadline": forecast["resolution_deadline"],
        "allowed_sources": forecast["allowed_sources"],
        "provider": call["cli_provider"],
        "model_id": call["model_id"],
        "maximum_irh_to_cline_subprocess_attempts": call[
            "maximum_irh_to_cline_subprocess_attempts"
        ],
        "cline_mistake_retries": call["cline_mistake_retries"],
        "protocol_retry_allowed": call["protocol_retry_allowed"],
        "reviewer_call_allowed": call["reviewer_call_allowed"],
        "fallback_model_allowed": call["fallback_model_allowed"],
        "batch_expansion_allowed": call["batch_expansion_allowed"],
        "provider_cost_status": execution["cost_disclosure"]["provider_cost_status"],
        "policy_id": policy["policy_id"],
        "policy_version": policy["policy_version"],
        "policy_payload_sha256": policy["payload_raw_sha256"],
    }
    if amendment["unchanged_execution_terms"] != expected_unchanged_terms:
        raise ValueError("WP0 identity amendment changes frozen execution terms.")
    if (
        amendment["amendment_effect"]
        != "Only the isolated workspace ID binding is corrected. All fields not restated as the corrected workspace path/ID are inherited byte-for-byte from the referenced execution-v4 contract."
        or amendment["authorization_effect"]
        != "This amendment does not authorize immediate execution. Preserve the existing single-attempt authorization and all preflight/cutoff gates. Independent review of this identity reconciliation is required before any real activation or provider attempt."
    ):
        raise ValueError("WP0 identity amendment authorization boundary is invalid.")

    frozen_inputs = execution["frozen_inputs"]
    expected_identity_bindings = {
        "execution_v5_sha256": _WP0_PREVIOUS_EXECUTION_CONTRACT_SHA256,
        "review_evidence_report_sha256": (
            "d5f25a2ccbba8d7c524c7a083cfb3115be7be87b7c48270650373a5c323ed2f0"
        ),
        "review_evidence_manifest_sha256": (
            "4643025b4755a2820db061e05a3cc4e30c6510bd4c485353f9c9d75e4d7ff368"
        ),
        "identity_reconciliation_sha256": _WP0_IDENTITY_RECONCILIATION_SHA256,
        "registration_v1_sha256": identity["registration_v1_sha256"],
        "evaluation_contract_sha256": frozen_inputs["evaluation_contract_raw_sha256"],
        "threshold_evidence_sha256": frozen_inputs["threshold_evidence_raw_sha256"],
        "cohort_manifest_sha256": frozen_inputs["cohort_manifest_raw_sha256"],
        "candidate_freeze_sha256": frozen_inputs["candidate_freeze_raw_sha256"],
        "preregistration_attestation_sha256": frozen_inputs[
            "preregistration_attestation_raw_sha256"
        ],
        "policy_payload_sha256": execution["policy"]["payload_raw_sha256"],
        "call_authorization_sha256": execution["authorization"]["sha256"],
        "workspace_id": _WP0_WORKSPACE_ID,
        "allowed_source_urls": forecast["allowed_sources"],
    }
    expected_gate_requirement = {
        "receipt_field": "identity_gate_acceptance",
        "schema_version": "mvp-0.4.wp0.identity-gate-acceptance.v1",
        "decision_required": "ACCEPTED",
        "record_must_bind": expected_identity_bindings,
        "reviewed_at_must_not_postdate_receipt_issue": True,
        "provider_call_authorized_by_this_record": False,
        "full_wp0_accepted_by_this_record": False,
    }
    gate_requirement = gate_amendment.get("identity_gate_acceptance_requirement")
    if not isinstance(gate_requirement, dict) or gate_requirement != expected_gate_requirement:
        raise ValueError("WP0 acceptance-gate requirements do not match the frozen snapshot.")
    if gate_amendment.get("identity_reconciliation") != {
        "reference": _WP0_IDENTITY_RECONCILIATION_REFERENCE,
        "raw_sha256": _WP0_IDENTITY_RECONCILIATION_SHA256,
        "selected_workspace_id": _WP0_WORKSPACE_ID,
    }:
        raise ValueError("WP0 acceptance-gate amendment identity binding is invalid.")
    if gate_amendment.get("unchanged_v5_execution_terms") != expected_unchanged_terms:
        raise ValueError("WP0 acceptance-gate amendment changes execution-v5 terms.")
    if gate_amendment.get("authorization_effect") != (
        "This amendment does not authorize immediate execution. Preserve the existing single-attempt authorization and all cutoff/call-time preflight gates. The identity acceptance record is a necessary precondition for activation, but is not provider-call authorization, sample readiness, or full WP0 acceptance. The gate implementation and its acceptance record remain subject to independent review."
    ):
        raise ValueError("WP0 acceptance-gate amendment authorization boundary is invalid.")

    execution["base_execution_contract_sha256"] = base_sha256
    execution["execution_contract_sha256"] = _WP0_EXECUTION_CONTRACT_SHA256
    execution["forecast_input_timestamp_semantics"] = _WP0_TIMESTAMP_SEMANTICS
    execution["identity_reconciliation"] = identity
    execution["identity_gate_acceptance_requirement"] = gate_requirement
    execution["policy"]["isolated_workspace_id"] = _WP0_WORKSPACE_ID

    expected_artifacts = (
        (
            frozen_inputs["evaluation_contract_reference"],
            frozen_inputs["evaluation_contract_raw_sha256"],
        ),
        (
            frozen_inputs["threshold_evidence_reference"],
            frozen_inputs["threshold_evidence_raw_sha256"],
        ),
        (frozen_inputs["cohort_manifest_reference"], frozen_inputs["cohort_manifest_raw_sha256"]),
        (frozen_inputs["candidate_freeze_reference"], frozen_inputs["candidate_freeze_raw_sha256"]),
        (
            frozen_inputs["preregistration_attestation_reference"],
            frozen_inputs["preregistration_attestation_raw_sha256"],
        ),
        (
            frozen_inputs["independent_reviewer_record_reference"],
            frozen_inputs["independent_reviewer_record_sha256"],
        ),
        (execution["policy"]["payload_reference"], execution["policy"]["payload_raw_sha256"]),
        (execution["authorization"]["reference"], execution["authorization"]["sha256"]),
        (
            execution["policy"]["registration_evidence_reference"],
            execution["policy"]["registration_evidence_sha256"],
        ),
    )
    for reference, expected_sha256 in expected_artifacts:
        _resolve_frozen_artifact(repository_root, reference, expected_sha256)

    if (
        forecast["sample_id"] != _WP0_SAMPLE_ID
        or forecast["event_group_id"] != _WP0_EVENT_GROUP_ID
        or forecast["question"] != _WP0_QUESTION
        or forecast["forecast_cutoff"] != _WP0_CUTOFF.isoformat()
        or forecast["resolution_deadline"] != _WP0_RESOLUTION_DEADLINE.isoformat()
        or tuple(forecast["allowed_sources"]) != tuple(url for _, url in _WP0_ALLOWED_SOURCES)
        or forecast["post_cutoff_inputs_allowed_for_forecast"] is not False
        or forecast["outcome_must_remain_unpublished_at_call"] is not True
    ):
        raise ValueError("Frozen WP0 forecast terms differ from the dedicated CLI contract.")
    if (
        call["cli_provider"] != _WP0_PROVIDER
        or call["model_id"] != _WP0_MODEL
        or call["maximum_irh_to_cline_subprocess_attempts"] != 1
        or call["cline_mistake_retries"] != 0
        or call["protocol_retry_allowed"] is not False
        or call["reviewer_call_allowed"] is not False
        or call["fallback_model_allowed"] is not False
        or call["batch_expansion_allowed"] is not False
    ):
        raise ValueError("Frozen WP0 provider boundary differs from the one-shot CLI.")
    if (
        policy["policy_id"] != _WP0_POLICY_ID
        or policy["policy_version"] != _WP0_POLICY_VERSION
        or policy["isolated_workspace_id"] != _WP0_WORKSPACE_ID
        or policy["production_policy_change_authorized"] is not False
    ):
        raise ValueError("Frozen WP0 policy/workspace binding differs from the one-shot CLI.")
    if execution["cost_disclosure"]["provider_cost_status"] != "UNKNOWN_ACCEPTED":
        raise ValueError("Frozen WP0 cost disclosure is not UNKNOWN_ACCEPTED.")

    return repository_root, execution
