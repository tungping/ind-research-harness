"""JSON Schema generation and validation service."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from irh.contracts.anomaly import AnomalyCandidateResult
from irh.contracts.automation import (
    AutomationDaemonRun,
    AutomationIncident,
    AutomationMetrics,
    AutomationSchedule,
    FetchAttempt,
    FetchTask,
    IngestionBatch,
    NotificationEvent,
    RecoveryPolicy,
    ScheduledWindow,
    SourceCursor,
    SourceDefinition,
)
from irh.contracts.batch import (
    BatchInput,
    BatchItemRecord,
    BatchProcessResult,
    BatchQuota,
    BatchRun,
    DedupCandidateRecord,
    DedupPolicy,
    ProvenanceGroupRecord,
    TriageRecord,
)
from irh.contracts.branch_proposals import BranchProposalResult
from irh.contracts.canonical import CanonicalRevision
from irh.contracts.context import ContextSlice
from irh.contracts.diff import CommitOutcome, StateDiff
from irh.contracts.domain_playbook import DomainPlaybookResult
from irh.contracts.exchange import ExchangeManifest
from irh.contracts.failure_attribution import (
    FailureArtifactEvidence,
    FailureAttributionRecord,
    FailureAttributionRequest,
    FailureAttributionRunView,
    FailureAttributionSummary,
    FailureCause,
)
from irh.contracts.forecast import (
    ForecastAdjudication,
    ForecastAdjudicationRequest,
    ForecastBasisReference,
    ForecastLedgerData,
    ForecastRecordRequest,
    ForecastTerms,
)
from irh.contracts.industry_graph import IndustryGraphResult
from irh.contracts.manifest import SourceManifest
from irh.contracts.network_profile import NetworkProfile
from irh.contracts.research import ResearchContract
from irh.contracts.result import ResultPackage
from irh.contracts.retrieval import (
    RetrievalPolicy,
    RetrievalResult,
    RetrievedCandidate,
    RobotsSnapshot,
)
from irh.contracts.review import ReviewResult, ReviewTask
from irh.contracts.state_hygiene import StateHygieneResult
from irh.contracts.v03_integration import V03IntegrationResult
from irh.contracts.v04_calibration import (
    V04CalibrationArtifactCheck,
    V04CalibrationCitationLink,
    V04CalibrationContinuityResult,
    V04CalibrationCostGroup,
    V04CalibrationCostLedgerEvidence,
    V04CalibrationCostSummary,
    V04CalibrationEvaluationCase,
    V04CalibrationEvaluationResults,
    V04CalibrationEvaluationSet,
    V04CalibrationEvaluationSetAttestation,
    V04CalibrationEvidenceArtifact,
    V04CalibrationForecastLabelEvidence,
    V04CalibrationGuardrailEvaluationSetCheck,
    V04CalibrationGuardrailMetricResult,
    V04CalibrationInputBundle,
    V04CalibrationMajorConclusion,
    V04CalibrationMetricResult,
    V04CalibrationObservedCaseDecision,
    V04CalibrationReport,
    V04CalibrationReviewEvidence,
)
from irh.contracts.v04_evaluation import (
    V04CohortManifest,
    V04EvaluationContract,
    V04PreregistrationAttestation,
)
from irh.contracts.workspace import WorkspaceConfig

SCHEMAS: dict[str, type[BaseModel]] = {
    "anomaly-candidate.schema.json": AnomalyCandidateResult,
    "branch-proposal.schema.json": BranchProposalResult,
    "batch-input.schema.json": BatchInput,
    "batch-item.schema.json": BatchItemRecord,
    "batch-process-result.schema.json": BatchProcessResult,
    "batch-quota.schema.json": BatchQuota,
    "batch-run.schema.json": BatchRun,
    "dedup-policy.schema.json": DedupPolicy,
    "state-diff.schema.json": StateDiff,
    "canonical-revision.schema.json": CanonicalRevision,
    "commit-outcome.schema.json": CommitOutcome,
    "workspace.schema.json": WorkspaceConfig,
    "source-manifest.schema.json": SourceManifest,
    "context-slice.schema.json": ContextSlice,
    "research-contract.schema.json": ResearchContract,
    "result-package.schema.json": ResultPackage,
    "review-task.schema.json": ReviewTask,
    "review-result.schema.json": ReviewResult,
    "dedup-candidate.schema.json": DedupCandidateRecord,
    "exchange-manifest.schema.json": ExchangeManifest,
    "industry-graph.schema.json": IndustryGraphResult,
    "domain-playbook.schema.json": DomainPlaybookResult,
    "source-definition.schema.json": SourceDefinition,
    "source-cursor.schema.json": SourceCursor,
    "automation-schedule.schema.json": AutomationSchedule,
    "scheduled-window.schema.json": ScheduledWindow,
    "fetch-task.schema.json": FetchTask,
    "fetch-attempt.schema.json": FetchAttempt,
    "ingestion-batch.schema.json": IngestionBatch,
    "automation-incident.schema.json": AutomationIncident,
    "notification-event.schema.json": NotificationEvent,
    "automation-metrics.schema.json": AutomationMetrics,
    "automation-daemon-run.schema.json": AutomationDaemonRun,
    "recovery-policy.schema.json": RecoveryPolicy,
    "retrieval-policy.schema.json": RetrievalPolicy,
    "retrieved-candidate.schema.json": RetrievedCandidate,
    "retrieval-result.schema.json": RetrievalResult,
    "robots-snapshot.schema.json": RobotsSnapshot,
    "provenance-group.schema.json": ProvenanceGroupRecord,
    "triage-record.schema.json": TriageRecord,
    "network-profile.schema.json": NetworkProfile,
    "state-hygiene.schema.json": StateHygieneResult,
    "v0-3-integration.schema.json": V03IntegrationResult,
    "v0-4-evaluation-contract.schema.json": V04EvaluationContract,
    "v0-4-cohort-manifest.schema.json": V04CohortManifest,
    "v0-4-preregistration-attestation.schema.json": V04PreregistrationAttestation,
    "v0-4-calibration-evidence-artifact.schema.json": V04CalibrationEvidenceArtifact,
    "v0-4-calibration-forecast-label-evidence.schema.json": V04CalibrationForecastLabelEvidence,
    "v0-4-calibration-review-evidence.schema.json": V04CalibrationReviewEvidence,
    "v0-4-calibration-cost-ledger-evidence.schema.json": V04CalibrationCostLedgerEvidence,
    "v0-4-calibration-cost-group.schema.json": V04CalibrationCostGroup,
    "v0-4-calibration-cost-summary.schema.json": V04CalibrationCostSummary,
    "v0-4-calibration-input-bundle.schema.json": V04CalibrationInputBundle,
    "v0-4-calibration-metric-result.schema.json": V04CalibrationMetricResult,
    "v0-4-calibration-evaluation-case.schema.json": V04CalibrationEvaluationCase,
    "v0-4-calibration-observed-case-decision.schema.json": V04CalibrationObservedCaseDecision,
    "v0-4-calibration-major-conclusion.schema.json": V04CalibrationMajorConclusion,
    "v0-4-calibration-citation-link.schema.json": V04CalibrationCitationLink,
    "v0-4-calibration-continuity-result.schema.json": V04CalibrationContinuityResult,
    "v0-4-calibration-evaluation-set.schema.json": V04CalibrationEvaluationSet,
    "v0-4-calibration-evaluation-results.schema.json": V04CalibrationEvaluationResults,
    "v0-4-calibration-evaluation-set-attestation.schema.json": V04CalibrationEvaluationSetAttestation,
    "v0-4-calibration-guardrail-metric-result.schema.json": V04CalibrationGuardrailMetricResult,
    "v0-4-calibration-guardrail-evaluation-set-check.schema.json": V04CalibrationGuardrailEvaluationSetCheck,
    "v0-4-calibration-artifact-check.schema.json": V04CalibrationArtifactCheck,
    "v0-4-calibration-report.schema.json": V04CalibrationReport,
    "forecast-basis-reference.schema.json": ForecastBasisReference,
    "forecast-terms.schema.json": ForecastTerms,
    "forecast-ledger-data.schema.json": ForecastLedgerData,
    "forecast-record-request.schema.json": ForecastRecordRequest,
    "forecast-adjudication-request.schema.json": ForecastAdjudicationRequest,
    "forecast-adjudication.schema.json": ForecastAdjudication,
    "failure-cause.schema.json": FailureCause,
    "failure-artifact-evidence.schema.json": FailureArtifactEvidence,
    "failure-attribution-request.schema.json": FailureAttributionRequest,
    "failure-attribution-record.schema.json": FailureAttributionRecord,
    "failure-attribution-summary.schema.json": FailureAttributionSummary,
    "failure-attribution-run-view.schema.json": FailureAttributionRunView,
}


def export_schemas(out_dir: Path) -> list[str]:
    """Export public JSON schemas to target directory."""
    out_dir.mkdir(parents=True, exist_ok=True)
    exported: list[str] = []
    for filename, model in SCHEMAS.items():
        schema_dict = model.model_json_schema()
        content = json.dumps(schema_dict, indent=2, sort_keys=True) + "\n"
        target_path = out_dir / filename
        target_path.write_text(content, encoding="utf-8")
        exported.append(filename)
    return exported


def check_schemas(schema_dir: Path) -> dict[str, Any]:
    """Check if on-disk schemas match current Pydantic models."""
    results: dict[str, bool] = {}
    diffs: dict[str, str] = {}
    for filename, model in SCHEMAS.items():
        target_path = schema_dir / filename
        if not target_path.is_file():
            results[filename] = False
            diffs[filename] = "File missing"
            continue

        expected = json.dumps(model.model_json_schema(), indent=2, sort_keys=True) + "\n"
        actual = target_path.read_text(encoding="utf-8")
        if actual == expected:
            results[filename] = True
        else:
            results[filename] = False
            diffs[filename] = "Schema content differs"

    all_matched = all(results.values()) and len(results) == len(SCHEMAS)
    return {
        "matched": all_matched,
        "results": results,
        "diffs": diffs,
    }
