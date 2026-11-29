"""Production offline automation worker for the MVP v0.2 runtime boundary.

The worker is deliberately small, but it is a real application path: the
scheduler creates durable work, this class claims it, retrieval records the
observation, W4 owns batching/deduplication/triage, and the worker closes the
task and window lifecycle.  Fixture ports are injected at the edge so the
same path can be exercised without public-network access.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from html import unescape
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from irh.application.automation_service import AutomationStateService
from irh.application.batch import BatchProcessor, ControlledRunnerTriageDispatcher
from irh.application.retrieval import SourceRetriever
from irh.contracts.automation import (
    AutomationIncident,
    AutomationMetrics,
    FetchAttempt,
    FetchResultClass,
    FetchTask,
    FetchTaskState,
    IncidentDisposition,
    MetricRatio,
    NotificationEvent,
    NotificationPayloadSummary,
    NotificationSeverity,
    RecoveryStatus,
    ScheduledWindow,
    SourceDefinition,
    SourceType,
    TriggerSource,
    WindowStatus,
)
from irh.contracts.batch import BatchInput, BatchStatus
from irh.contracts.retrieval import RetrievalResult
from irh.domain.common import IdFactory, WorkspaceMode
from irh.infrastructure.artifacts.store import ArtifactStore
from irh.infrastructure.extractors.base import ExtractionError
from irh.infrastructure.extractors.feed_extractor import extract_feed
from irh.infrastructure.extractors.html_extractor import extract_html
from irh.infrastructure.persistence.automation_repository import (
    SqlAlchemyAutomationRepository,
)
from irh.infrastructure.retrieval.http import (
    FixtureDnsResolver,
    FixtureHttpPort,
)
from irh.ports.automation import AutomationConflictError, AutomationRepository
from irh.ports.clock import Clock, SystemClock


class AutomationWorkerError(Exception):
    """Base error for an automation worker run."""


class WorkerCrashInjected(AutomationWorkerError):
    """Deterministic crash point used to prove lease/artifact recovery."""


class WindowExecutionGateRejected(AutomationWorkerError):
    """Raised before retrieval when a short-run window is not eligible."""


class WorkerRunSummary(BaseModel):
    """Observable summary of one worker pass."""

    model_config = ConfigDict(extra="forbid")

    owner: str
    claimed_count: int = Field(ge=0)
    completed_count: int = Field(default=0, ge=0)
    deferred_count: int = Field(default=0, ge=0)
    failed_count: int = Field(default=0, ge=0)
    paused_count: int = Field(default=0, ge=0)
    reused_artifact_count: int = Field(default=0, ge=0)
    fresh_retrieval_count: int = Field(default=0, ge=0)
    downloaded_artifact_count: int = Field(default=0, ge=0)
    processed_batch_count: int = Field(default=0, ge=0)
    windows: list[str] = Field(default_factory=list)
    batch_ids: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)


RetrieverFactory = Callable[[SourceDefinition], SourceRetriever]
BatchProcessorFactory = Callable[[], BatchProcessor]


@dataclass
class _WindowAccumulator:
    """Counters collected before the durable window finish CAS."""

    planned: int = 0
    success: int = 0
    no_change: int = 0
    failed: int = 0
    deferred: int = 0
    paused: int = 0
    reused: int = 0
    fresh: int = 0
    downloaded: int = 0
    processed: int = 0
    batch_ids: list[str] = field(default_factory=list)
    outcomes: list[FetchResultClass] = field(default_factory=list)

    def window_status(self) -> str:
        if self.failed + self.paused == self.planned:
            return WindowStatus.FAILED.value
        if self.failed or self.paused or self.deferred:
            return WindowStatus.PARTIAL.value
        return WindowStatus.COMPLETED.value


_SCRIPT_STYLE_RE = re.compile(r"(?is)<(?:script|style)[^>]*>.*?</(?:script|style)>")
_TAG_RE = re.compile(r"(?s)<[^>]+>")
_TITLE_RE = re.compile(r"(?is)<title[^>]*>(.*?)</title>")


def _extract_snapshot_content(
    raw: bytes,
    source_type: SourceType,
    *,
    fallback_title: str,
) -> tuple[str, str]:
    """Extract normalized article/feed text and title from raw response bytes."""
    if not raw:
        return "", fallback_title
    if source_type is SourceType.HTML:
        try:
            doc = extract_html(raw)
            raw_title = doc.metadata.get("title")
            title = raw_title.strip() if isinstance(raw_title, str) and raw_title.strip() else fallback_title
            return doc.normalized_text, title
        except ExtractionError:
            html_str = raw.decode("utf-8", errors="replace")
            title_match = _TITLE_RE.search(html_str)
            title = (
                unescape(re.sub(r"\s+", " ", title_match.group(1))).strip()
                if title_match
                else ""
            ) or fallback_title
            cleaned = _SCRIPT_STYLE_RE.sub(" ", html_str)
            cleaned = _TAG_RE.sub(" ", cleaned)
            cleaned = unescape(re.sub(r"[ \t]+", " ", cleaned))
            cleaned = "\n".join(line.strip() for line in cleaned.splitlines() if line.strip())
            return cleaned or html_str, title
    if source_type in {SourceType.RSS, SourceType.ATOM}:
        try:
            doc = extract_feed(raw)
            raw_title = doc.metadata.get("feed_title")
            title = raw_title.strip() if isinstance(raw_title, str) and raw_title.strip() else fallback_title
            return doc.normalized_text, title
        except ExtractionError:
            return raw.decode("utf-8", errors="replace"), fallback_title
    return raw.decode("utf-8", errors="replace"), fallback_title


def _window_timestamp(window: ScheduledWindow) -> str:
    return window.scheduled_for_utc


class AutomationWorker:
    """Consume durable fetch tasks through the complete offline pipeline."""

    def __init__(
        self,
        repository: AutomationRepository,
        *,
        retriever_factory: RetrieverFactory,
        clock: Clock | None = None,
        owner: str = "irh-automation-worker",
        lease_seconds: int = 300,
        batch_processor_factory: BatchProcessorFactory | None = None,
        triage_dispatcher: Any | None = None,
        crash_after: str | None = None,
        enforce_window_start_gate: bool = False,
        window_start_deadline_seconds: int = 600,
        expected_window_schedule_id: str | None = None,
        expected_window_utc: Sequence[str] | None = None,
    ) -> None:
        if not owner.strip():
            raise ValueError("worker owner must not be empty")
        if lease_seconds < 1:
            raise ValueError("worker lease_seconds must be positive")
        if crash_after not in {None, "artifact"}:
            raise ValueError("worker crash_after must be None or 'artifact'")
        if window_start_deadline_seconds < 1:
            raise ValueError("window start deadline must be positive")
        self.repository = repository
        self.retriever_factory = retriever_factory
        self.clock = clock or SystemClock()
        self.owner = owner
        self.lease_seconds = lease_seconds
        self.batch_processor_factory = batch_processor_factory
        self.triage_dispatcher = (
            ControlledRunnerTriageDispatcher() if triage_dispatcher is None else triage_dispatcher
        )
        self.crash_after = crash_after
        self.enforce_window_start_gate = enforce_window_start_gate
        self.window_start_deadline_seconds = window_start_deadline_seconds
        self.expected_window_schedule_id = expected_window_schedule_id
        self.expected_window_utc = frozenset(expected_window_utc or ())
        self._crash_injected = False
        self.artifact_store: ArtifactStore | None = None
        if isinstance(repository, SqlAlchemyAutomationRepository):
            self.artifact_store = ArtifactStore(repository.workspace_path)

    def run_once(self, *, limit: int = 10) -> WorkerRunSummary:
        """Claim and process one bounded set of queued tasks."""
        if limit < 1:
            raise ValueError("worker limit must be positive")
        now = self.clock.now_iso()
        self.repository.reclaim_expired_leases(now=now)
        tasks = self.repository.claim_fetch_tasks(
            owner=self.owner,
            now=now,
            lease_seconds=self.lease_seconds,
            limit=limit,
        )
        summary = WorkerRunSummary(owner=self.owner, claimed_count=len(tasks))
        self._enforce_window_start_gate(tasks)
        grouped: dict[str, list[FetchTask]] = {}
        for task in tasks:
            grouped.setdefault(task.window_id, []).append(task)

        for window_id in sorted(grouped):
            accumulator = _WindowAccumulator()
            self._start_window(window_id)
            try:
                for task in grouped[window_id]:
                    outcome = self._process_task(task, accumulator)
                    accumulator.outcomes.append(outcome)
                    if window_id not in summary.windows:
                        summary.windows.append(window_id)
            except BaseException:
                # A crash deliberately leaves the live task lease and running
                # window for the normal reclaim/recovery path.  Unexpected
                # errors must be visible to the caller, never converted into
                # a successful window.
                raise

            self._merge_run_summary(summary, accumulator)

        # A window is finalized only from its complete durable task set.  The
        # scan also covers a window left RUNNING by a crash after task
        # completion but before this worker reached finalization.
        finalization_windows = set(grouped)
        finalization_windows.update(
            window.window_id
            for window in self.repository.list_windows()
            if window.status is WindowStatus.RUNNING
        )
        for window_id in sorted(finalization_windows):
            finished, processed = self._finalize_window(window_id)
            if finished is None:
                continue
            if window_id not in summary.windows:
                summary.windows.append(window_id)
            if processed:
                summary.processed_batch_count += 1
                batch_id = f"automation-batch:{window_id}"
                if batch_id not in summary.batch_ids:
                    summary.batch_ids.append(batch_id)

        return summary

    def _enforce_window_start_gate(self, tasks: list[FetchTask]) -> None:
        """Reject late/non-scheduled windows before any retriever is called."""
        if not self.enforce_window_start_gate or not tasks:
            return
        now = self.clock.now()
        rejected: list[str] = []
        for task in tasks:
            window = self.repository.get_window(task.window_id)
            if window is None:
                rejected.append(f"{task.window_id}:missing")
                continue
            scheduled_at = datetime.fromisoformat(window.scheduled_for_utc.replace("Z", "+00:00"))
            if (
                self.expected_window_schedule_id is not None
                and window.schedule_id != self.expected_window_schedule_id
            ):
                rejected.append(f"{window.window_id}:schedule_id")
                continue
            if self.expected_window_utc and window.scheduled_for_utc not in self.expected_window_utc:
                rejected.append(f"{window.window_id}:scheduled_for_utc")
                continue
            if window.trigger_source is not TriggerSource.SCHEDULE:
                rejected.append(f"{window.window_id}:{window.trigger_source.value}")
                continue
            age_seconds = (now - scheduled_at).total_seconds()
            if age_seconds < 0 or age_seconds > self.window_start_deadline_seconds:
                rejected.append(f"{window.window_id}:age={int(age_seconds)}")
        if not rejected:
            return
        self.repository.release_fetch_tasks(owner=self.owner)
        raise WindowExecutionGateRejected(
            "window start gate rejected before external retrieval: " + ",".join(rejected)
        )

    @staticmethod
    def _merge_run_summary(summary: WorkerRunSummary, accumulator: _WindowAccumulator) -> None:
        """Add only work observed in this claim round to the run summary."""
        summary.completed_count += accumulator.success + accumulator.no_change
        summary.deferred_count += accumulator.deferred
        summary.failed_count += accumulator.failed
        summary.paused_count += accumulator.paused
        summary.reused_artifact_count += accumulator.reused
        summary.fresh_retrieval_count += accumulator.fresh
        summary.downloaded_artifact_count += accumulator.downloaded

    def _start_window(self, window_id: str) -> ScheduledWindow:
        try:
            return self.repository.start_window(
                window_id,
                started_at=self.clock.now_iso(),
            )
        except AutomationConflictError:
            existing = self.repository.get_window(window_id)
            if existing is not None and existing.status is WindowStatus.RUNNING:
                return existing
            raise

    def _process_task(self, task: FetchTask, accumulator: _WindowAccumulator) -> FetchResultClass:
        source = self.repository.get_source(task.source_id)
        if source is None:
            raise AutomationWorkerError(f"source '{task.source_id}' disappeared before claim")

        prior = self._reusable_attempt(task)
        if prior is not None:
            result_class = prior.result_class
            accumulator.reused += 1
        else:
            retriever = self.retriever_factory(source)
            result = retriever.probe(task=task)
            result_class = result.result_class
            accumulator.fresh += 1
            if result.artifact is not None:
                accumulator.downloaded += 1
                if self.crash_after == "artifact" and not self._crash_injected:
                    self._crash_injected = True
                    raise WorkerCrashInjected(
                        f"crash injected after artifact {result.artifact.sha256} for task {task.task_id}"
                    )

        completed_task = self._complete_task(task, result_class)
        if completed_task.state is FetchTaskState.PAUSED:
            accumulator.paused += 1
        else:
            self._record_result_counts(accumulator, result_class)
        return result_class

    def _finalize_window(self, window_id: str) -> tuple[ScheduledWindow | None, bool]:
        """Finalize one window from all durable tasks, or persist RUNNING coverage."""
        window = self.repository.get_window(window_id)
        if window is None:
            raise AutomationWorkerError(f"window '{window_id}' disappeared during finalization")
        if window.status in {
            WindowStatus.COMPLETED,
            WindowStatus.PARTIAL,
            WindowStatus.FAILED,
            WindowStatus.PAUSED,
        }:
            return window, False

        tasks = self.repository.list_fetch_tasks(window_id=window_id)
        if not tasks:
            return None, False
        accumulator = self._accumulator_from_tasks(tasks)
        incomplete = {
            FetchTaskState.QUEUED,
            FetchTaskState.LEASED,
        }
        if any(task.state in incomplete for task in tasks):
            try:
                updated = self.repository.update_window_coverage(
                    window_id,
                    coverage=self._coverage(accumulator),
                )
            except AutomationConflictError:
                current = self.repository.get_window(window_id)
                if current is None:
                    raise
                return current, False
            return updated, False

        source_window = self.repository.get_window(window_id)
        if source_window is None:  # pragma: no cover - guarded above
            raise AutomationWorkerError(f"window '{window_id}' disappeared during batching")
        inputs: list[BatchInput] = []
        for task in tasks:
            source = self.repository.get_source(task.source_id)
            if source is None:
                raise AutomationWorkerError(
                    f"source '{task.source_id}' disappeared during finalization"
                )
            inputs.append(self._durable_batch_input(task, source, source_window))

        batch_id = f"automation-batch:{window_id}"
        processed = self._batch_processor().process_batch(batch_id, window_id, inputs)
        accumulator.processed = 1
        accumulator.batch_ids.append(batch_id)
        if processed.batch.status is BatchStatus.FAILED and (
            accumulator.success + accumulator.no_change > 0
        ):
            raise AutomationWorkerError(
                f"batch '{batch_id}' rejected a successful durable retrieval"
            )
        return self._finish_window(window_id, accumulator), True

    def _durable_batch_input(
        self, task: FetchTask, source: SourceDefinition, window: ScheduledWindow
    ) -> BatchInput:
        """Rebuild a batch input from the persisted attempt/artifact pair."""
        attempts = self.repository.list_fetch_attempts(task.task_id)
        if attempts:
            return self._batch_input_from_attempt(task, source, window, attempts[-1])
        if task.state not in {FetchTaskState.FAILED, FetchTaskState.PAUSED}:
            raise AutomationWorkerError(
                f"terminal task '{task.task_id}' has no durable fetch attempt"
            )
        return BatchInput(
            source_id=source.source_id,
            publisher=source.source_id,
            source_type=source.source_type.value,
            url=task.url,
            title=task.url,
            extracted_text="",
            raw_content=b"",
            locator="body",
            published_at=_window_timestamp(window),
            result_class=FetchResultClass.FAILED,
            error_code="task_terminal_without_attempt",
        )

    def _accumulator_from_tasks(self, tasks: list[FetchTask]) -> _WindowAccumulator:
        """Derive counters from the full durable task/attempt set without double-counting."""
        accumulator = _WindowAccumulator(planned=len(tasks))
        for task in tasks:
            attempts = self.repository.list_fetch_attempts(task.task_id)
            latest = attempts[-1] if attempts else None
            if task.state is FetchTaskState.PAUSED:
                accumulator.paused += 1
            elif task.state is FetchTaskState.FAILED:
                accumulator.failed += 1
            elif task.state is FetchTaskState.DEFERRED:
                accumulator.deferred += 1
            elif task.state is FetchTaskState.COMPLETED:
                if latest is None:
                    raise AutomationWorkerError(
                        f"completed task '{task.task_id}' has no durable fetch attempt"
                    )
                self._record_result_counts(accumulator, latest.result_class)

            if not attempts:
                continue
            has_artifact = any(attempt.artifact_hash for attempt in attempts)
            recovered = (
                task.attempt_count > len(attempts)
                and latest is not None
                and latest.result_class in {FetchResultClass.SUCCESS, FetchResultClass.NO_CHANGE}
            )
            if recovered:
                accumulator.reused += 1
            else:
                accumulator.fresh += 1
            if has_artifact:
                accumulator.downloaded += 1
            if latest is not None:
                accumulator.outcomes.append(latest.result_class)
        return accumulator

    @staticmethod
    def _coverage(accumulator: _WindowAccumulator) -> dict[str, int]:
        return {
            "planned_task_count": accumulator.planned,
            "success_count": accumulator.success,
            "no_change_count": accumulator.no_change,
            "failed_count": accumulator.failed,
            "deferred_count": accumulator.deferred,
            "paused_count": accumulator.paused,
            "reused_artifact_count": accumulator.reused,
            "fresh_retrieval_count": accumulator.fresh,
            "downloaded_artifact_count": accumulator.downloaded,
            "processed_batch_count": accumulator.processed,
        }

    def _batch_processor(self) -> BatchProcessor:
        if self.batch_processor_factory is not None:
            return self.batch_processor_factory()
        if not isinstance(self.repository, SqlAlchemyAutomationRepository):
            raise AutomationWorkerError("default batch processor requires SQLAlchemy repository")
        return BatchProcessor(
            self.repository.workspace_path,
            clock=self.clock,
            triage_dispatcher=self.triage_dispatcher,
        )

    def _reusable_attempt(self, task: FetchTask) -> FetchAttempt | None:
        attempts = self.repository.list_fetch_attempts(task.task_id)
        for attempt in reversed(attempts):
            if attempt.result_class is FetchResultClass.SUCCESS:
                if attempt.artifact_hash:
                    if self.artifact_store is None:
                        return None
                    if not self.artifact_store.exists(attempt.artifact_hash):
                        raise AutomationWorkerError(
                            f"successful artifact '{attempt.artifact_hash}' is missing for recovery"
                        )
                    return attempt
                if (
                    attempt.http_summary.retention_policy == "metadata_hash_only"
                    and attempt.http_summary.response_sha256 is not None
                ):
                    return attempt
            if attempt.result_class is FetchResultClass.NO_CHANGE:
                return attempt
        return None

    def _batch_input_from_attempt(
        self, task: FetchTask, source: SourceDefinition, window: ScheduledWindow, attempt: Any
    ) -> BatchInput:
        raw = b""
        text = ""
        title = task.url
        if attempt.result_class is FetchResultClass.SUCCESS:
            if attempt.artifact_hash is not None:
                if self.artifact_store is None:
                    raise AutomationWorkerError("successful attempt has no reusable artifact store")
                raw = self.artifact_store.retrieve(attempt.artifact_hash)
                if source.retention_policy != "metadata_hash_only":
                    text, title = _extract_snapshot_content(
                        raw, source.source_type, fallback_title=task.url
                    )
                else:
                    text = raw.decode("utf-8", errors="replace")
            elif attempt.http_summary.retention_policy == "metadata_hash_only":
                content_sha256 = attempt.http_summary.response_sha256
                if content_sha256 is None:
                    raise AutomationWorkerError(
                        "metadata-only attempt has no durable response content hash"
                    )
                return BatchInput(
                    source_id=source.source_id,
                    publisher=source.source_id,
                    source_type=source.source_type.value,
                    url=task.url,
                    title=task.url,
                    extracted_text="",
                    raw_content=b"",
                    content_sha256=content_sha256,
                    retention_policy="metadata_hash_only",
                    locator="body",
                    published_at=_window_timestamp(window),
                    result_class=FetchResultClass.SUCCESS,
                )
            else:
                raise AutomationWorkerError("successful attempt has no reusable artifact store")
        return BatchInput(
            source_id=source.source_id,
            publisher=source.source_id,
            source_type=source.source_type.value,
            url=task.url,
            title=title,
            extracted_text=text,
            raw_content=raw,
            retention_policy=(
                source.retention_policy
                if attempt.result_class is FetchResultClass.SUCCESS
                else "default"
            ),
            locator="body",
            published_at=_window_timestamp(window),
            result_class=attempt.result_class,
            error_code=(
                attempt.error_code
                if attempt.result_class in {FetchResultClass.SUCCESS, FetchResultClass.NO_CHANGE}
                else attempt.error_code or f"result_{attempt.result_class.value}"
            ),
        )

    def _batch_input_from_result(
        self,
        task: FetchTask,
        source: SourceDefinition,
        window: ScheduledWindow,
        result: RetrievalResult,
    ) -> BatchInput:
        raw = b""
        if result.artifact is not None:
            if self.artifact_store is None:
                raise AutomationWorkerError("retrieval result has no artifact store")
            raw = self.artifact_store.retrieve(result.artifact.sha256)
        fallback_title = (
            result.candidates[0].title
            if result.candidates and result.candidates[0].title
            else task.url
        )
        if raw and source.retention_policy != "metadata_hash_only":
            extracted_text, resolved_title = _extract_snapshot_content(
                raw, source.source_type, fallback_title=fallback_title
            )
        else:
            extracted_text = raw.decode("utf-8", errors="replace") if raw else ""
            resolved_title = fallback_title
        return BatchInput(
            source_id=source.source_id,
            publisher=source.source_id,
            source_type=source.source_type.value,
            url=task.url,
            title=resolved_title,
            extracted_text=extracted_text,
            raw_content=raw,
            retention_policy=(
                source.retention_policy
                if result.result_class is FetchResultClass.SUCCESS
                else "default"
            ),
            locator="body",
            published_at=_window_timestamp(window),
            result_class=result.result_class,
            error_code=result.error_code,
        )

    @staticmethod
    def _record_result_counts(
        accumulator: _WindowAccumulator, result_class: FetchResultClass
    ) -> None:
        if result_class is FetchResultClass.SUCCESS:
            accumulator.success += 1
        elif result_class is FetchResultClass.NO_CHANGE:
            accumulator.no_change += 1
        elif result_class is FetchResultClass.RETRYABLE:
            accumulator.deferred += 1
        else:
            accumulator.failed += 1

    def _complete_task(self, task: FetchTask, result_class: FetchResultClass) -> FetchTask:
        state = (
            FetchTaskState.COMPLETED
            if result_class in {FetchResultClass.SUCCESS, FetchResultClass.NO_CHANGE}
            else FetchTaskState.DEFERRED
            if result_class is FetchResultClass.RETRYABLE
            else FetchTaskState.FAILED
        )
        try:
            return self.repository.complete_fetch_task(
                task.task_id,
                owner=self.owner,
                lease_version=task.lease_version,
                now=self.clock.now_iso(),
                state=state.value,
            )
        except AutomationConflictError:
            current = self.repository.get_fetch_task(task.task_id)
            if current is None or current.state is not FetchTaskState.PAUSED:
                raise
            return current

    def _finish_window(self, window_id: str, accumulator: _WindowAccumulator) -> ScheduledWindow:
        status = accumulator.window_status()
        try:
            finished = self.repository.finish_window(
                window_id,
                status=status,
                ended_at=self.clock.now_iso(),
                coverage=self._coverage(accumulator),
            )
        except AutomationConflictError:
            existing = self.repository.get_window(window_id)
            if existing is None or existing.status not in {
                WindowStatus.COMPLETED,
                WindowStatus.PARTIAL,
                WindowStatus.FAILED,
                WindowStatus.PAUSED,
            }:
                raise
            return existing
        self._record_window_incident_if_needed(finished, accumulator)
        self._record_metrics(finished, accumulator)
        return finished

    def _record_window_incident_if_needed(
        self, window: ScheduledWindow, accumulator: _WindowAccumulator
    ) -> None:
        if (
            accumulator.failed + accumulator.paused != accumulator.planned
            or accumulator.planned == 0
        ):
            return
        incident_id = IdFactory.make_id(
            WorkspaceMode.FIXTURE,
            seed=f"w6-window-all-failed:{window.window_id}",
        )
        incident = AutomationIncident(
            incident_id=incident_id,
            taxonomy="window_all_sources_failed",
            scope="window",
            window_id=window.window_id,
            disposition=IncidentDisposition.ESCALATE,
            recovery_status=RecoveryStatus.OPEN,
            opened_at=window.ended_at or self.clock.now_iso(),
            related_attempt_ids=[],
            aggregation_key=f"window:{window.window_id}:all_sources_failed",
        )
        event = NotificationEvent(
            event_id=IdFactory.make_id(
                WorkspaceMode.FIXTURE, seed=f"w6-window-event:{incident_id}"
            ),
            event_type=incident.taxonomy,
            severity=NotificationSeverity.ERROR,
            idempotency_key=f"w6-window-notify:{incident_id}",
            payload_summary=NotificationPayloadSummary(
                window_id=window.window_id,
                incident_id=incident_id,
                reason_code=incident.taxonomy,
                count=1,
                first_seen_at=incident.opened_at,
                last_seen_at=incident.opened_at,
            ),
            channel="file",
        )
        try:
            self.repository.create_incident(incident)
        except AutomationConflictError:
            pass
        try:
            self.repository.create_notification(event)
        except AutomationConflictError:
            pass

    def _record_metrics(self, window: ScheduledWindow, accumulator: _WindowAccumulator) -> None:
        metric_id = IdFactory.make_id(WorkspaceMode.FIXTURE, seed=f"w6-metrics:{window.window_id}")
        if self.repository.get_metrics(metric_id) is not None:
            return
        denominator = accumulator.planned
        self.repository.create_metrics(
            AutomationMetrics(
                metric_id=metric_id,
                window_or_range=window.window_id,
                window_denominator=denominator,
                automatic_start_count=1,
                source_coverage={
                    "window": MetricRatio(
                        numerator=accumulator.success + accumulator.no_change,
                        denominator=denominator,
                    )
                },
                duplicate_suppression=MetricRatio(),
                recovery=MetricRatio(
                    numerator=accumulator.reused,
                    denominator=accumulator.reused + accumulator.fresh,
                ),
                omissions=MetricRatio(
                    numerator=accumulator.failed + accumulator.deferred,
                    denominator=denominator,
                ),
            )
        )


class OfflineFixtureRetrieverFactory:
    """Create fail-closed fixture retrievers for the CLI/runtime boundary."""

    def __init__(
        self,
        workspace_path: Path,
        *,
        repository: AutomationRepository,
        fixture_path: Path | None = None,
        clock: Clock | None = None,
        robots_allow_missing_404: bool = False,
        robots_retry_on_5xx: bool = False,
    ) -> None:
        self.workspace_path = workspace_path
        self.repository = repository
        self.fixture_path = fixture_path
        self.clock = clock or SystemClock()
        self.robots_allow_missing_404 = robots_allow_missing_404
        self.robots_retry_on_5xx = robots_retry_on_5xx
        self._fixture_payload: Mapping[str, Any] = {}
        self._responses: Mapping[str, list[Any]] = {}
        if fixture_path is not None:
            port, payload = FixtureHttpPort.from_file(fixture_path)
            self._fixture_payload = payload
            self._responses = port.responses

    def __call__(self, source: SourceDefinition) -> SourceRetriever:
        responses = {
            url: list(entries)
            for url, entries in self._responses.items()
            if url == source.seed_url or url == f"{source.seed_url.rsplit('/', 1)[0]}/robots.txt"
        }
        port = FixtureHttpPort(responses)
        resolver = FixtureDnsResolver.from_json(dict(self._fixture_payload), source.allowed_hosts)
        return SourceRetriever(
            source,
            http_port=port,
            artifact_store=ArtifactStore(self.workspace_path),
            state_service=AutomationStateService(self.repository),
            resolver=resolver,
            clock=self.clock,
            sleeper=lambda _: None,
            robots_allow_missing_404=self.robots_allow_missing_404,
            robots_retry_on_5xx=self.robots_retry_on_5xx,
        )
