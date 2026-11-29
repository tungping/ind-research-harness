"""W4 batch processing, deterministic deduplication, provenance, and triage.

The service owns only the acquisition-to-triage boundary.  It never calls a
provider or writes canonical research state.  ANALYZE and RESEARCH decisions
are handed to a narrow dispatcher that is expected to wrap the existing
Scan/Runner/ResearchContract/QA chain.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import combinations
from pathlib import Path
from typing import Protocol
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session, sessionmaker

from irh.application.runner import ControlledRunner
from irh.application.workspace import load_workspace_config
from irh.contracts.automation import FetchResultClass, _utc_timestamp
from irh.contracts.batch import (
    DEDUP_ALGORITHM_VERSION,
    DEDUP_NORMALIZATION_VERSION,
    DEDUP_POLICY_VERSION,
    DEDUP_SCORE_COMPOSITION,
    BatchInput,
    BatchItemRecord,
    BatchItemState,
    BatchProcessResult,
    BatchQuota,
    BatchRun,
    BatchStatus,
    DedupCandidateRecord,
    DedupPolicy,
    DedupRelation,
    ProvenanceGroupRecord,
    ProvenanceRelation,
    TriageDispatchState,
    TriageRecord,
)
from irh.contracts.research import (
    RESEARCH_CONTRACT_SCHEMA_VERSION,
    BudgetRequirements,
    QuestionType,
    ResearchContract,
    ResearchDepth,
)
from irh.contracts.triage import TriageAction
from irh.domain.common import IdFactory, WorkspaceMode
from irh.domain.domain_pack import (
    DomainPack,
    DomainPackError,
    load_workspace_domain_pack,
    merge_keywords,
)
from irh.infrastructure.artifacts.store import ArtifactRecord, ArtifactStore
from irh.infrastructure.persistence.database import (
    create_sqlite_engine,
    get_current_revision,
    get_head_revision,
    get_session_factory,
)
from irh.infrastructure.persistence.lock import workspace_lock
from irh.infrastructure.persistence.models import (
    ArtifactModel,
    BatchItemModel,
    BatchRunModel,
    ContractModel,
    DedupCandidateModel,
    FetchAttemptModel,
    ObservationModel,
    ProvenanceGroupModel,
    ReportBuildModel,
    RunModel,
    RunRecordModel,
    ScheduledWindowModel,
    SourceModel,
    SourceRobotsModel,
    SourceSnapshotModel,
    TriageDecisionModel,
    WorkspaceMetaModel,
)
from irh.infrastructure.retrieval.http import canonicalize_url
from irh.ports.automation import AutomationConflictError, AutomationNotFoundError
from irh.ports.clock import Clock, SystemClock
from irh.ports.random import RandomSource, SystemRandomSource

NEAR_DUPLICATE_ALGORITHM_VERSION = DEDUP_ALGORITHM_VERSION
TRIAGE_RULE_VERSION = "w4-triage-v1"
DEFAULT_NEAR_DUPLICATE_THRESHOLD = 0.82
DEFAULT_NGRAM_SIZE = 3
DISPATCH_CLAIM_LEASE_SECONDS = 300
BATCH_WORKSPACE_LOCK_TIMEOUT_SECONDS = 5.0

_FALSIFIER_KEYWORDS = (
    "correction",
    "restatement",
    "withdrawn",
    "retracted",
    "downward revision",
    "loss",
    "falsifier",
    "unexpected decline",
    "cancels order",
    "cancelled order",
    "更正",
    "修正",
    "撤回",
    "下滑",
    "下调",
)
_ANALYZE_KEYWORDS = (
    "revenue",
    "operating income",
    "shipment",
    "hbm",
    "dram",
    "asp",
    "margin",
    "guidance",
    "bit growth",
    "units",
    "$",
    "收入",
    "利润",
    "出货",
    "存储",
    "芯片",
    "指引",
)
_RECORD_KEYWORDS = (
    "wafer",
    "accelerator",
    "nand",
    "packaging",
    "capacity",
    "inventory",
    "compute",
    "tsmc",
    "nvidia",
    "sk hynix",
    "samsung",
    "micron",
    "晶圆",
    "算力",
    "库存",
    "产能",
)
_TRACKING_QUERY_KEYS = frozenset(
    {
        "utm_source",
        "utm_medium",
        "utm_campaign",
        "utm_term",
        "utm_content",
        "gclid",
        "dclid",
        "fbclid",
        "mc_cid",
        "mc_eid",
    }
)


class BatchProcessingError(Exception):
    """Raised when a W4 batch cannot be safely processed."""


class DownstreamDispatchRejected(BatchProcessingError):
    """Raised by a dispatcher when a triage handoff is explicitly rejected."""


class DownstreamDispatchUnknown(BatchProcessingError):
    """Raised when acceptance may have happened but its acknowledgement was lost."""

    def __init__(self, message: str, downstream_run_id: str | None = None) -> None:
        super().__init__(message)
        self.downstream_run_id = downstream_run_id


class DownstreamTriageDispatcher(Protocol):
    """Narrow handoff to the existing research quality chain."""

    def dispatch(self, workspace_path: Path, triage: TriageRecord) -> str:
        """Return a durable downstream run ID or raise on rejection."""
        ...


class DownstreamTriageReconciler(Protocol):
    """Optional idempotency query for a handoff whose acknowledgement was lost."""

    def reconcile(self, workspace_path: Path, triage: TriageRecord) -> str:
        """Return the already accepted downstream run ID without creating one."""
        ...


def _triage_question(triage: TriageRecord) -> str:
    return f"Review {triage.action.value} triage for observation {triage.observation_id}"


def _triage_purpose(dispatch_key: str) -> str:
    return (
        f"W4 triage handoff dispatch_key={dispatch_key} to the existing controlled research chain"
    )


@dataclass(frozen=True)
class _DispatchClaim:
    """A durable ownership token held while making one downstream call."""

    triage: TriageRecord
    token: str


class ControlledRunnerTriageDispatcher:
    """Idempotent offline adapter from W4 triage to the existing runner planner."""

    @staticmethod
    def _existing_handoff(
        session: Session,
        stable_run_id: str,
        triage: TriageRecord,
        source_id: str,
        permitted_artifacts: list[str],
        expected_topic_id: str,
        expected_contract_id: str,
        expected_record_id: str,
        expected_simulated: bool,
    ) -> str | None:
        existing = session.get(RunModel, stable_run_id)
        contract_rows = list(
            session.scalars(
                select(ContractModel)
                .where(ContractModel.run_id == stable_run_id)
                .order_by(ContractModel.contract_id, ContractModel.version)
            ).all()
        )
        contract_records = list(
            session.scalars(
                select(RunRecordModel)
                .where(
                    RunRecordModel.run_id == stable_run_id,
                    RunRecordModel.record_kind == "research_contract",
                )
                .order_by(RunRecordModel.attempt_no, RunRecordModel.record_id)
            ).all()
        )
        if existing is None and not contract_rows and not contract_records:
            return None
        if existing is None or len(contract_rows) != 1 or len(contract_records) != 1:
            raise DownstreamDispatchRejected(
                f"downstream run '{stable_run_id}' has an ambiguous or incomplete persisted "
                f"handoff (run={'present' if existing is not None else 'missing'}, "
                f"contracts={len(contract_rows)}, research_contract_records={len(contract_records)}); "
                "expected exactly one of each"
            )
        contract_row = contract_rows[0]
        if existing.lifecycle != "READY" or existing.kind != "research":
            raise DownstreamDispatchRejected(
                f"downstream run '{stable_run_id}' is not a READY research run"
            )
        contract_record = contract_records[0]
        try:
            contract = ResearchContract.model_validate_json(contract_record.payload_json)
        except Exception as exc:
            raise DownstreamDispatchRejected(
                f"downstream run '{stable_run_id}' has an invalid research contract"
            ) from exc

        expected_budget = BudgetRequirements(
            max_tokens=None,
            max_cost_usd="0",
            max_external_calls=0,
        )
        expected_requirements = ["REQ-FACTUAL-01", "REQ-FACTUAL-02"]
        expected_delivery = [
            "Return only valid proposals adhering to result-package schema",
            "Provide explicit locator citations for all factual claims",
        ]
        identity_matches = (
            existing.run_id == stable_run_id
            and existing.kind == "research"
            and existing.topic_id == expected_topic_id
            and existing.stage == "NORMALIZE"
            and existing.checkpoint_version == 0
            and existing.wait_reason is None
            and existing.completeness is None
            and existing.resolution is None
            and existing.commit_disposition is None
            and contract.run_id == stable_run_id
            and contract.topic_id == expected_topic_id
            and contract.context.topic_id == contract.topic_id
            and contract.context.base_state_version == contract.base_state_version
            and contract.contract_id == expected_contract_id
            and contract.version == 1
            and contract.base_state_version == contract_row.base_state_version
            and contract.policy_id == contract_row.policy_id
            and contract.schema_version == RESEARCH_CONTRACT_SCHEMA_VERSION
            and contract_row.schema_version == contract.schema_version
            and contract_row.run_id == stable_run_id
            and contract_row.contract_id == expected_contract_id
            and contract_row.version == contract.version
            and contract_row.payload_hash == contract.compute_hash()
            and contract_record.record_id == expected_record_id
            and contract_record.run_id == stable_run_id
            and contract_record.record_kind == "research_contract"
            and contract_record.input_digest == contract.compute_hash()
            and contract_record.payload_json == contract.canonical_json()
            and contract_record.stage == "NORMALIZE"
            and contract_record.attempt_no == 1
            and contract_record.artifact_hash is None
            and bool(contract.knowledge_cutoff.strip())
            and contract.question == _triage_question(triage)
            and contract.question_type is QuestionType.FACTUAL
            and contract.purpose == _triage_purpose(triage.dispatch_key)
            and contract.depth is ResearchDepth.SHALLOW
            and contract.permitted_source_ids == [source_id]
            and contract.permitted_artifact_hashes == permitted_artifacts
            and contract.requirement_ids == expected_requirements
            and contract.capabilities_required.simulated == expected_simulated
            and contract.capabilities_required.tools == []
            and contract.delivery_requirements == expected_delivery
            and contract.deadline_at is None
            and contract.budget.model_dump(mode="json") == expected_budget.model_dump(mode="json")
        )
        if not identity_matches:
            raise DownstreamDispatchRejected(
                f"stable downstream run '{stable_run_id}' is occupied by an incompatible handoff"
            )
        return stable_run_id

    def dispatch(self, workspace_path: Path, triage: TriageRecord) -> str:
        if triage.action not in {TriageAction.ANALYZE, TriageAction.RESEARCH}:
            raise DownstreamDispatchRejected(
                f"triage action '{triage.action.value}' is not dispatchable"
            )

        engine = create_sqlite_engine(workspace_path / "state.sqlite3")
        session_factory = get_session_factory(engine)
        stable_run_id: str | None = None
        try:
            with session_factory() as session:
                observation = session.get(ObservationModel, triage.observation_id)
                if observation is None:
                    raise DownstreamDispatchRejected(
                        f"observation '{triage.observation_id}' does not exist"
                    )
                snapshot = session.get(SourceSnapshotModel, observation.snapshot_id)
                if snapshot is None:
                    raise DownstreamDispatchRejected(
                        f"snapshot '{observation.snapshot_id}' does not exist"
                    )
                source_id = snapshot.source_id
                permitted_artifacts = sorted({snapshot.raw_hash, snapshot.normalized_hash})

            workspace_config = load_workspace_config(workspace_path)
            mode = workspace_config.mode
            stable_run_id = IdFactory.make_id(mode, seed=f"w4-downstream-run:{triage.dispatch_key}")
            expected_contract_id = IdFactory.make_id(mode, seed=f"contract-{stable_run_id}-v1")
            expected_record_id = IdFactory.make_id(mode, seed=f"rec-plan-{expected_contract_id}")
            with session_factory() as session:
                existing_id = self._existing_handoff(
                    session,
                    stable_run_id,
                    triage,
                    source_id,
                    permitted_artifacts,
                    workspace_config.topic_id,
                    expected_contract_id,
                    expected_record_id,
                    mode == WorkspaceMode.FIXTURE,
                )
                if existing_id is not None:
                    return existing_id

            runner = ControlledRunner(workspace_path)
            try:
                try:
                    created_run_id, _contract = runner.create_run(
                        question=_triage_question(triage),
                        question_type=QuestionType.FACTUAL,
                        purpose=_triage_purpose(triage.dispatch_key),
                        depth=ResearchDepth.SHALLOW,
                        run_id=stable_run_id,
                        budget=BudgetRequirements(
                            max_tokens=None,
                            max_cost_usd="0",
                            max_external_calls=0,
                        ),
                        permitted_source_ids=[source_id],
                        permitted_artifact_hashes=permitted_artifacts,
                    )
                    return created_run_id
                except IntegrityError:
                    with session_factory() as session:
                        existing_id = self._existing_handoff(
                            session,
                            stable_run_id,
                            triage,
                            source_id,
                            permitted_artifacts,
                            workspace_config.topic_id,
                            expected_contract_id,
                            expected_record_id,
                            mode == WorkspaceMode.FIXTURE,
                        )
                        if existing_id is not None:
                            return existing_id
                    raise
            finally:
                runner.close()
        except DownstreamDispatchRejected:
            raise
        except Exception as exc:
            raise DownstreamDispatchUnknown(
                f"controlled runner handoff acknowledgement is unknown: {exc}",
                downstream_run_id=stable_run_id,
            ) from exc
        finally:
            engine.dispose()

    def reconcile(self, workspace_path: Path, triage: TriageRecord) -> str:
        """Query the stable runner handoff without issuing a new create call."""
        if triage.action not in {TriageAction.ANALYZE, TriageAction.RESEARCH}:
            raise DownstreamDispatchRejected(
                f"triage action '{triage.action.value}' is not dispatchable"
            )

        engine = create_sqlite_engine(workspace_path / "state.sqlite3")
        session_factory = get_session_factory(engine)
        stable_run_id: str | None = None
        try:
            with session_factory() as session:
                observation = session.get(ObservationModel, triage.observation_id)
                if observation is None:
                    raise DownstreamDispatchRejected(
                        f"observation '{triage.observation_id}' does not exist"
                    )
                snapshot = session.get(SourceSnapshotModel, observation.snapshot_id)
                if snapshot is None:
                    raise DownstreamDispatchRejected(
                        f"snapshot '{observation.snapshot_id}' does not exist"
                    )
                source_id = snapshot.source_id
                permitted_artifacts = sorted({snapshot.raw_hash, snapshot.normalized_hash})

            workspace_config = load_workspace_config(workspace_path)
            stable_run_id = IdFactory.make_id(
                workspace_config.mode,
                seed=f"w4-downstream-run:{triage.dispatch_key}",
            )
            expected_contract_id = IdFactory.make_id(
                workspace_config.mode, seed=f"contract-{stable_run_id}-v1"
            )
            expected_record_id = IdFactory.make_id(
                workspace_config.mode, seed=f"rec-plan-{expected_contract_id}"
            )
            with session_factory() as session:
                existing_id = self._existing_handoff(
                    session,
                    stable_run_id,
                    triage,
                    source_id,
                    permitted_artifacts,
                    workspace_config.topic_id,
                    expected_contract_id,
                    expected_record_id,
                    workspace_config.mode == WorkspaceMode.FIXTURE,
                )
            if existing_id is None:
                raise DownstreamDispatchUnknown(
                    "stable downstream handoff was not found during reconciliation",
                    downstream_run_id=stable_run_id,
                )
            return existing_id
        except (DownstreamDispatchRejected, DownstreamDispatchUnknown):
            raise
        except Exception as exc:
            raise DownstreamDispatchUnknown(
                f"controlled runner reconciliation query failed: {exc}",
                downstream_run_id=stable_run_id,
            ) from exc
        finally:
            engine.dispose()


Failpoint = Callable[[str], None]


def normalize_similarity_text(title: str, extracted_text: str) -> str:
    """Normalize title and body for deterministic lexical similarity only."""
    combined = unicodedata.normalize("NFKC", f"{title}\n{extracted_text}").casefold()
    return re.sub(r"\s+", " ", combined).strip()


def character_ngrams(text: str, ngram_size: int = DEFAULT_NGRAM_SIZE) -> frozenset[str]:
    """Return a set of character n-grams, retaining short non-empty text."""
    if ngram_size < 1:
        raise ValueError("ngram_size must be positive")
    if not text:
        return frozenset()
    if len(text) <= ngram_size:
        return frozenset({text})
    return frozenset(
        text[index : index + ngram_size] for index in range(len(text) - ngram_size + 1)
    )


def jaccard_similarity(left: frozenset[str], right: frozenset[str]) -> float:
    """Compute set Jaccard similarity with an explicit empty-set rule."""
    if not left and not right:
        return 1.0
    union = left | right
    if not union:
        return 0.0
    return len(left & right) / len(union)


def simhash64(ngrams: frozenset[str]) -> int:
    """Compute a deterministic 64-bit SimHash from the n-gram set."""
    if not ngrams:
        return 0
    vector = [0] * 64
    for ngram in sorted(ngrams):
        digest = int.from_bytes(hashlib.sha256(ngram.encode("utf-8")).digest()[:8], "big")
        for bit in range(64):
            vector[bit] += 1 if digest & (1 << bit) else -1
    result = 0
    for bit, value in enumerate(vector):
        if value >= 0:
            result |= 1 << bit
    return result


def simhash_similarity(left: int, right: int) -> float:
    """Return normalized Hamming similarity for two 64-bit hashes."""
    return 1.0 - ((left ^ right).bit_count() / 64.0)


def near_duplicate_score(
    left_title: str,
    left_text: str,
    right_title: str,
    right_text: str,
    *,
    ngram_size: int = DEFAULT_NGRAM_SIZE,
) -> float:
    """Combine character n-gram Jaccard and SimHash similarity."""
    left_ngrams = character_ngrams(normalize_similarity_text(left_title, left_text), ngram_size)
    right_ngrams = character_ngrams(normalize_similarity_text(right_title, right_text), ngram_size)
    score = (
        jaccard_similarity(left_ngrams, right_ngrams)
        + simhash_similarity(simhash64(left_ngrams), simhash64(right_ngrams))
    ) / 2.0
    return round(score, 12)


def evaluate_batch_triage(
    observation_id: str,
    text_hash: str,
    text: str,
    *,
    pack: DomainPack | None = None,
) -> TriageRecord:
    """Evaluate one observation with versioned, explainable W4 rules."""
    lower_text = text.casefold()
    if not lower_text.strip() or len(lower_text.strip()) < 5:
        action = TriageAction.IGNORE
        rule_id = "W4-IGNORE-01"
        reason = "Observation text is empty or too short"
    else:
        if pack is not None:
            base_analyze = (
                "revenue",
                "operating income",
                "shipment",
                "asp",
                "margin",
                "guidance",
                "units",
                "$",
                "收入",
                "利润",
                "出货",
                "指引",
            )
            falsifier_kws = merge_keywords(pack.triage.falsifier, _FALSIFIER_KEYWORDS)
            analyze_kws = merge_keywords(pack.triage.analyze, base_analyze)
            record_kws = pack.triage.record
            domain_label = pack.domain_id
        else:
            falsifier_kws = _FALSIFIER_KEYWORDS
            analyze_kws = _ANALYZE_KEYWORDS
            record_kws = _RECORD_KEYWORDS
            domain_label = "semiconductor"

        action = TriageAction.DEFER
        rule_id = "W4-DEFER-01"
        reason = "Content does not meet the immediate W4 analysis or research rules"
        for keyword in falsifier_kws:
            if keyword.casefold() in lower_text:
                action = TriageAction.RESEARCH
                rule_id = "W4-RESEARCH-01"
                reason = f"Matches a potential falsifier or retraction keyword '{keyword}'"
                break
        else:
            for keyword in analyze_kws:
                if keyword.casefold() in lower_text:
                    action = TriageAction.ANALYZE
                    rule_id = "W4-ANALYZE-01"
                    reason = f"Contains an operational or financial disclosure keyword '{keyword}'"
                    break
            else:
                for keyword in record_kws:
                    if keyword.casefold() in lower_text:
                        action = TriageAction.RECORD
                        rule_id = "W4-RECORD-01"
                        reason = f"Contains {domain_label} domain context keyword '{keyword}'"
                        break
    return TriageRecord(
        decision_id="pending",
        batch_item_id="pending",
        observation_id=observation_id,
        action=action,
        rule_id=rule_id,
        rule_version=TRIAGE_RULE_VERSION,
        input_digest=text_hash,
        reason=reason,
        dispatch_state=TriageDispatchState.AUTO_TERMINAL,
        dispatch_key="pending",
        created_at="2026-01-01T00:00:00+00:00",
    )


@dataclass(frozen=True)
class _PreparedInput:
    """Normalized input values used for stable planning and sorting."""

    item: BatchInput
    canonical_url: str
    canonical_link: str | None
    raw_sha256: str
    extracted_sha256: str
    item_id: str


@dataclass(frozen=True)
class _ItemPlan:
    """Prepared input plus its stage trace and whether it was newly persisted."""

    prepared: _PreparedInput
    stage_trace: tuple[str, ...]
    new: bool


def _sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _clock_iso(clock: Clock) -> str:
    """Return a database-safe UTC timestamp from an injected clock."""
    normalized = _utc_timestamp(clock.now_iso())
    if normalized is None:  # pragma: no cover - Clock.now_iso is non-optional
        raise BatchProcessingError("clock returned an empty timestamp")
    return normalized


def _clock_iso_after(clock: Clock, seconds: int) -> str:
    """Return a canonical UTC timestamp after a bounded lease interval."""
    normalized = _utc_timestamp((clock.now() + timedelta(seconds=seconds)).isoformat())
    if normalized is None:  # pragma: no cover - Clock.now is timezone-aware
        raise BatchProcessingError("clock returned an empty lease timestamp")
    return normalized


def _parse_iso_timestamp(value: str) -> datetime:
    """Parse a persisted timestamp for lease comparison."""
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise BatchProcessingError("persisted dispatch lease timestamp is not timezone-aware")
    return parsed


def _canonical_batch_url(value: str) -> str:
    """Validate a bounded URL before applying W4 cache identity policy."""
    if (
        not value
        or len(value) > 2048
        or any(character.isspace() or ord(character) < 32 for character in value)
    ):
        raise ValueError("batch URL is empty or contains whitespace/control characters")
    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError as exc:
        raise ValueError("batch URL is malformed") from exc
    if parsed.scheme.lower() not in {"http", "https"} or not hostname:
        raise ValueError("batch URL must use http or https and contain a host")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("batch URL must not contain userinfo")
    expected_port = 443 if parsed.scheme.lower() == "https" else 80
    if port not in (None, expected_port):
        raise ValueError("batch URL must use the standard scheme port")
    query_pairs = parse_qsl(parsed.query, keep_blank_values=True)
    material_query = [
        (key, query_value)
        for key, query_value in query_pairs
        if key.casefold() not in _TRACKING_QUERY_KEYS
    ]
    if len(material_query) != len(query_pairs):
        value = urlunsplit(
            (
                parsed.scheme,
                parsed.netloc,
                parsed.path,
                urlencode(material_query, doseq=True),
                parsed.fragment,
            )
        )
    return canonicalize_url(value)


def _host(value: str) -> str:
    parsed = urlsplit(value)
    return (parsed.hostname or "").casefold().rstrip(".")


def _item_seed(prepared: BatchInput, canonical_url: str, canonical_link: str | None) -> str:
    raw_sha = prepared.content_sha256 or _sha256(prepared.raw_content)
    extracted_sha = _sha256(prepared.extracted_text.encode("utf-8"))
    title = normalize_similarity_text(prepared.title, "")
    return ":".join(
        (
            "w4-item",
            prepared.source_id,
            canonical_url,
            raw_sha,
            extracted_sha,
            prepared.locator,
            prepared.published_at,
            title,
            canonical_link or "",
            prepared.attribution_source_id or "",
            prepared.result_class.value,
            prepared.error_code or "",
        )
    )


class BatchProcessor:
    """Persist and process a deterministic W4 batch in one workspace authority."""

    def __init__(
        self,
        workspace_path: Path,
        *,
        clock: Clock | None = None,
        random_source: RandomSource | None = None,
        triage_dispatcher: DownstreamTriageDispatcher | None = None,
        near_duplicate_threshold: float = DEFAULT_NEAR_DUPLICATE_THRESHOLD,
        ngram_size: int = DEFAULT_NGRAM_SIZE,
        failpoint: Failpoint | None = None,
    ) -> None:
        if not 0.0 <= near_duplicate_threshold <= 1.0:
            raise ValueError("near_duplicate_threshold must be between 0 and 1")
        if ngram_size < 1:
            raise ValueError("ngram_size must be positive")
        self.workspace_path = workspace_path
        self.clock = clock or SystemClock()
        self.random_source = random_source or SystemRandomSource()
        self.triage_dispatcher = triage_dispatcher
        self.near_duplicate_threshold = near_duplicate_threshold
        self.ngram_size = ngram_size
        self.dedup_policy = DedupPolicy(
            policy_version=DEDUP_POLICY_VERSION,
            algorithm_version=DEDUP_ALGORITHM_VERSION,
            threshold=near_duplicate_threshold,
            ngram_size=ngram_size,
            score_composition=DEDUP_SCORE_COMPOSITION,
            normalization_version=DEDUP_NORMALIZATION_VERSION,
        )
        self._dedup_policy_digest = self.dedup_policy.compute_hash()
        self.failpoint = failpoint
        self._workspace_mode = load_workspace_config(workspace_path).mode
        schema_engine = create_sqlite_engine(workspace_path / "state.sqlite3")
        try:
            current = get_current_revision(engine=schema_engine)
            head = get_head_revision()
        finally:
            schema_engine.dispose()
        if current != head:
            raise BatchProcessingError(
                f"workspace schema must be at head before W4 processing: {current!r} != {head!r}"
            )

    def process_batch(
        self,
        batch_id: str,
        window_id: str,
        items: Sequence[BatchInput],
        *,
        quotas: BatchQuota | None = None,
    ) -> BatchProcessResult:
        """Process inputs idempotently, preserving every durable intermediate."""
        validated = [BatchInput.model_validate(item) for item in items]
        prepared = self._prepare_inputs(batch_id, validated)
        engine = create_sqlite_engine(self.workspace_path / "state.sqlite3")
        session_factory = get_session_factory(engine)
        new_artifact_hashes: set[str] = set()

        try:
            with workspace_lock(self.workspace_path, timeout=BATCH_WORKSPACE_LOCK_TIMEOUT_SECONDS):
                with session_factory() as session:
                    self._begin_write(session)
                    try:
                        self._assert_workspace(session)
                        run = self._ensure_batch(session, batch_id, window_id, quotas)
                        plans = self._persist_input_rows(
                            session, run, prepared, new_artifact_hashes
                        )
                        session.flush()
                        self._fail("after_items")
                        current_rows = self._current_batch_rows(session, batch_id)
                        self._persist_candidates(session, batch_id, current_rows)
                        session.flush()
                        self._persist_provenance(session, batch_id, current_rows, prepared)
                        self._persist_triage(session, run, batch_id, current_rows, prepared)
                        session.flush()
                        self._recalculate_batch(session, run, batch_id)
                        self._fail("before_commit")
                        session.commit()
                    except IntegrityError as exc:
                        self._rollback_with_artifact_cleanup(session, new_artifact_hashes)
                        raise AutomationConflictError(
                            f"W4 persistence constraint failed: {exc.orig}"
                        ) from exc
                    except OperationalError as exc:
                        self._rollback_with_artifact_cleanup(session, new_artifact_hashes)
                        raise BatchProcessingError(
                            f"W4 persistence operation failed: {exc.orig}"
                        ) from exc
                    except BaseException:
                        self._rollback_with_artifact_cleanup(session, new_artifact_hashes)
                        raise

            if self.triage_dispatcher is not None:
                self._dispatch_pending(session_factory, batch_id)

            return self._read_result(session_factory, batch_id, plans)
        finally:
            engine.dispose()

    def reconcile_pending_dispatches(self, batch_id: str) -> BatchProcessResult:
        """Reconcile downstream handoffs whose acknowledgement was lost.

        Reconciliation is intentionally a separate production entry point. It
        first consults the persisted stable handoff identity through the same
        dispatcher used by normal processing; it never turns an unknown
        acknowledgement back into an unguarded first dispatch.
        """
        if self.triage_dispatcher is None:
            raise BatchProcessingError("reconciliation requires a triage dispatcher")
        engine = create_sqlite_engine(self.workspace_path / "state.sqlite3")
        session_factory = get_session_factory(engine)
        try:
            self._reconcile_pending(session_factory, batch_id)
            return self._read_result(session_factory, batch_id, {})
        finally:
            engine.dispose()

    def get_batch(self, batch_id: str) -> BatchProcessResult:
        """Read one already persisted batch without mutating it."""
        engine = create_sqlite_engine(self.workspace_path / "state.sqlite3")
        session_factory = get_session_factory(engine)
        try:
            return self._read_result(session_factory, batch_id, {})
        finally:
            engine.dispose()

    def _prepare_inputs(self, batch_id: str, inputs: Sequence[BatchInput]) -> list[_PreparedInput]:
        prepared: list[_PreparedInput] = []
        for item in inputs:
            canonical_url = _canonical_batch_url(item.url)
            canonical_link = (
                _canonical_batch_url(item.canonical_link)
                if item.canonical_link is not None
                else None
            )
            item_id = IdFactory.make_id(
                self._workspace_mode,
                seed=_item_seed(item, canonical_url, canonical_link) + f":batch={batch_id}",
            )
            prepared.append(
                _PreparedInput(
                    item=item,
                    canonical_url=canonical_url,
                    canonical_link=canonical_link,
                    raw_sha256=item.content_sha256 or _sha256(item.raw_content),
                    extracted_sha256=_sha256(item.extracted_text.encode("utf-8")),
                    item_id=item_id,
                )
            )
        prepared.sort(
            key=lambda value: (
                value.item.source_id,
                value.canonical_url,
                value.item.url,
                value.item.publisher,
                value.item.source_type,
                value.raw_sha256,
                value.extracted_sha256,
                value.item.locator,
                value.item.published_at,
                value.item.available_at or "",
                normalize_similarity_text(value.item.title, ""),
                value.canonical_link or "",
                value.item.attribution_source_id or "",
                value.item.result_class.value,
                value.item.error_code or "",
                value.item.active_seconds,
            )
        )
        unique: list[_PreparedInput] = []
        seen: set[str] = set()
        for value in prepared:
            if value.item_id not in seen:
                unique.append(value)
                seen.add(value.item_id)
        return unique

    @staticmethod
    def _begin_write(session: Session) -> None:
        session.connection(execution_options={"irh_immediate_transaction": True})

    def _assert_workspace(self, session: Session) -> None:
        workspace_id = load_workspace_config(self.workspace_path).workspace_id
        if session.get(WorkspaceMetaModel, workspace_id) is None:
            raise BatchProcessingError(f"workspace metadata for '{workspace_id}' is missing")

    def _assert_workspace_dedup_policy(self, session: Session) -> None:
        """Keep the persistent cross-batch candidate graph on one policy digest."""
        existing = session.scalars(
            select(BatchRunModel)
            .where(BatchRunModel.dedup_policy_digest != self._dedup_policy_digest)
            .order_by(BatchRunModel.batch_id)
        ).first()
        if existing is not None:
            raise AutomationConflictError(
                "workspace deduplication policy is already bound to "
                f"batch '{existing.batch_id}' with digest '{existing.dedup_policy_digest}'"
            )

    def _ensure_batch(
        self,
        session: Session,
        batch_id: str,
        window_id: str,
        quotas: BatchQuota | None,
    ) -> BatchRunModel:
        requested = quotas or BatchQuota()
        self._assert_workspace_dedup_policy(session)
        row = session.get(BatchRunModel, batch_id)
        if row is None:
            window = session.get(ScheduledWindowModel, window_id)
            if window is None:
                raise AutomationNotFoundError(f"Scheduled window '{window_id}' does not exist")
            other = session.scalars(
                select(BatchRunModel).where(BatchRunModel.window_id == window_id)
            ).first()
            if other is not None and other.batch_id != batch_id:
                raise AutomationConflictError(
                    f"scheduled window '{window_id}' already owns batch '{other.batch_id}'"
                )
            row = BatchRunModel(
                batch_id=batch_id,
                window_id=window_id,
                status=BatchStatus.EMPTY.value,
                max_url_count=requested.max_url_count,
                max_total_bytes=requested.max_total_bytes,
                max_active_seconds=requested.max_active_seconds,
                max_downstream_research_count=requested.max_downstream_research_count,
                dedup_policy_version=self.dedup_policy.policy_version,
                dedup_algorithm_version=self.dedup_policy.algorithm_version,
                dedup_threshold=self.dedup_policy.threshold,
                dedup_ngram_size=self.dedup_policy.ngram_size,
                dedup_score_composition=self.dedup_policy.score_composition,
                dedup_normalization_version=self.dedup_policy.normalization_version,
                dedup_policy_digest=self._dedup_policy_digest,
                created_at=_clock_iso(self.clock),
                updated_at=_clock_iso(self.clock),
            )
            session.add(row)
            session.flush()
        elif row.window_id != window_id:
            raise AutomationConflictError(
                f"batch '{batch_id}' already belongs to window '{row.window_id}'"
            )
        elif (
            row.dedup_policy_version != self.dedup_policy.policy_version
            or row.dedup_algorithm_version != self.dedup_policy.algorithm_version
            or row.dedup_threshold != self.dedup_policy.threshold
            or row.dedup_ngram_size != self.dedup_policy.ngram_size
            or row.dedup_score_composition != self.dedup_policy.score_composition
            or row.dedup_normalization_version != self.dedup_policy.normalization_version
            or row.dedup_policy_digest != self._dedup_policy_digest
        ):
            raise AutomationConflictError("batch deduplication policy cannot change after creation")
        elif quotas is not None and (
            row.max_url_count != requested.max_url_count
            or row.max_total_bytes != requested.max_total_bytes
            or row.max_active_seconds != requested.max_active_seconds
            or row.max_downstream_research_count != requested.max_downstream_research_count
        ):
            raise AutomationConflictError("batch quota payload cannot change after creation")
        return row

    def _ensure_source(self, session: Session, item: BatchInput, canonical_url: str) -> SourceModel:
        source = session.get(SourceModel, item.source_id)
        if source is None:
            identity_key = f"w4:{item.source_id}"
            collision = session.scalars(
                select(SourceModel).where(SourceModel.identity_key == identity_key)
            ).first()
            if collision is not None and collision.source_id != item.source_id:
                raise AutomationConflictError(
                    f"W4 source identity '{identity_key}' is already used by '{collision.source_id}'"
                )
            source = SourceModel(
                source_id=item.source_id,
                canonical_locator=canonical_url,
                publisher=item.publisher,
                source_type=item.source_type,
                identity_key=identity_key,
            )
            session.add(source)
            session.flush()
        elif source.publisher != item.publisher or source.source_type != item.source_type:
            raise AutomationConflictError(
                f"source '{item.source_id}' metadata differs from the existing source"
            )
        return source

    @staticmethod
    def _register_artifact(session: Session, record: ArtifactRecord) -> None:
        existing = session.get(ArtifactModel, record.sha256)
        if existing is None:
            session.add(
                ArtifactModel(
                    sha256=record.sha256,
                    relative_path=record.relative_path,
                    byte_size=record.byte_size,
                    media_type=record.media_type,
                    synthetic=record.synthetic,
                    created_at=record.created_at,
                )
            )
            session.flush()
        elif (
            existing.relative_path != record.relative_path or existing.byte_size != record.byte_size
        ):
            raise AutomationConflictError(
                f"artifact '{record.sha256}' is already registered with different metadata"
            )

    def _persist_input_rows(
        self,
        session: Session,
        run: BatchRunModel,
        prepared: Sequence[_PreparedInput],
        new_artifact_hashes: set[str],
    ) -> dict[str, _ItemPlan]:
        existing_ids = set(
            session.scalars(
                select(BatchItemModel.item_id).where(BatchItemModel.batch_id == run.batch_id)
            ).all()
        )
        usage = self._usage_for_batch(session, run.batch_id)
        plans: dict[str, _ItemPlan] = {}
        store = ArtifactStore(self.workspace_path)
        for value in prepared:
            if value.item_id in existing_ids:
                plans[value.item_id] = _ItemPlan(
                    value, self._trace_for_existing(session, value.item_id), False
                )
                continue
            item = value.item
            source = self._ensure_source(session, item, value.canonical_url)
            trace = ["canonical_url", "http_cache_identity", "raw_sha256", "extracted_sha256"]
            quota_reason = self._quota_reason(run, usage, item)
            if quota_reason is not None:
                row = BatchItemModel(
                    item_id=value.item_id,
                    batch_id=run.batch_id,
                    source_id=source.source_id,
                    url=item.url,
                    canonical_url=value.canonical_url,
                    http_cache_identity=value.canonical_url,
                    title=item.title,
                    locator=item.locator,
                    raw_sha256=value.raw_sha256,
                    extracted_sha256=value.extracted_sha256,
                    state=BatchItemState.DEFERRED.value,
                    result_class=item.result_class.value,
                    byte_size=0,
                    active_seconds=0,
                    deferred_reason=quota_reason,
                    error_code=item.error_code,
                    created_at=_clock_iso(self.clock),
                    updated_at=_clock_iso(self.clock),
                )
                session.add(row)
                session.flush()
                plans[value.item_id] = _ItemPlan(value, tuple(trace), True)
                self._fail("after_item")
                continue

            if item.retention_policy == "metadata_hash_only":
                row = self._new_item_row(
                    value,
                    run.batch_id,
                    source.source_id,
                    state=BatchItemState.PROCESSED,
                    byte_size=0,
                )
                session.add(row)
                session.flush()
                self._consume_usage(usage, item, 0)
                plans[value.item_id] = _ItemPlan(
                    value,
                    tuple(trace + ["metadata_only_retention"]),
                    True,
                )
                self._fail("after_item")
                continue

            if item.result_class is FetchResultClass.NO_CHANGE:
                row = self._new_item_row(
                    value,
                    run.batch_id,
                    source.source_id,
                    state=BatchItemState.NO_CHANGE,
                    byte_size=0,
                )
                session.add(row)
                session.flush()
                self._consume_usage(usage, item, 0)
                plans[value.item_id] = _ItemPlan(value, tuple(trace), True)
                self._fail("after_item")
                continue

            if item.result_class is not FetchResultClass.SUCCESS:
                state = (
                    BatchItemState.PARTIAL
                    if item.result_class is FetchResultClass.UNKNOWN_ACCEPTANCE
                    else BatchItemState.FAILED
                )
                row = self._new_item_row(
                    value,
                    run.batch_id,
                    source.source_id,
                    state=state,
                    byte_size=0,
                    error_code=item.error_code or f"result_{item.result_class.value}",
                )
                session.add(row)
                session.flush()
                self._consume_usage(usage, item, 0)
                plans[value.item_id] = _ItemPlan(value, tuple(trace), True)
                self._fail("after_item")
                continue

            raw_record, raw_created = store.store_with_created(
                item.raw_content,
                media_type="application/octet-stream",
                synthetic=self._workspace_mode.value == "fixture",
                clock=self.clock,
            )
            if raw_created:
                new_artifact_hashes.add(raw_record.sha256)
            self._register_artifact(session, raw_record)
            extracted_bytes = item.extracted_text.encode("utf-8")
            if value.raw_sha256 == value.extracted_sha256:
                extracted_record = raw_record
            else:
                extracted_record, extracted_created = store.store_with_created(
                    extracted_bytes,
                    media_type="text/plain",
                    synthetic=self._workspace_mode.value == "fixture",
                    clock=self.clock,
                )
                if extracted_created:
                    new_artifact_hashes.add(extracted_record.sha256)
                self._register_artifact(session, extracted_record)
            snapshot_id, observation_id = self._persist_snapshot_and_observation(
                session,
                source.source_id,
                value,
                raw_record,
                extracted_record,
                item,
            )
            row = self._new_item_row(
                value,
                run.batch_id,
                source.source_id,
                state=BatchItemState.PROCESSED,
                byte_size=len(item.raw_content),
                raw_artifact_hash=raw_record.sha256,
                extracted_artifact_hash=extracted_record.sha256,
                snapshot_id=snapshot_id,
                observation_id=observation_id,
            )
            session.add(row)
            session.flush()
            self._consume_usage(usage, item, len(item.raw_content))
            trace.extend(("near_duplicate_candidate", "provenance_group", "triage"))
            plans[value.item_id] = _ItemPlan(value, tuple(trace), True)
            self._fail("after_item")
        return plans

    def _new_item_row(
        self,
        value: _PreparedInput,
        batch_id: str,
        source_id: str,
        *,
        state: BatchItemState,
        byte_size: int,
        error_code: str | None = None,
        raw_artifact_hash: str | None = None,
        extracted_artifact_hash: str | None = None,
        snapshot_id: str | None = None,
        observation_id: str | None = None,
    ) -> BatchItemModel:
        timestamp = _clock_iso(self.clock)
        return BatchItemModel(
            item_id=value.item_id,
            batch_id=batch_id,
            source_id=source_id,
            url=value.item.url,
            canonical_url=value.canonical_url,
            http_cache_identity=value.canonical_url,
            title=value.item.title,
            locator=value.item.locator,
            raw_sha256=value.raw_sha256,
            extracted_sha256=value.extracted_sha256,
            raw_artifact_hash=raw_artifact_hash,
            extracted_artifact_hash=extracted_artifact_hash,
            snapshot_id=snapshot_id,
            observation_id=observation_id,
            state=state.value,
            result_class=value.item.result_class.value,
            byte_size=byte_size,
            active_seconds=value.item.active_seconds,
            dedup_representative=state is BatchItemState.PROCESSED,
            error_code=error_code,
            created_at=timestamp,
            updated_at=timestamp,
        )

    def _persist_snapshot_and_observation(
        self,
        session: Session,
        source_id: str,
        value: _PreparedInput,
        raw_record: ArtifactRecord,
        extracted_record: ArtifactRecord,
        item: BatchInput,
    ) -> tuple[str, str]:
        snapshot_id = IdFactory.make_id(
            self._workspace_mode,
            seed=f"w4-snapshot:{source_id}:{raw_record.sha256}:{item.published_at}",
        )
        snapshot = session.get(SourceSnapshotModel, snapshot_id)
        if snapshot is None:
            snapshot = SourceSnapshotModel(
                snapshot_id=snapshot_id,
                source_id=source_id,
                raw_hash=raw_record.sha256,
                normalized_hash=extracted_record.sha256,
                published_at=item.published_at,
                event_time=None,
                data_period=None,
                acquired_at=_clock_iso(self.clock),
                available_at=item.available_at,
                provenance="w4_batch",
                synthetic=self._workspace_mode.value == "fixture",
            )
            session.add(snapshot)
            session.flush()
        elif (
            snapshot.source_id != source_id
            or snapshot.raw_hash != raw_record.sha256
            or snapshot.normalized_hash != extracted_record.sha256
            or snapshot.published_at != item.published_at
        ):
            raise AutomationConflictError(f"snapshot '{snapshot_id}' has incompatible content")

        identity = f"{snapshot_id}:{item.locator}:{extracted_record.sha256}"
        observation = session.scalars(
            select(ObservationModel).where(ObservationModel.identity_key == identity)
        ).first()
        if observation is None:
            observation_id = IdFactory.make_id(
                self._workspace_mode, seed=f"w4-observation:{identity}"
            )
            observation = ObservationModel(
                observation_id=observation_id,
                snapshot_id=snapshot_id,
                locator=item.locator,
                text_hash=extracted_record.sha256,
                candidate_event_key=None,
                created_at=_clock_iso(self.clock),
                identity_key=identity,
            )
            session.add(observation)
            session.flush()
        else:
            observation_id = observation.observation_id
        return snapshot_id, observation_id

    def _rollback_with_artifact_cleanup(
        self, session: Session, new_artifact_hashes: set[str]
    ) -> None:
        """Roll back SQLite work and remove only unregistered files from this attempt."""
        session.rollback()
        if not new_artifact_hashes:
            return
        store = ArtifactStore(self.workspace_path)
        check_engine = create_sqlite_engine(self.workspace_path / "state.sqlite3")
        check_factory = get_session_factory(check_engine)
        try:
            with check_factory() as check_session:
                registered: set[str] = set()
                reference_columns = (
                    (SourceSnapshotModel, SourceSnapshotModel.raw_hash),
                    (SourceSnapshotModel, SourceSnapshotModel.normalized_hash),
                    (BatchItemModel, BatchItemModel.raw_artifact_hash),
                    (BatchItemModel, BatchItemModel.extracted_artifact_hash),
                    (FetchAttemptModel, FetchAttemptModel.artifact_hash),
                    (RunRecordModel, RunRecordModel.artifact_hash),
                    (ReportBuildModel, ReportBuildModel.artifact_hash),
                    (SourceRobotsModel, SourceRobotsModel.artifact_hash),
                )
                for digest in new_artifact_hashes:
                    if (
                        check_session.scalar(
                            select(ArtifactModel.sha256).where(ArtifactModel.sha256 == digest)
                        )
                        is not None
                    ):
                        registered.add(digest)
                        continue
                    if any(
                        check_session.scalar(select(model).where(column == digest).limit(1))
                        is not None
                        for model, column in reference_columns
                    ):
                        registered.add(digest)
            cleanup_errors: list[str] = []
            for digest in sorted(new_artifact_hashes - registered):
                path = store.get_path(digest)
                if path is None:
                    continue
                try:
                    path.unlink()
                except OSError as exc:
                    cleanup_errors.append(f"{digest}: {exc}")
            if cleanup_errors:
                raise BatchProcessingError(
                    "W4 transaction rolled back but orphan artifact cleanup failed: "
                    + "; ".join(cleanup_errors)
                )
        finally:
            check_engine.dispose()

    def _persist_candidates(
        self,
        session: Session,
        batch_id: str,
        current_rows: Sequence[BatchItemModel],
    ) -> None:
        del batch_id
        current_ids = {row.item_id for row in current_rows}
        comparable = sorted(
            (
                row
                for row in session.scalars(select(BatchItemModel)).all()
                if row.raw_sha256 is not None
                and row.extracted_sha256 is not None
                and row.extracted_artifact_hash is not None
                and row.state
                in {
                    BatchItemState.PROCESSED.value,
                    BatchItemState.EXACT_DUPLICATE.value,
                    BatchItemState.DEFERRED.value,
                }
            ),
            key=lambda row: row.item_id,
        )
        texts = {row.item_id: self._row_text(row) for row in comparable}
        edges: dict[tuple[str, str], tuple[DedupRelation, float]] = {}
        for left, right in combinations(comparable, 2):
            pair = (left.item_id, right.item_id)
            if (
                left.raw_sha256 == right.raw_sha256
                and left.extracted_sha256 == right.extracted_sha256
            ):
                edges[pair] = (DedupRelation.EXACT_DUPLICATE, 1.0)
                continue
            score = near_duplicate_score(
                *texts[left.item_id], *texts[right.item_id], ngram_size=self.ngram_size
            )
            if score >= self.near_duplicate_threshold:
                edges[pair] = (DedupRelation.NEAR_DUPLICATE, score)

        existing_rows = list(session.scalars(select(DedupCandidateModel)).all())
        existing_by_key: dict[tuple[str, str, str, str], DedupCandidateModel] = {}
        for existing_row in existing_rows:
            left_id, right_id = sorted((existing_row.batch_item_id, existing_row.matched_item_id))
            if left_id == right_id:
                raise AutomationConflictError("dedup candidate cannot reference itself")
            if (existing_row.batch_item_id, existing_row.matched_item_id) != (
                left_id,
                right_id,
            ):
                existing_row.batch_item_id = left_id
                existing_row.matched_item_id = right_id
            key = (left_id, right_id, existing_row.relation, existing_row.algorithm_version)
            if (
                key in existing_by_key
                and existing_by_key[key].candidate_id != existing_row.candidate_id
            ):
                raise AutomationConflictError("dedup candidate identity is duplicated")
            existing_by_key[key] = existing_row

        # Build the graph from every durable edge, not only the current batch.
        # This makes group IDs a function of the persistent connected component.
        graph_edges = {
            (
                min(row.batch_item_id, row.matched_item_id),
                max(row.batch_item_id, row.matched_item_id),
            )
            for row in existing_rows
        }
        graph_edges.update(edges)
        adjacency: dict[str, set[str]] = defaultdict(set)
        for left_id, right_id in graph_edges:
            adjacency[left_id].add(right_id)
            adjacency[right_id].add(left_id)
        groups: dict[str, str] = {}
        for node in sorted(adjacency):
            if node in groups:
                continue
            component: set[str] = set()
            stack = [node]
            while stack:
                current = stack.pop()
                if current in component:
                    continue
                component.add(current)
                stack.extend(sorted(adjacency[current] - component, reverse=True))
            group_id = IdFactory.make_id(
                self._workspace_mode,
                seed=(
                    f"w4-candidate-group:{NEAR_DUPLICATE_ALGORITHM_VERSION}:"
                    f"{','.join(sorted(component))}"
                ),
            )
            for member in component:
                groups[member] = group_id

        for existing_row in existing_rows:
            candidate_group_id = groups.get(existing_row.batch_item_id)
            if candidate_group_id is None:
                raise BatchProcessingError("candidate group missing for a persisted edge")
            if existing_row.candidate_group_id != candidate_group_id:
                existing_row.candidate_group_id = candidate_group_id

        for pair, (relation, score) in sorted(edges.items()):
            left_id, right_id = pair
            key = (left_id, right_id, relation.value, NEAR_DUPLICATE_ALGORITHM_VERSION)
            candidate_row: DedupCandidateModel | None = existing_by_key.get(key)
            other_relation = next(
                (
                    row
                    for (
                        candidate_left,
                        candidate_right,
                        candidate_relation,
                        algorithm,
                    ), row in existing_by_key.items()
                    if (candidate_left, candidate_right, algorithm)
                    == (left_id, right_id, NEAR_DUPLICATE_ALGORITHM_VERSION)
                    and candidate_relation != relation.value
                ),
                None,
            )
            if other_relation is not None:
                raise AutomationConflictError(
                    "dedup candidate relation changed for an immutable content pair"
                )
            candidate_group_id = groups.get(left_id)
            if candidate_group_id is None:
                raise BatchProcessingError("candidate group missing for a new edge")
            if candidate_row is not None:
                if (
                    candidate_row.score != score
                    or candidate_row.threshold != self.near_duplicate_threshold
                    or candidate_row.algorithm_version != self.dedup_policy.algorithm_version
                ):
                    raise AutomationConflictError("dedup candidate is not idempotent")
                candidate_row.candidate_group_id = candidate_group_id
                continue
            candidate_id = IdFactory.make_id(
                self._workspace_mode,
                seed=(
                    f"w4-candidate:{relation.value}:{NEAR_DUPLICATE_ALGORITHM_VERSION}:"
                    f"{left_id}:{right_id}"
                ),
            )
            session.add(
                DedupCandidateModel(
                    candidate_id=candidate_id,
                    batch_item_id=left_id,
                    matched_item_id=right_id,
                    relation=relation.value,
                    score=score,
                    threshold=self.near_duplicate_threshold,
                    algorithm_version=NEAR_DUPLICATE_ALGORITHM_VERSION,
                    candidate_group_id=candidate_group_id,
                    same_fact_asserted=False,
                    same_event_asserted=False,
                    counts_as_independent_source=False,
                    created_at=_clock_iso(self.clock),
                )
            )

        exact_pairs = {
            pair
            for pair, (relation, _score) in edges.items()
            if relation is DedupRelation.EXACT_DUPLICATE
        }
        exact_item_ids = {item_id for pair in exact_pairs for item_id in pair}
        exact_components: dict[tuple[str, str], list[BatchItemModel]] = defaultdict(list)
        for row in comparable:
            if row.item_id in exact_item_ids:
                exact_components[(row.raw_sha256 or "", row.extracted_sha256 or "")].append(row)
        for members in exact_components.values():
            if len(members) < 2:
                continue
            representatives = [row for row in members if row.dedup_representative]
            historical_representatives = [
                row for row in representatives if row.item_id not in current_ids
            ]
            if len(historical_representatives) > 1:
                raise AutomationConflictError(
                    "exact duplicate component has multiple representatives"
                )
            if historical_representatives:
                representative = historical_representatives[0]
            else:
                historical_members = [row for row in members if row.item_id not in current_ids]
                representative = min(
                    historical_members or members,
                    key=self._representative_key,
                )
            for row in members:
                row.dedup_representative = row.item_id == representative.item_id
                row.state = (
                    BatchItemState.PROCESSED.value
                    if row.dedup_representative
                    else BatchItemState.EXACT_DUPLICATE.value
                )

    @staticmethod
    def _representative_key(row: BatchItemModel) -> tuple[str, ...]:
        """Stable tie-breaker independent of input order and current batch ownership."""
        return (
            row.source_id,
            row.canonical_url,
            row.locator,
            row.title,
            row.item_id,
        )

    def _persist_provenance(
        self,
        session: Session,
        batch_id: str,
        current_rows: Sequence[BatchItemModel],
        prepared: dict[str, _PreparedInput] | Sequence[_PreparedInput],
    ) -> None:
        prepared_by_id = (
            prepared if isinstance(prepared, dict) else {value.item_id: value for value in prepared}
        )
        current_ids = {row.item_id for row in current_rows}
        candidate_rows = [
            row
            for row in session.scalars(select(DedupCandidateModel)).all()
            if row.batch_item_id in current_ids or row.matched_item_id in current_ids
        ]
        all_items = {row.item_id: row for row in session.scalars(select(BatchItemModel)).all()}
        for row in current_rows:
            if row.observation_id is None:
                continue
            existing = session.scalars(
                select(ProvenanceGroupModel).where(
                    ProvenanceGroupModel.batch_item_id == row.item_id
                )
            ).first()
            value = prepared_by_id.get(row.item_id)
            canonical_link = (
                value.canonical_link
                if value is not None
                else existing.canonical_link
                if existing
                else None
            )
            attribution_source_id = (
                value.item.attribution_source_id
                if value is not None
                else existing.attribution_source_id
                if existing
                else None
            )
            related_source_id: str | None = attribution_source_id
            relation = ProvenanceRelation.NONE
            rationale = "No exact or near candidate or explicit attribution was supplied"
            related_candidates = [
                candidate
                for candidate in candidate_rows
                if candidate.batch_item_id == row.item_id
                or candidate.matched_item_id == row.item_id
            ]
            related_candidates.sort(
                key=lambda candidate: (candidate.relation, candidate.candidate_id)
            )
            same_url_updates = sorted(
                (
                    other
                    for other in all_items.values()
                    if other.item_id != row.item_id
                    and other.observation_id is not None
                    and other.raw_sha256 is not None
                    and other.extracted_sha256 is not None
                    and other.http_cache_identity == row.http_cache_identity
                    and (
                        other.raw_sha256 != row.raw_sha256
                        or other.extracted_sha256 != row.extracted_sha256
                    )
                ),
                key=lambda other: other.item_id,
            )
            if canonical_link is not None or attribution_source_id is not None:
                relation = ProvenanceRelation.EXPLICIT_ATTRIBUTION
                rationale = "Input supplied an explicit canonical link or attribution source"
            elif same_url_updates:
                other = same_url_updates[0]
                related_source_id = other.source_id
                relation = ProvenanceRelation.SAME_SITE_UPDATE
                rationale = (
                    f"Canonical HTTP cache identity has new content since item '{other.item_id}'"
                )
            elif related_candidates:
                candidate = next(
                    (
                        candidate
                        for candidate in related_candidates
                        if candidate.relation == DedupRelation.EXACT_DUPLICATE.value
                    ),
                    related_candidates[0],
                )
                other_id = (
                    candidate.matched_item_id
                    if candidate.batch_item_id == row.item_id
                    else candidate.batch_item_id
                )
                candidate_other = all_items.get(other_id)
                if candidate_other is not None:
                    related_source_id = candidate_other.source_id
                    same_host = _host(row.canonical_url) == _host(candidate_other.canonical_url)
                    if same_host:
                        relation = ProvenanceRelation.SAME_SITE_UPDATE
                        rationale = f"Candidate is on the same host as item '{other_id}'"
                    elif candidate.relation == DedupRelation.EXACT_DUPLICATE.value:
                        relation = ProvenanceRelation.CROSS_SITE_REPOST
                        rationale = (
                            f"Exact content candidate is on another host from item '{other_id}'"
                        )
                    else:
                        relation = ProvenanceRelation.POSSIBLE_SYNDICATION
                        rationale = (
                            f"Near content candidate is on another host from item '{other_id}'"
                        )
            group_id = IdFactory.make_id(
                self._workspace_mode,
                seed=(
                    f"w4-provenance:{row.item_id}:{relation.value}:"
                    f"{related_source_id or ''}:{canonical_link or ''}:{attribution_source_id or ''}"
                ),
            )
            if existing is None:
                session.add(
                    ProvenanceGroupModel(
                        group_id=group_id,
                        batch_item_id=row.item_id,
                        source_id=row.source_id,
                        relation=relation.value,
                        related_source_id=related_source_id,
                        canonical_url=row.canonical_url,
                        canonical_link=canonical_link,
                        attribution_source_id=attribution_source_id,
                        rationale=rationale,
                        algorithm_version=TRIAGE_RULE_VERSION,
                        created_at=_clock_iso(self.clock),
                    )
                )
            elif (
                existing.group_id != group_id
                or existing.relation != relation.value
                or existing.related_source_id != related_source_id
                or existing.canonical_link != canonical_link
                or existing.attribution_source_id != attribution_source_id
                or existing.rationale != rationale
            ):
                existing.group_id = group_id
                existing.relation = relation.value
                existing.related_source_id = related_source_id
                existing.canonical_link = canonical_link
                existing.attribution_source_id = attribution_source_id
                existing.rationale = rationale

    def _persist_triage(
        self,
        session: Session,
        run: BatchRunModel,
        batch_id: str,
        current_rows: Sequence[BatchItemModel],
        prepared: dict[str, _PreparedInput] | Sequence[_PreparedInput],
    ) -> None:
        prepared_by_id = (
            prepared if isinstance(prepared, dict) else {value.item_id: value for value in prepared}
        )
        for row in current_rows:
            if row.state == BatchItemState.EXACT_DUPLICATE.value and not row.dedup_representative:
                # The durable representative owns the one downstream decision for
                # an exact-content component.  Keep this item's artifacts and
                # provenance, but never retriage or redispatch it.
                continue
            if row.observation_id is None or row.extracted_artifact_hash is None:
                continue
            prior_versions = session.scalars(
                select(TriageDecisionModel).where(TriageDecisionModel.batch_item_id == row.item_id)
            ).all()
            if any(decision.rule_version != TRIAGE_RULE_VERSION for decision in prior_versions):
                raise AutomationConflictError(
                    f"triage rule version drift detected for item '{row.item_id}'"
                )
            if any(decision.rule_version == TRIAGE_RULE_VERSION for decision in prior_versions):
                continue
            value = prepared_by_id.get(row.item_id)
            text = (
                value.item.extracted_text
                if value is not None
                else ArtifactStore(self.workspace_path)
                .retrieve(row.extracted_artifact_hash)
                .decode("utf-8")
            )
            try:
                domain_pack: DomainPack | None = load_workspace_domain_pack(self.workspace_path)
            except DomainPackError:
                domain_pack = None
            decision = evaluate_batch_triage(
                row.observation_id, row.extracted_sha256 or "", text, pack=domain_pack
            )
            decision_id = IdFactory.make_id(
                self._workspace_mode,
                seed=f"w4-triage:{row.item_id}:{TRIAGE_RULE_VERSION}:{decision.input_digest}",
            )
            dispatch_key = f"w4-dispatch:{row.item_id}:{TRIAGE_RULE_VERSION}"
            action = decision.action
            dispatch_state = (
                TriageDispatchState.AUTO_TERMINAL
                if action in {TriageAction.IGNORE, TriageAction.RECORD, TriageAction.DEFER}
                else TriageDispatchState.PENDING_DOWNSTREAM
            )
            reason = decision.reason
            if (
                action is TriageAction.RESEARCH
                and run.downstream_research_count >= run.max_downstream_research_count
            ):
                action = TriageAction.DEFER
                dispatch_state = TriageDispatchState.AUTO_TERMINAL
                reason = "Downstream research quota is exhausted; item is durably deferred"
                row.state = BatchItemState.DEFERRED.value
                row.deferred_reason = "downstream_research_quota"
            elif decision.action is TriageAction.RESEARCH:
                run.downstream_research_count += 1
            triage = TriageDecisionModel(
                decision_id=decision_id,
                batch_item_id=row.item_id,
                observation_id=row.observation_id,
                action=action.value,
                rule_id=(
                    "W4-QUOTA-RESEARCH-01"
                    if action is TriageAction.DEFER
                    and decision.action is TriageAction.RESEARCH
                    and reason.startswith("Downstream")
                    else decision.rule_id
                ),
                rule_version=TRIAGE_RULE_VERSION,
                input_digest=decision.input_digest,
                reason=reason,
                dispatch_state=dispatch_state.value,
                dispatch_key=dispatch_key,
                downstream_run_id=None,
                created_at=_clock_iso(self.clock),
            )
            session.add(triage)

    def _row_text(self, row: BatchItemModel) -> tuple[str, str]:
        if row.extracted_artifact_hash is None:
            return row.title, ""
        return row.title, ArtifactStore(self.workspace_path).retrieve(
            row.extracted_artifact_hash
        ).decode("utf-8")

    @staticmethod
    def _quota_reason(run: BatchRunModel, usage: dict[str, int], item: BatchInput) -> str | None:
        if usage["url_count"] >= run.max_url_count:
            return "url_count_quota"
        if (
            item.result_class is FetchResultClass.SUCCESS
            and usage["total_bytes"] + len(item.raw_content) > run.max_total_bytes
        ):
            return "total_bytes_quota"
        if usage["active_seconds"] + item.active_seconds > run.max_active_seconds:
            return "active_time_quota"
        return None

    @staticmethod
    def _consume_usage(usage: dict[str, int], item: BatchInput, byte_size: int) -> None:
        usage["url_count"] += 1
        usage["total_bytes"] += byte_size
        usage["active_seconds"] += item.active_seconds

    @staticmethod
    def _usage_for_batch(session: Session, batch_id: str) -> dict[str, int]:
        rows = session.scalars(
            select(BatchItemModel).where(BatchItemModel.batch_id == batch_id)
        ).all()
        url_count = 0
        total_bytes = 0
        active_seconds = 0
        for row in rows:
            if (
                row.state != BatchItemState.DEFERRED.value
                or row.deferred_reason == "downstream_research_quota"
            ):
                url_count += 1
                total_bytes += row.byte_size
                active_seconds += row.active_seconds
        research_count = session.scalar(
            select(func.count(TriageDecisionModel.decision_id))
            .join(BatchItemModel, TriageDecisionModel.batch_item_id == BatchItemModel.item_id)
            .where(
                BatchItemModel.batch_id == batch_id,
                TriageDecisionModel.action == TriageAction.RESEARCH.value,
            )
        )
        return {
            "url_count": url_count,
            "total_bytes": total_bytes,
            "active_seconds": active_seconds,
            "research_count": int(research_count or 0),
        }

    @staticmethod
    def _current_batch_rows(session: Session, batch_id: str) -> list[BatchItemModel]:
        return list(
            session.scalars(
                select(BatchItemModel)
                .where(BatchItemModel.batch_id == batch_id)
                .order_by(BatchItemModel.item_id)
            ).all()
        )

    def _recalculate_batch(self, session: Session, run: BatchRunModel, batch_id: str) -> None:
        rows = self._current_batch_rows(session, batch_id)
        candidate_count = len(rows)
        exact_count = sum(row.state == BatchItemState.EXACT_DUPLICATE.value for row in rows)
        success_count = sum(row.state == BatchItemState.PROCESSED.value for row in rows)
        failed_count = sum(
            row.state in {BatchItemState.FAILED.value, BatchItemState.PARTIAL.value} for row in rows
        )
        deferred_count = sum(row.state == BatchItemState.DEFERRED.value for row in rows)
        no_change_count = sum(row.state == BatchItemState.NO_CHANGE.value for row in rows)
        current_ids = {row.item_id for row in rows}
        all_candidate_rows = list(session.scalars(select(DedupCandidateModel)).all())
        candidate_rows = [
            row
            for row in all_candidate_rows
            if row.batch_item_id in current_ids or row.matched_item_id in current_ids
        ]
        near_groups = len(
            {
                row.candidate_group_id
                for row in candidate_rows
                if row.relation == DedupRelation.NEAR_DUPLICATE.value
            }
        )
        all_items = {row.item_id: row for row in session.scalars(select(BatchItemModel)).all()}
        members_by_group: dict[str, set[str]] = defaultdict(set)
        for candidate in all_candidate_rows:
            members_by_group[candidate.candidate_group_id].update(
                (candidate.batch_item_id, candidate.matched_item_id)
            )
        independent_sources: set[str] = set()
        represented_current_ids: set[str] = set()
        for candidate in candidate_rows:
            represented_current_ids.update((candidate.batch_item_id, candidate.matched_item_id))
        for _group_id, member_ids in members_by_group.items():
            if not member_ids & represented_current_ids:
                continue
            members = [all_items[item_id] for item_id in member_ids if item_id in all_items]
            if not members:
                continue
            representative = min(members, key=self._representative_key)
            if (
                representative.batch_id == batch_id
                and representative.state == BatchItemState.PROCESSED.value
            ):
                independent_sources.add(representative.source_id)
        for row in rows:
            if row.state != BatchItemState.PROCESSED.value:
                continue
            if row.item_id not in represented_current_ids:
                independent_sources.add(row.source_id)
        usage = self._usage_for_batch(session, batch_id)
        run.url_count = usage["url_count"]
        run.total_bytes = usage["total_bytes"]
        run.active_seconds = usage["active_seconds"]
        run.downstream_research_count = usage["research_count"]
        run.candidate_count = candidate_count
        run.exact_duplicate_count = exact_count
        run.near_duplicate_group_count = near_groups
        run.success_count = success_count
        run.failed_count = failed_count
        run.deferred_count = deferred_count
        run.no_change_count = no_change_count
        run.independent_source_count = len(independent_sources)
        run.status = self._status_for_rows(rows).value
        run.updated_at = _clock_iso(self.clock)
        session.flush()

    @staticmethod
    def _status_for_rows(rows: Sequence[BatchItemModel]) -> BatchStatus:
        if not rows:
            return BatchStatus.EMPTY
        states = {row.state for row in rows}
        if all(
            row.state == BatchItemState.NO_CHANGE.value
            or (row.state == BatchItemState.EXACT_DUPLICATE.value and not row.dedup_representative)
            for row in rows
        ):
            return BatchStatus.NO_CHANGE
        if states == {BatchItemState.FAILED.value} or states == {BatchItemState.PARTIAL.value}:
            return BatchStatus.FAILED
        if any(
            state
            in {
                BatchItemState.FAILED.value,
                BatchItemState.PARTIAL.value,
                BatchItemState.DEFERRED.value,
            }
            for state in states
        ):
            return BatchStatus.PARTIAL
        return BatchStatus.COMPLETED

    def _dispatch_pending(self, session_factory: sessionmaker[Session], batch_id: str) -> None:
        if self.triage_dispatcher is None:
            return

        self._recover_expired_dispatch_claims(session_factory, batch_id)
        with session_factory() as session:
            pending_ids = list(
                session.scalars(
                    select(TriageDecisionModel.decision_id)
                    .join(
                        BatchItemModel,
                        TriageDecisionModel.batch_item_id == BatchItemModel.item_id,
                    )
                    .where(
                        TriageDecisionModel.dispatch_state
                        == TriageDispatchState.PENDING_DOWNSTREAM.value,
                        BatchItemModel.batch_id == batch_id,
                    )
                ).all()
            )
        for decision_id in pending_ids:
            # This hook is deliberately before the durable claim.  It lets a
            # two-worker test prove that both workers reached the same
            # dispatch boundary without allowing either worker to bypass the
            # claim protocol.
            self._fail("before_dispatch_claim")
            claim = self._claim_dispatch(session_factory, decision_id, batch_id)
            if claim is None:
                continue
            record = claim.triage
            try:
                self._fail("before_dispatch_call")
            except BaseException:
                # No downstream call has happened.  Release the claim so a
                # retry can safely make the first attempt.
                self._update_dispatch_state(
                    session_factory,
                    decision_id,
                    TriageDispatchState.PENDING_DOWNSTREAM.value,
                    None,
                    "",
                    expected_claim_token=claim.token,
                )
                raise

            try:
                downstream_id = self.triage_dispatcher.dispatch(self.workspace_path, record)
                if not downstream_id or not downstream_id.strip():
                    raise DownstreamDispatchRejected("dispatcher returned an empty run ID")
            except DownstreamDispatchRejected as exc:
                self._update_dispatch_state(
                    session_factory,
                    decision_id,
                    TriageDispatchState.REJECTED.value,
                    None,
                    f"; downstream dispatch rejected: {exc}",
                    expected_claim_token=claim.token,
                )
                continue
            except DownstreamDispatchUnknown as exc:
                self._update_dispatch_state(
                    session_factory,
                    decision_id,
                    TriageDispatchState.PENDING_RECONCILIATION.value,
                    exc.downstream_run_id,
                    f"; downstream dispatch acknowledgement is unknown: {exc}",
                    expected_claim_token=claim.token,
                )
                continue
            except Exception as exc:
                self._update_dispatch_state(
                    session_factory,
                    decision_id,
                    TriageDispatchState.PENDING_RECONCILIATION.value,
                    None,
                    f"; downstream dispatch acknowledgement is unknown: {exc}",
                    expected_claim_token=claim.token,
                )
                continue

            try:
                self._fail("after_dispatch_accept_before_local_update")
            except BaseException as exc:
                self._update_dispatch_state(
                    session_factory,
                    decision_id,
                    TriageDispatchState.PENDING_RECONCILIATION.value,
                    downstream_id,
                    f"; local dispatch update interrupted after downstream acceptance: {exc}",
                    expected_claim_token=claim.token,
                )
                raise

            self._update_dispatch_state(
                session_factory,
                decision_id,
                TriageDispatchState.DISPATCHED.value,
                downstream_id,
                "",
                expected_claim_token=claim.token,
            )
            self._fail("after_dispatch_local_update")

    def _reconcile_pending(self, session_factory: sessionmaker[Session], batch_id: str) -> None:
        """Resolve pending acknowledgements through an explicit query-only adapter."""
        if self.triage_dispatcher is None:
            return
        reconciler = getattr(self.triage_dispatcher, "reconcile", None)
        if not callable(reconciler):
            # A dispatcher that cannot query its stable handoff must remain
            # pending; dispatch() is never a safe substitute for reconciliation.
            return

        self._recover_expired_dispatch_claims(session_factory, batch_id)
        with session_factory() as session:
            pending_ids = list(
                session.scalars(
                    select(TriageDecisionModel.decision_id)
                    .join(
                        BatchItemModel,
                        TriageDecisionModel.batch_item_id == BatchItemModel.item_id,
                    )
                    .where(
                        TriageDecisionModel.dispatch_state
                        == TriageDispatchState.PENDING_RECONCILIATION.value,
                        BatchItemModel.batch_id == batch_id,
                    )
                ).all()
            )
        for decision_id in pending_ids:
            claim = self._claim_dispatch(session_factory, decision_id, batch_id)
            if claim is None:
                continue
            try:
                downstream_id = reconciler(self.workspace_path, claim.triage)
                if not downstream_id or not downstream_id.strip():
                    raise DownstreamDispatchUnknown(
                        "reconciliation returned an empty downstream run ID",
                        downstream_run_id=claim.triage.downstream_run_id,
                    )
            except DownstreamDispatchRejected as exc:
                self._update_dispatch_state(
                    session_factory,
                    decision_id,
                    TriageDispatchState.REJECTED.value,
                    claim.triage.downstream_run_id,
                    f"; reconciliation rejected: {exc}",
                    expected_claim_token=claim.token,
                )
                continue
            except Exception as exc:
                downstream_id = claim.triage.downstream_run_id
                self._update_dispatch_state(
                    session_factory,
                    decision_id,
                    TriageDispatchState.PENDING_RECONCILIATION.value,
                    downstream_id,
                    f"; reconciliation remains unresolved: {exc}",
                    expected_claim_token=claim.token,
                )
                continue

            self._update_dispatch_state(
                session_factory,
                decision_id,
                TriageDispatchState.DISPATCHED.value,
                downstream_id,
                "",
                expected_claim_token=claim.token,
            )

    def _recover_expired_dispatch_claims(
        self, session_factory: sessionmaker[Session], batch_id: str
    ) -> None:
        """Turn abandoned calls into reconciliation, never into blind retries."""
        with workspace_lock(self.workspace_path, timeout=BATCH_WORKSPACE_LOCK_TIMEOUT_SECONDS):
            with session_factory() as session:
                self._begin_write(session)
                try:
                    claimed = list(
                        session.scalars(
                            select(TriageDecisionModel)
                            .join(
                                BatchItemModel,
                                TriageDecisionModel.batch_item_id == BatchItemModel.item_id,
                            )
                            .where(
                                TriageDecisionModel.dispatch_state
                                == TriageDispatchState.DISPATCHING.value,
                                BatchItemModel.batch_id == batch_id,
                            )
                        ).all()
                    )
                    now = self.clock.now()
                    for row in claimed:
                        lease_expires_at = row.dispatch_lease_expires_at
                        expired = lease_expires_at is None
                        if lease_expires_at is not None:
                            try:
                                expired = _parse_iso_timestamp(lease_expires_at) <= now
                            except BatchProcessingError:
                                expired = True
                        if not expired:
                            continue
                        row.dispatch_state = TriageDispatchState.PENDING_RECONCILIATION.value
                        row.reason = (
                            row.reason
                            + "; dispatch claim expired; downstream acceptance is unknown; "
                            "reconciliation is required before any further call"
                        )[:512]
                        row.dispatch_claim_token = None
                        row.dispatch_claimed_at = None
                        row.dispatch_lease_expires_at = None
                    session.commit()
                except BaseException:
                    session.rollback()
                    raise

    def _claim_dispatch(
        self,
        session_factory: sessionmaker[Session],
        decision_id: str,
        batch_id: str,
    ) -> _DispatchClaim | None:
        """Atomically claim one first dispatch under the workspace writer lock."""
        claim_token = IdFactory.make_id(self._workspace_mode)
        claimed_at = _clock_iso(self.clock)
        lease_expires_at = _clock_iso_after(self.clock, DISPATCH_CLAIM_LEASE_SECONDS)
        with workspace_lock(self.workspace_path, timeout=BATCH_WORKSPACE_LOCK_TIMEOUT_SECONDS):
            with session_factory() as session:
                self._begin_write(session)
                try:
                    row = session.get(TriageDecisionModel, decision_id)
                    item = (
                        session.get(BatchItemModel, row.batch_item_id) if row is not None else None
                    )
                    if (
                        row is None
                        or item is None
                        or item.batch_id != batch_id
                        or row.dispatch_state
                        not in {
                            TriageDispatchState.PENDING_DOWNSTREAM.value,
                            TriageDispatchState.PENDING_RECONCILIATION.value,
                        }
                    ):
                        session.rollback()
                        return None
                    row.dispatch_state = TriageDispatchState.DISPATCHING.value
                    row.dispatch_claim_token = claim_token
                    row.dispatch_claimed_at = claimed_at
                    row.dispatch_lease_expires_at = lease_expires_at
                    session.commit()
                    return _DispatchClaim(self._triage_from_row(row), claim_token)
                except BaseException:
                    session.rollback()
                    raise

    def _update_dispatch_state(
        self,
        session_factory: sessionmaker[Session],
        decision_id: str,
        state: str,
        downstream_id: str | None,
        reason_suffix: str,
        *,
        expected_claim_token: str,
    ) -> None:
        """Update a handoff after the external call, under the workspace lock."""
        with workspace_lock(self.workspace_path, timeout=BATCH_WORKSPACE_LOCK_TIMEOUT_SECONDS):
            with session_factory() as update_session:
                self._begin_write(update_session)
                try:
                    current = update_session.get(TriageDecisionModel, decision_id)
                    if current is None:
                        raise BatchProcessingError(
                            f"triage decision '{decision_id}' disappeared during dispatch"
                        )
                    if (
                        current.dispatch_state != TriageDispatchState.DISPATCHING.value
                        or current.dispatch_claim_token != expected_claim_token
                    ):
                        raise BatchProcessingError(
                            f"triage dispatch claim for '{decision_id}' is no longer owned"
                        )
                    current.dispatch_state = state
                    current.downstream_run_id = downstream_id
                    current.dispatch_claim_token = None
                    current.dispatch_claimed_at = None
                    current.dispatch_lease_expires_at = None
                    if reason_suffix:
                        current.reason = (current.reason + reason_suffix)[:512]
                    update_session.commit()
                except BaseException:
                    update_session.rollback()
                    raise

    def _read_result(
        self,
        session_factory: sessionmaker[Session],
        batch_id: str,
        plans: dict[str, _ItemPlan],
    ) -> BatchProcessResult:
        with session_factory() as session:
            row = session.get(BatchRunModel, batch_id)
            if row is None:
                raise AutomationNotFoundError(f"batch '{batch_id}' does not exist")
            items = self._current_batch_rows(session, batch_id)
            ids = {item.item_id for item in items}
            candidates = (
                list(
                    session.scalars(
                        select(DedupCandidateModel)
                        .where(
                            or_(
                                DedupCandidateModel.batch_item_id.in_(ids),
                                DedupCandidateModel.matched_item_id.in_(ids),
                            )
                        )
                        .order_by(DedupCandidateModel.candidate_id)
                    ).all()
                )
                if ids
                else []
            )
            provenance = (
                list(
                    session.scalars(
                        select(ProvenanceGroupModel)
                        .where(ProvenanceGroupModel.batch_item_id.in_(ids))
                        .order_by(ProvenanceGroupModel.group_id)
                    ).all()
                )
                if ids
                else []
            )
            triage = (
                list(
                    session.scalars(
                        select(TriageDecisionModel)
                        .where(TriageDecisionModel.batch_item_id.in_(ids))
                        .order_by(TriageDecisionModel.decision_id)
                    ).all()
                )
                if ids
                else []
            )
            trace = {
                item.item_id: plans[item.item_id].stage_trace
                if item.item_id in plans
                else self._trace_for_row(item)
                for item in items
            }
            return BatchProcessResult(
                batch=self._batch_from_row(row),
                items=[self._item_from_row(item, provenance) for item in items],
                candidates=[self._candidate_from_row(candidate) for candidate in candidates],
                provenance_groups=[self._provenance_from_row(group) for group in provenance],
                triage=[self._triage_from_row(decision) for decision in triage],
                stage_trace={key: list(value) for key, value in trace.items()},
            )

    def _trace_for_existing(self, session: Session, item_id: str) -> tuple[str, ...]:
        row = session.get(BatchItemModel, item_id)
        return self._trace_for_row(row) if row is not None else ()

    @staticmethod
    def _trace_for_row(row: BatchItemModel | None) -> tuple[str, ...]:
        if row is None:
            return ()
        trace = ["canonical_url", "http_cache_identity", "raw_sha256", "extracted_sha256"]
        if row.observation_id is not None:
            trace.extend(("near_duplicate_candidate", "provenance_group", "triage"))
        return tuple(trace)

    @staticmethod
    def _batch_from_row(row: BatchRunModel) -> BatchRun:
        return BatchRun.model_validate(
            {
                "batch_id": row.batch_id,
                "window_id": row.window_id,
                "status": row.status,
                "quotas": {
                    "max_url_count": row.max_url_count,
                    "max_total_bytes": row.max_total_bytes,
                    "max_active_seconds": row.max_active_seconds,
                    "max_downstream_research_count": row.max_downstream_research_count,
                },
                "dedup_policy": {
                    "policy_version": row.dedup_policy_version,
                    "algorithm_version": row.dedup_algorithm_version,
                    "threshold": row.dedup_threshold,
                    "ngram_size": row.dedup_ngram_size,
                    "score_composition": row.dedup_score_composition,
                    "normalization_version": row.dedup_normalization_version,
                },
                "url_count": row.url_count,
                "total_bytes": row.total_bytes,
                "active_seconds": row.active_seconds,
                "downstream_research_count": row.downstream_research_count,
                "candidate_count": row.candidate_count,
                "exact_duplicate_count": row.exact_duplicate_count,
                "near_duplicate_group_count": row.near_duplicate_group_count,
                "success_count": row.success_count,
                "failed_count": row.failed_count,
                "deferred_count": row.deferred_count,
                "no_change_count": row.no_change_count,
                "independent_source_count": row.independent_source_count,
                "created_at": row.created_at,
                "updated_at": row.updated_at,
            }
        )

    @staticmethod
    def _item_from_row(
        row: BatchItemModel,
        provenance: Sequence[ProvenanceGroupModel],
    ) -> BatchItemRecord:
        group = next((value for value in provenance if value.batch_item_id == row.item_id), None)
        return BatchItemRecord.model_validate(
            {
                "item_id": row.item_id,
                "batch_id": row.batch_id,
                "source_id": row.source_id,
                "url": row.url,
                "canonical_url": row.canonical_url,
                "http_cache_identity": row.http_cache_identity,
                "title": row.title,
                "locator": row.locator,
                "raw_sha256": row.raw_sha256,
                "extracted_sha256": row.extracted_sha256,
                "raw_artifact_hash": row.raw_artifact_hash,
                "extracted_artifact_hash": row.extracted_artifact_hash,
                "snapshot_id": row.snapshot_id,
                "observation_id": row.observation_id,
                "state": row.state,
                "result_class": row.result_class,
                "byte_size": row.byte_size,
                "active_seconds": row.active_seconds,
                "dedup_representative": row.dedup_representative,
                "deferred_reason": row.deferred_reason,
                "error_code": row.error_code,
                "provenance_group_id": group.group_id if group is not None else None,
                "created_at": row.created_at,
                "updated_at": row.updated_at,
            }
        )

    @staticmethod
    def _candidate_from_row(row: DedupCandidateModel) -> DedupCandidateRecord:
        return DedupCandidateRecord.model_validate(
            {
                "candidate_id": row.candidate_id,
                "batch_item_id": row.batch_item_id,
                "matched_item_id": row.matched_item_id,
                "relation": row.relation,
                "score": row.score,
                "threshold": row.threshold,
                "algorithm_version": row.algorithm_version,
                "candidate_group_id": row.candidate_group_id,
                "same_fact_asserted": row.same_fact_asserted,
                "same_event_asserted": row.same_event_asserted,
                "counts_as_independent_source": row.counts_as_independent_source,
                "created_at": row.created_at,
            }
        )

    @staticmethod
    def _provenance_from_row(row: ProvenanceGroupModel) -> ProvenanceGroupRecord:
        return ProvenanceGroupRecord.model_validate(
            {
                "group_id": row.group_id,
                "batch_item_id": row.batch_item_id,
                "source_id": row.source_id,
                "relation": row.relation,
                "related_source_id": row.related_source_id,
                "canonical_url": row.canonical_url,
                "canonical_link": row.canonical_link,
                "attribution_source_id": row.attribution_source_id,
                "rationale": row.rationale,
                "algorithm_version": row.algorithm_version,
                "created_at": row.created_at,
            }
        )

    @staticmethod
    def _triage_from_row(row: TriageDecisionModel) -> TriageRecord:
        return TriageRecord.model_validate(
            {
                "decision_id": row.decision_id,
                "batch_item_id": row.batch_item_id,
                "observation_id": row.observation_id,
                "action": row.action,
                "rule_id": row.rule_id,
                "rule_version": row.rule_version,
                "input_digest": row.input_digest,
                "reason": row.reason,
                "dispatch_state": row.dispatch_state,
                "dispatch_key": row.dispatch_key,
                "downstream_run_id": row.downstream_run_id,
                "created_at": row.created_at,
            }
        )

    def _fail(self, name: str) -> None:
        if self.failpoint is not None:
            self.failpoint(name)


__all__ = [
    "BatchProcessingError",
    "BatchProcessor",
    "DownstreamDispatchUnknown",
    "DownstreamDispatchRejected",
    "DownstreamTriageReconciler",
    "ControlledRunnerTriageDispatcher",
    "DownstreamTriageDispatcher",
    "NEAR_DUPLICATE_ALGORITHM_VERSION",
    "TRIAGE_RULE_VERSION",
    "character_ngrams",
    "evaluate_batch_triage",
    "jaccard_similarity",
    "near_duplicate_score",
    "normalize_similarity_text",
    "simhash64",
    "simhash_similarity",
]
