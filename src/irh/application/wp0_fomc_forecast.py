"""Bounded one-shot forecast execution for the frozen WP0 FOMC candidate."""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from filelock import FileLock, Timeout
from pydantic import ValidationError
from sqlalchemy import func, select

from irh.application import policy_version
from irh.application.forecast_ledger import ForecastLedger
from irh.application.planner import ContractPlanner
from irh.application.runner import ControlledRunner
from irh.application.state_authority import StateAuthority
from irh.application.workspace import load_workspace_config
from irh.application.wp0_frozen_contract import (
    _WP0_ALLOWED_SOURCES,
    _WP0_CUTOFF,
    _WP0_EVENT_GROUP_ID,
    _WP0_EXECUTION_CONTRACT_SHA256,
    _WP0_HORIZON_START,
    _WP0_MODEL,
    _WP0_POLICY_ID,
    _WP0_POLICY_VERSION,
    _WP0_PROVIDER,
    _WP0_QUESTION,
    _WP0_RESOLUTION_DEADLINE,
    _WP0_SAMPLE_ID,
    _WP0_WORKSPACE_ID,
)
from irh.application.wp0_frozen_contract import (
    verify_frozen_wp0_contracts as _verify_frozen_contracts,
)
from irh.contracts.canonical import (
    CanonicalLink,
    CanonicalRevision,
    EvidencePayload,
    LinkRelation,
    ObjectKind,
    SnapshotPayload,
    SourcePayload,
)
from irh.contracts.diff import CommitDisposition, CreateRevisionOp, DiffOperation, StateDiff
from irh.contracts.forecast import (
    ForecastBasisReference,
    ForecastDirection,
    ForecastRecordRequest,
    ForecastTerms,
)
from irh.contracts.research import BudgetRequirements, QuestionType, ResearchDepth
from irh.contracts.result import Completeness, ExecutionUsage, ResultPackage
from irh.contracts.v04_wp0_forecast import WP0FOMCForecastResponse
from irh.domain.common import IdFactory, TemporalPrecision, TemporalValue
from irh.infrastructure.artifacts.store import ArtifactStore
from irh.infrastructure.executors.call_ledger import (
    get_real_call_ledger,
    is_real_execution_opted_in,
)
from irh.infrastructure.executors.subscribed import (
    SubscribedAgentExecutor,
    SubscribedExecutorError,
)
from irh.infrastructure.extractors import ExtractionError, extract_document
from irh.infrastructure.persistence.database import create_sqlite_engine, get_session_factory
from irh.infrastructure.persistence.models import (
    ArtifactModel,
    BudgetLedgerModel,
    CanonicalRevisionModel,
    CommitModel,
    ContractModel,
    ObservationModel,
    ReportBuildModel,
    RunModel,
    RunRecordModel,
    SourceModel,
    SourceSnapshotModel,
)
from irh.ports.clock import Clock, SystemClock


class WP0FOMCForecastBlocked(ValueError):
    """A frozen WP0 precondition failed before a provider attempt was started."""

    def __init__(self, blocker: str, message: str, *, run_id: str | None = None) -> None:
        super().__init__(message)
        self.blocker = blocker
        self.run_id = run_id


def _ensure_clean_wp0_workspace(workspace_path: Path) -> None:
    ledger = get_real_call_ledger(workspace_path=workspace_path)
    if ledger.max_calls != 1 or ledger.calls_count != 0:
        raise WP0FOMCForecastBlocked(
            "BLOCKED_ONE_SHOT_ALREADY_USED",
            "The WP0 one-shot requires a max-one call ledger with zero existing attempts.",
        )

    engine = create_sqlite_engine(workspace_path / "state.sqlite3")
    try:
        with engine.connect() as connection:
            for table, label in (
                (RunModel, "runs"),
                (RunRecordModel, "run records"),
                (ReportBuildModel, "reports"),
                (BudgetLedgerModel, "budget records"),
                (CanonicalRevisionModel, "canonical revisions"),
                (CommitModel, "state commits"),
                (ContractModel, "research contracts"),
                (SourceModel, "sources"),
                (SourceSnapshotModel, "source snapshots"),
                (ObservationModel, "observations"),
                (ArtifactModel, "artifacts"),
            ):
                count = connection.scalar(select(func.count()).select_from(table))
                if count != 0:
                    raise WP0FOMCForecastBlocked(
                        "BLOCKED_WORKSPACE_NOT_EMPTY",
                        f"The one-shot WP0 workspace already contains {label}.",
                    )
    finally:
        engine.dispose()


def _strict_json_object(text: str) -> dict[str, Any]:
    def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate JSON key: {key}")
            result[key] = value
        return result

    def reject_non_json_constant(value: str) -> None:
        raise ValueError(f"invalid JSON constant: {value}")

    parsed = json.loads(
        text,
        parse_float=Decimal,
        parse_int=Decimal,
        parse_constant=reject_non_json_constant,
        object_pairs_hook=unique_object,
    )
    if not isinstance(parsed, dict):
        raise ValueError("model response must be a single JSON object")
    return parsed


def _build_prompt(inputs: dict[str, tuple[Any, bytes]]) -> str:
    sections: list[str] = []
    for evidence_id, source_url in _WP0_ALLOWED_SOURCES:
        snapshot, raw_bytes = inputs[source_url]
        extracted = extract_document(raw_bytes, source_type="html")
        publication_date = (
            snapshot.source_publication_date.isoformat()
            if snapshot.source_publication_date is not None
            else "not stated in source"
        )
        last_modified = (
            snapshot.http_last_modified_at.isoformat()
            if snapshot.http_last_modified_at is not None
            else "not provided"
        )
        sections.append(
            f"[{evidence_id}] source={source_url}\n"
            f"source_publication_date={publication_date}\n"
            f"http_last_modified_at={last_modified} (server metadata, not a publication date)\n"
            f"retrieved_at={snapshot.retrieved_at.isoformat()}\n"
            f"sha256={snapshot.sha256}\n"
            f"{extracted.normalized_text}"
        )

    return (
        "You are producing one prospective probability forecast, not a factual assertion. "
        "Use only the four frozen pre-cutoff source excerpts below. The separate call-time "
        "schedule/outcome review is a preflight check and is not forecast evidence. Do not "
        "search, use tools, infer a resolved outcome, or introduce outside information.\n\n"
        f"Frozen sample_id: {_WP0_SAMPLE_ID}\n"
        f"Frozen event_group_id: {_WP0_EVENT_GROUP_ID}\n"
        f"Question: {_WP0_QUESTION}\n"
        f"Cutoff: {_WP0_CUTOFF.isoformat()}\n"
        "Return exactly one JSON object with exactly these keys: sample_id, event_group_id, "
        "probability_yes, rationale, supporting_evidence_ids, key_uncertainties. "
        "probability_yes must be a JSON number from 0 through 1. rationale must be non-empty. "
        "supporting_evidence_ids must be a non-empty unique list chosen only from E1, E2, E3, E4. "
        "key_uncertainties must be a non-empty list of non-empty strings. No prose, markdown, "
        "code fences, comments, or additional keys.\n\n"
        "Frozen evidence:\n\n" + "\n\n".join(sections)
    )


def _store_wp0_evidence(
    workspace_path: Path,
    run_id: str,
    now: datetime,
    inputs: dict[str, tuple[Any, bytes]],
) -> tuple[dict[str, str], list[str], list[str]]:
    config = load_workspace_config(workspace_path)
    store = ArtifactStore(workspace_path)
    engine = create_sqlite_engine(workspace_path / "state.sqlite3")
    session_factory = get_session_factory(engine)
    operations: list[DiffOperation] = []
    evidence_ids: dict[str, str] = {}
    source_ids: list[str] = []
    artifact_hashes: list[str] = []

    try:
        with session_factory() as session:
            for evidence_label, source_url in _WP0_ALLOWED_SOURCES:
                snapshot, raw_bytes = inputs[source_url]
                try:
                    extracted = extract_document(raw_bytes, source_type="html")
                except ExtractionError as exc:
                    raise WP0FOMCForecastBlocked(
                        "BLOCKED_INPUT_EXTRACTION_FAILED",
                        f"Frozen input {evidence_label} cannot be extracted: {exc}",
                        run_id=run_id,
                    ) from exc

                raw_record = store.store(raw_bytes, media_type="text/html", clock=_FixedClock(now))
                normalized_bytes = extracted.normalized_text.encode("utf-8")
                normalized_record = store.store(
                    normalized_bytes, media_type="text/plain", clock=_FixedClock(now)
                )
                if store.retrieve(raw_record.sha256) != raw_bytes:
                    raise WP0FOMCForecastBlocked(
                        "BLOCKED_ARTIFACT_STORE_INTEGRITY",
                        f"Stored raw input {evidence_label} did not retain its verified bytes.",
                        run_id=run_id,
                    )
                if store.retrieve(normalized_record.sha256) != normalized_bytes:
                    raise WP0FOMCForecastBlocked(
                        "BLOCKED_ARTIFACT_STORE_INTEGRITY",
                        f"Stored normalized input {evidence_label} did not retain its bytes.",
                        run_id=run_id,
                    )

                for record in (raw_record, normalized_record):
                    if session.get(ArtifactModel, record.sha256) is None:
                        session.add(
                            ArtifactModel(
                                sha256=record.sha256,
                                relative_path=record.relative_path,
                                byte_size=record.byte_size,
                                media_type=record.media_type,
                                synthetic=False,
                                created_at=record.created_at,
                            )
                        )
                    artifact_hashes.append(record.sha256)

                source_id = IdFactory.make_id(
                    config.mode, seed=f"wp0-fomc-source:{_WP0_SAMPLE_ID}:{source_url}"
                )
                snapshot_id = IdFactory.make_id(
                    config.mode,
                    seed=f"wp0-fomc-snapshot:{_WP0_SAMPLE_ID}:{source_url}:{snapshot.sha256}",
                )
                if snapshot.source_publication_date is None:
                    publication_temporal = TemporalValue(
                        raw_text="Not stated in source",
                        normalized_value="unknown",
                        precision=TemporalPrecision.UNKNOWN,
                        basis="No source-stated publication date; HTTP metadata is not substituted.",
                    )
                else:
                    publication_date = snapshot.source_publication_date.isoformat()
                    publication_temporal = TemporalValue(
                        raw_text=publication_date,
                        normalized_value=publication_date,
                        precision=TemporalPrecision.DAY,
                        basis="Date explicitly stated in source content.",
                    )
                evidence_id = f"{_WP0_SAMPLE_ID}-{evidence_label}"
                source_ids.append(source_id)
                evidence_ids[evidence_label] = evidence_id

                session.add(
                    SourceModel(
                        source_id=source_id,
                        canonical_locator=source_url,
                        publisher="Board of Governors of the Federal Reserve System",
                        source_type="html",
                        identity_key=f"wp0-fomc:{source_url}",
                    )
                )
                session.add(
                    SourceSnapshotModel(
                        snapshot_id=snapshot_id,
                        source_id=source_id,
                        raw_hash=raw_record.sha256,
                        normalized_hash=normalized_record.sha256,
                        published_at=publication_temporal.normalized_value,
                        event_time=None,
                        data_period=None,
                        acquired_at=snapshot.retrieved_at.isoformat(),
                        available_at=snapshot.retrieved_at.isoformat(),
                        provenance="frozen WP0 FOMC pre-cutoff source archive",
                        synthetic=False,
                    )
                )

                source_revision = CanonicalRevision(
                    object_id=source_id,
                    revision=1,
                    kind=ObjectKind.SOURCE,
                    topic_id=config.topic_id,
                    payload=SourcePayload(
                        canonical_locator=source_url,
                        publisher="Board of Governors of the Federal Reserve System",
                        source_type="official government website",
                        identity_key=f"wp0-fomc:{source_url}",
                    ).model_dump(),
                    search_text=source_url,
                )
                snapshot_revision = CanonicalRevision(
                    object_id=snapshot_id,
                    revision=1,
                    kind=ObjectKind.SOURCE_SNAPSHOT,
                    topic_id=config.topic_id,
                    payload=SnapshotPayload(
                        source_id=source_id,
                        raw_artifact_hash=raw_record.sha256,
                        normalized_artifact_hash=normalized_record.sha256,
                        published_at=publication_temporal,
                        provenance="frozen WP0 FOMC pre-cutoff source archive",
                        synthetic=False,
                    ).model_dump(),
                    search_text=source_url,
                )
                evidence_revision = CanonicalRevision(
                    object_id=evidence_id,
                    revision=1,
                    kind=ObjectKind.EVIDENCE,
                    topic_id=config.topic_id,
                    payload=EvidencePayload(
                        snapshot_id=snapshot_id,
                        locator=f"full archived document; raw sha256={raw_record.sha256}",
                        extracted_text=extracted.normalized_text,
                    ).model_dump(),
                    search_text=extracted.normalized_text,
                )
                operations.extend(
                    (
                        CreateRevisionOp(revision=source_revision),
                        CreateRevisionOp(
                            revision=snapshot_revision,
                            links=[
                                CanonicalLink(
                                    owner_id=snapshot_id,
                                    owner_revision=1,
                                    target_id=source_id,
                                    target_revision=1,
                                    relation=LinkRelation.DEPENDS_ON,
                                    rationale="Frozen source snapshot belongs to this official source.",
                                )
                            ],
                        ),
                        CreateRevisionOp(
                            revision=evidence_revision,
                            links=[
                                CanonicalLink(
                                    owner_id=evidence_id,
                                    owner_revision=1,
                                    target_id=snapshot_id,
                                    target_revision=1,
                                    relation=LinkRelation.DEPENDS_ON,
                                    rationale="Evidence was extracted from the exact archived snapshot.",
                                )
                            ],
                        ),
                    )
                )
            session.commit()
    finally:
        engine.dispose()

    authority = StateAuthority(workspace_path, clock=_FixedClock(now))
    try:
        outcome = authority.submit_diff(
            StateDiff(
                diff_id=IdFactory.make_id(config.mode, seed=f"wp0-fomc-source-diff:{run_id}"),
                topic_id=config.topic_id,
                base_state_version=authority.get_current_state_version(),
                policy_version=_WP0_POLICY_ID,
                idempotency_key=f"wp0-fomc-source-evidence:{run_id}",
                operations=operations,
                reason="Bind the WP0 forecast Run to its exact frozen source archive.",
            )
        )
    finally:
        authority.close()
    if outcome.disposition != CommitDisposition.COMMITTED:
        raise WP0FOMCForecastBlocked(
            "BLOCKED_INPUT_EVIDENCE_COMMIT",
            f"The frozen source evidence was not committed: {outcome.disposition.value}.",
            run_id=run_id,
        )
    return evidence_ids, source_ids, sorted(set(artifact_hashes))


class _FixedClock:
    """Small Clock adapter keeping this Run's local records on the supplied instant."""

    def __init__(self, value: datetime) -> None:
        self.value = value

    def now(self) -> datetime:
        return self.value

    def now_iso(self) -> str:
        return self.value.isoformat()


class _SingleCallResearchExecutor:
    requires_independent_review = True

    def __init__(self, agent: SubscribedAgentExecutor, prompt: str) -> None:
        self.agent = agent
        self.prompt = prompt
        self.raw_response: str | None = None

    def execute(self, contract: Any) -> ResultPackage:
        self.raw_response = self.agent.invoke_text_once(self.prompt, run_id=contract.run_id)
        invocation = self.agent.last_invocation or {}
        return ResultPackage(
            contract_id=contract.contract_id,
            contract_hash=contract.compute_hash(),
            run_id=contract.run_id,
            executor_id=f"{_WP0_PROVIDER}:{_WP0_MODEL}",
            completeness=Completeness.PARTIAL,
            unmet_requirements=[
                "An independent review was intentionally not run by this one-shot."
            ],
            identified_gaps=[
                "This is one prospective DEVELOPMENT forecast, not a mature resolved sample."
            ],
            usage=ExecutionUsage(
                tokens_used=invocation.get("tokens_used"),
                cost_usd=None,
                external_calls=1,
            ),
            simulated=False,
            notes=self.raw_response,
        )


def _write_exclusive(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def _persist_attempt_evidence(
    evidence_dir: Path,
    *,
    run_id: str,
    receipt_sha256: str,
    status: str,
    ledger_path: Path | None,
    raw_response: str | None = None,
    response: WP0FOMCForecastResponse | None = None,
    error: str | None = None,
    forecast_recorded: bool = False,
) -> None:
    if raw_response is not None:
        _write_exclusive(evidence_dir / "provider-response.txt", raw_response.encode("utf-8"))
    if response is not None:
        response_bytes = (
            json.dumps(response.model_dump(mode="json"), sort_keys=True, indent=2) + "\n"
        ).encode("utf-8")
        _write_exclusive(evidence_dir / "forecast-response.json", response_bytes)
    ledger_bytes = (
        ledger_path.read_bytes() if ledger_path is not None and ledger_path.is_file() else b""
    )
    if ledger_bytes:
        _write_exclusive(evidence_dir / "attempt-ledger.json", ledger_bytes)
    record = {
        "schema_version": "mvp-0.4.wp0.fomc-one-shot-evidence.v1",
        "status": status,
        "sample_id": _WP0_SAMPLE_ID,
        "event_group_id": _WP0_EVENT_GROUP_ID,
        "run_id": run_id,
        "forecast_id": _WP0_SAMPLE_ID if forecast_recorded else None,
        "receipt_sha256": receipt_sha256,
        "provider": _WP0_PROVIDER,
        "model": _WP0_MODEL,
        "max_subprocess_attempts": 1,
        "reviewer_call": False,
        "fallback": False,
        "provider_internal_request_count": "UNKNOWN_AND_NOT_CONTROLLED_BY_THIS_IRH_ATTEMPT_LIMIT",
        "provider_cost_usd": "UNKNOWN",
        "forecast_recorded": forecast_recorded,
        "sample_ready": False,
        "sample_status": "BLOCKED_WAITING_FOR_MATURE_LABELS",
        "error": error,
    }
    _write_exclusive(
        evidence_dir / "one-shot-evidence.json",
        (json.dumps(record, sort_keys=True, indent=2) + "\n").encode("utf-8"),
    )


class WP0FOMCForecastService:
    """Execute the single authorized FOMC forecast after its frozen cutoff."""

    def __init__(self, workspace_path: Path, clock: Clock | None = None) -> None:
        self.workspace_path = workspace_path.expanduser().resolve()
        self.clock = clock or SystemClock()

    def run_once(self, preflight_receipt_path: Path) -> dict[str, object]:
        now = self.clock.now()
        if now.tzinfo is None or now.utcoffset() is None:
            raise WP0FOMCForecastBlocked(
                "BLOCKED_CLOCK_INVALID", "The WP0 forecast clock must be timezone-aware."
            )
        if now < _WP0_CUTOFF:
            raise WP0FOMCForecastBlocked(
                "BLOCKED_CUTOFF_NOT_REACHED",
                "The frozen WP0 FOMC forecast cutoff has not been reached.",
            )
        if now >= _WP0_RESOLUTION_DEADLINE:
            raise WP0FOMCForecastBlocked(
                "BLOCKED_FORECAST_HORIZON_ENDED",
                "The frozen forecast deadline has passed; no prospective forecast may be created.",
            )
        if (
            not self.workspace_path.is_dir()
            or not (self.workspace_path / "state.sqlite3").is_file()
        ):
            raise WP0FOMCForecastBlocked(
                "BLOCKED_WORKSPACE_INVALID", "The frozen WP0 workspace is unavailable."
            )
        try:
            workspace_config = load_workspace_config(self.workspace_path)
        except Exception as exc:
            raise WP0FOMCForecastBlocked(
                "BLOCKED_WORKSPACE_INVALID", f"The frozen WP0 workspace is invalid: {exc}"
            ) from exc
        if (
            workspace_config.workspace_id != _WP0_WORKSPACE_ID
            or workspace_config.policy_name != _WP0_POLICY_ID
        ):
            raise WP0FOMCForecastBlocked(
                "BLOCKED_WRONG_WORKSPACE",
                "The command is restricted to the frozen nonproduction WP0 workspace.",
            )

        try:
            active_policy_bytes = (self.workspace_path / "config" / "policy.toml").read_bytes()
            active_version = policy_version._active_policy_version(
                self.workspace_path, payload_policy_id=_WP0_POLICY_ID
            )
        except (OSError, policy_version.PolicyVersionError) as exc:
            raise WP0FOMCForecastBlocked(
                "BLOCKED_POLICY_NOT_ACTIVE", f"The active WP0 policy is unavailable: {exc}"
            ) from exc
        if (
            hashlib.sha256(active_policy_bytes).hexdigest() != policy_version._WP0_POLICY_SHA256
            or active_version != _WP0_POLICY_VERSION
        ):
            raise WP0FOMCForecastBlocked(
                "BLOCKED_POLICY_NOT_ACTIVE",
                "The frozen WP0 PolicyVersion 1.1 is not active in this workspace.",
            )

        try:
            _repository_root, execution = _verify_frozen_contracts()
        except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
            raise WP0FOMCForecastBlocked("BLOCKED_FROZEN_CONTRACT_INVALID", str(exc)) from exc

        try:
            policy_version.validate_activated_wp0_forecast_receipt(
                preflight_receipt_path,
                self.workspace_path,
                now=now,
            )
        except policy_version.WP0PreflightReceiptExpiredError as exc:
            raise WP0FOMCForecastBlocked("BLOCKED_PREFLIGHT_RECEIPT_EXPIRED", str(exc)) from exc
        except policy_version.PolicyVersionError as exc:
            blocker = (
                "BLOCKED_POLICY_NOT_ACTIVE"
                if "PolicyVersion 1.1" in str(exc)
                else "BLOCKED_PREFLIGHT_RECEIPT_INVALID"
            )
            raise WP0FOMCForecastBlocked(blocker, str(exc)) from exc

        if not is_real_execution_opted_in():
            raise WP0FOMCForecastBlocked(
                "BLOCKED_REAL_EXECUTION_OPT_IN_REQUIRED",
                "Set IRH_REAL_EXECUTION=1 only when intentionally starting the authorized one-shot.",
            )
        try:
            agent = SubscribedAgentExecutor(
                provider=_WP0_PROVIDER,
                model=_WP0_MODEL,
                timeout_seconds=300,
                isolated_dir=self.workspace_path / "scratch" / "wp0-fomc-once",
                workspace_path=self.workspace_path,
            )
        except SubscribedExecutorError as exc:
            raise WP0FOMCForecastBlocked("BLOCKED_CLINE_NOT_READY", str(exc)) from exc

        lock = FileLock(str(self.workspace_path / "config" / ".wp0-fomc-once.lock"))
        try:
            lock.acquire(timeout=0)
        except Timeout as exc:
            raise WP0FOMCForecastBlocked(
                "BLOCKED_ONE_SHOT_IN_PROGRESS",
                "Another WP0 one-shot invocation is already in progress.",
            ) from exc
        try:
            return self._run_locked(preflight_receipt_path, agent, execution)
        finally:
            lock.release()

    def _run_locked(
        self,
        preflight_receipt_path: Path,
        agent: SubscribedAgentExecutor,
        execution: dict[str, Any],
    ) -> dict[str, object]:
        now = self.clock.now()
        try:
            receipt, receipt_hash, inputs = policy_version.validate_activated_wp0_forecast_receipt(
                preflight_receipt_path,
                self.workspace_path,
                now=now,
            )
        except policy_version.WP0PreflightReceiptExpiredError as exc:
            raise WP0FOMCForecastBlocked("BLOCKED_PREFLIGHT_RECEIPT_EXPIRED", str(exc)) from exc
        except policy_version.PolicyVersionError as exc:
            raise WP0FOMCForecastBlocked("BLOCKED_PREFLIGHT_RECEIPT_INVALID", str(exc)) from exc

        _ensure_clean_wp0_workspace(self.workspace_path)
        try:
            _verify_frozen_contracts()
        except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
            raise WP0FOMCForecastBlocked("BLOCKED_FROZEN_CONTRACT_INVALID", str(exc)) from exc
        try:
            prompt = _build_prompt(inputs)
        except (ExtractionError, ValueError) as exc:
            raise WP0FOMCForecastBlocked("BLOCKED_INPUT_EXTRACTION_FAILED", str(exc)) from exc

        config = load_workspace_config(self.workspace_path)
        run_id = f"wp0-fomc-{uuid.uuid4()}"
        source_ids = [
            IdFactory.make_id(config.mode, seed=f"wp0-fomc-source:{_WP0_SAMPLE_ID}:{url}")
            for _, url in _WP0_ALLOWED_SOURCES
        ]
        frozen_inputs = execution["frozen_inputs"]
        input_hashes: set[str] = {_WP0_EXECUTION_CONTRACT_SHA256, receipt_hash}
        input_hashes.update(
            {
                execution["base_execution_contract_sha256"],
                execution["identity_reconciliation"]["raw_sha256"],
            }
        )
        input_hashes.update(
            value for key, value in frozen_inputs.items() if key.endswith("_sha256")
        )
        input_hashes.update(
            {
                receipt.input_archive_manifest.sha256,
                receipt.call_time_review.sha256,
                receipt.cline_catalog.sha256,
                execution["policy"]["payload_raw_sha256"],
                execution["authorization"]["sha256"],
                execution["policy"]["registration_evidence_sha256"],
            }
        )
        try:
            for item, raw_bytes in inputs.values():
                extracted = extract_document(raw_bytes, source_type="html")
                input_hashes.add(item.sha256)
                input_hashes.add(
                    hashlib.sha256(extracted.normalized_text.encode("utf-8")).hexdigest()
                )
        except (ExtractionError, ValueError) as exc:
            raise WP0FOMCForecastBlocked(
                "BLOCKED_INPUT_EXTRACTION_FAILED", str(exc), run_id=run_id
            ) from exc
        budget = BudgetRequirements(
            max_tokens=None,
            max_cost_usd=None,
            cost_status="UNKNOWN_ACCEPTED",
            max_external_calls=1,
        )
        planner = ContractPlanner(self.workspace_path, clock=self.clock)
        try:
            contract = planner.plan_contract(
                question=_WP0_QUESTION,
                question_type=QuestionType.FORECAST,
                purpose="Create the single frozen prospective WP0 FOMC probability forecast.",
                depth=ResearchDepth.SHALLOW,
                run_id=run_id,
                requirement_ids=["WP0-FOMC-PROBABILITY", "WP0-FOMC-EVIDENCE-BASIS"],
                permitted_source_ids=source_ids,
                permitted_artifact_hashes=sorted(input_hashes),
                cutoff_iso=_WP0_CUTOFF.isoformat(),
                budget=budget,
            )
        except Exception as exc:
            raise WP0FOMCForecastBlocked(
                "BLOCKED_RESEARCH_RUN_CREATE_FAILED", str(exc), run_id=run_id
            ) from exc
        finally:
            planner.engine.dispose()

        evidence_dir = self.workspace_path / "evidence" / "wp0-fomc-one-shot" / run_id
        try:
            evidence_dir.mkdir(parents=True, exist_ok=False)
        except OSError as exc:
            raise WP0FOMCForecastBlocked(
                "BLOCKED_EVIDENCE_LOCATION_UNAVAILABLE", str(exc), run_id=run_id
            ) from exc

        try:
            evidence_ids, _source_ids, all_artifact_hashes = _store_wp0_evidence(
                self.workspace_path, run_id, now, inputs
            )
        except WP0FOMCForecastBlocked:
            raise
        except Exception as exc:
            raise WP0FOMCForecastBlocked(
                "BLOCKED_INPUT_EVIDENCE_STORE_FAILED", str(exc), run_id=run_id
            ) from exc
        if not set(all_artifact_hashes).issubset(set(contract.permitted_artifact_hashes)):
            raise WP0FOMCForecastBlocked(
                "BLOCKED_ARTIFACT_CONTRACT_BINDING",
                "Stored source artifacts do not match the planned Research Contract.",
                run_id=run_id,
            )

        executor = _SingleCallResearchExecutor(agent, prompt)
        runner = ControlledRunner(self.workspace_path, clock=self.clock)
        try:
            runner.execute_run(run_id=run_id, executor=executor, stop_at_review=True)
        except Exception as exc:
            ledger = get_real_call_ledger(workspace_path=self.workspace_path)
            _persist_attempt_evidence(
                evidence_dir,
                run_id=run_id,
                receipt_sha256=receipt_hash,
                status="ATTEMPT_FAILED_OR_UNVERIFIED",
                ledger_path=ledger.storage_path,
                raw_response=executor.raw_response,
                error=str(exc),
            )
            raise WP0FOMCForecastBlocked(
                "BLOCKED_ATTEMPT_FAILED_NO_RETRY",
                f"The single provider attempt failed or could not be verified; do not retry: {exc}",
                run_id=run_id,
            ) from exc
        finally:
            runner.close()

        ledger = get_real_call_ledger(workspace_path=self.workspace_path)
        entries = list(ledger.entries)
        if (
            len(entries) != 1
            or entries[0].provider != _WP0_PROVIDER
            or entries[0].model != _WP0_MODEL
            or entries[0].run_id != run_id
            or entries[0].phase != "RESEARCH"
        ):
            _persist_attempt_evidence(
                evidence_dir,
                run_id=run_id,
                receipt_sha256=receipt_hash,
                status="ATTEMPT_LEDGER_MISMATCH",
                ledger_path=ledger.storage_path,
                raw_response=executor.raw_response,
                error="Expected exactly one Cline call-ledger entry bound to this Research Run.",
            )
            raise WP0FOMCForecastBlocked(
                "BLOCKED_ATTEMPT_LEDGER_MISMATCH",
                "Provider attempt ledger does not prove exactly one bound Cline attempt; no retry.",
                run_id=run_id,
            )

        raw_response = executor.raw_response
        if raw_response is None:
            _persist_attempt_evidence(
                evidence_dir,
                run_id=run_id,
                receipt_sha256=receipt_hash,
                status="ATTEMPT_RESPONSE_MISSING",
                ledger_path=ledger.storage_path,
                error="The provider attempt completed without a captured response.",
            )
            raise WP0FOMCForecastBlocked(
                "BLOCKED_RESPONSE_MISSING_NO_RETRY",
                "The single provider attempt returned no captured response; do not retry.",
                run_id=run_id,
            )

        try:
            response = WP0FOMCForecastResponse.model_validate(_strict_json_object(raw_response))
        except (ValueError, ValidationError, json.JSONDecodeError) as exc:
            agent.record_text_parse_status("INVALID_JSON", str(exc))
            _persist_attempt_evidence(
                evidence_dir,
                run_id=run_id,
                receipt_sha256=receipt_hash,
                status="ATTEMPT_CONSUMED_INVALID_OUTPUT",
                ledger_path=ledger.storage_path,
                raw_response=raw_response,
                error=str(exc),
            )
            raise WP0FOMCForecastBlocked(
                "BLOCKED_INVALID_MODEL_OUTPUT_NO_RETRY",
                f"The one response failed the strict frozen JSON contract; do not retry: {exc}",
                run_id=run_id,
            ) from exc
        agent.record_text_parse_status("VALID")

        basis = [
            ForecastBasisReference(
                object_id=evidence_ids[label],
                revision=1,
                rationale=f"The model identified {label} as supporting the frozen forecast.",
            )
            for label in response.supporting_evidence_ids
        ]
        source_id_by_label = {
            label: source_id
            for (label, _source_url), source_id in zip(
                _WP0_ALLOWED_SOURCES, source_ids, strict=True
            )
        }
        terms = ForecastTerms(
            variable="Whether the upper bound of the FOMC federal funds target range is below 4.00%",
            unit="binary event probability",
            direction=ForecastDirection.EVENT_OCCURS,
            probability=response.probability_yes,
            horizon_start=_WP0_HORIZON_START,
            horizon_end=_WP0_RESOLUTION_DEADLINE,
            resolution_source=(
                "Federal Reserve FOMC statement for 2026-10-27/28; implementation note as cross-check"
            ),
            resolution_source_ids=[source_id_by_label["E2"], source_id_by_label["E3"]],
            resolution_rule=(
                "YES only if the official statement explicitly gives a numeric federal funds "
                "target range whose upper endpoint is strictly below 4.00%; NO only if the "
                "numeric upper endpoint is greater than or equal to 4.00%. Record UNRESOLVED "
                "if the result is missing, cannot be adjudicated, official records materially "
                "conflict, or the meeting is cancelled, rescheduled, or delayed from its frozen dates."
            ),
            invalidation_conditions=[
                "The meeting is cancelled, rescheduled, or delayed from its frozen dates.",
                "The official statement provides no numeric target range or allowed official records materially conflict.",
                "No applicable official result is published by the frozen resolution deadline.",
            ],
            as_of_cutoff=_WP0_CUTOFF,
        )
        request = ForecastRecordRequest(
            idempotency_key=f"wp0-fomc-forecast:{_WP0_SAMPLE_ID}",
            forecast_id=_WP0_SAMPLE_ID,
            research_run_id=run_id,
            policy_id=_WP0_POLICY_ID,
            policy_version=_WP0_POLICY_VERSION,
            subject="Federal funds target range upper bound",
            statement=_WP0_QUESTION,
            applicable_scope=_WP0_EVENT_GROUP_ID,
            terms=terms,
            basis=basis,
        )
        forecast_ledger = ForecastLedger(self.workspace_path, clock=self.clock)
        try:
            forecast_result = forecast_ledger.record(request)
        except Exception as exc:
            _persist_attempt_evidence(
                evidence_dir,
                run_id=run_id,
                receipt_sha256=receipt_hash,
                status="ATTEMPT_CONSUMED_FORECAST_LEDGER_FAILED",
                ledger_path=ledger.storage_path,
                raw_response=raw_response,
                response=response,
                error=str(exc),
            )
            raise WP0FOMCForecastBlocked(
                "BLOCKED_FORECAST_LEDGER_WRITE_NO_RETRY",
                f"The response is valid but Forecast Ledger recording failed; do not retry: {exc}",
                run_id=run_id,
            ) from exc
        finally:
            forecast_ledger.close()

        _persist_attempt_evidence(
            evidence_dir,
            run_id=run_id,
            receipt_sha256=receipt_hash,
            status="FORECAST_RECORDED_WAITING_FOR_MATURITY",
            ledger_path=ledger.storage_path,
            raw_response=raw_response,
            response=response,
            forecast_recorded=True,
        )
        return {
            "execution_status": "FORECAST_RECORDED_WAITING_FOR_MATURITY",
            "sample_id": _WP0_SAMPLE_ID,
            "event_group_id": _WP0_EVENT_GROUP_ID,
            "run_id": run_id,
            "forecast_id": forecast_result.forecast_id,
            "probability_yes": str(response.probability_yes),
            "supporting_evidence_ids": list(response.supporting_evidence_ids),
            "provider": _WP0_PROVIDER,
            "model": _WP0_MODEL,
            "subprocess_attempts": len(entries),
            "provider_internal_request_count": "UNKNOWN_AND_NOT_CONTROLLED_BY_THIS_IRH_ATTEMPT_LIMIT",
            "provider_cost_usd": "UNKNOWN",
            "independent_review_performed": False,
            "sample_ready": False,
            "sample_status": "BLOCKED_WAITING_FOR_MATURE_LABELS",
            "evidence_dir": str(evidence_dir),
        }
