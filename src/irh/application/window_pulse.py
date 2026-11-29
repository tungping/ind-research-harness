"""Window-scoped queries for the existing Pulse, with no fetching or dispatch."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select
from sqlalchemy.orm import Session

from irh.application.state_authority import StateAuthority
from irh.contracts.canonical import ObjectKind, ValidityStatus
from irh.contracts.reporting import (
    CoverageStatusCategory,
    PulseActiveQuestion,
    PulseActiveThesis,
    PulseCognitionChange,
    PulseCounterEvidence,
    PulseCoverageSummary,
    PulseReportHeader,
    PulseReportViewModel,
)
from irh.domain.common import WorkspaceMode
from irh.infrastructure.artifacts.store import ArtifactStore
from irh.infrastructure.persistence.models import (
    AutomationScheduleModel,
    CanonicalLinkModel,
    CanonicalRevisionModel,
    CommitModel,
    FetchAttemptModel,
    FetchTaskModel,
    ObservationModel,
    RunModel,
    RunRecordModel,
    ScheduledWindowModel,
    SourceModel,
    SourceSnapshotModel,
    TriageDecisionModel,
)


def instant(value: str | None) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None
        return parsed.astimezone(UTC) if parsed and parsed.tzinfo else None
    except ValueError:
        return None


def window_bounds(value: str, timezone: str) -> tuple[datetime, datetime]:
    try:
        zone = ZoneInfo(timezone)
    except ZoneInfoNotFoundError as exc:
        raise ValueError("unknown report timezone") from exc
    parts = value.split("/")
    if len(parts) == 1 and len(parts[0]) == 10:
        start = datetime.strptime(parts[0], "%Y-%m-%d").replace(tzinfo=zone)
        return start.astimezone(UTC), (start + timedelta(days=1)).astimezone(UTC)
    if len(parts) != 2:
        raise ValueError("window requires YYYY-MM-DD or explicit start/end")

    def boundary(text: str) -> datetime:
        if len(text) == 10:
            return datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=zone).astimezone(UTC)
        parsed = instant(text)
        if parsed is None:
            raise ValueError("window instants require explicit timezone")
        return parsed

    start, end = (boundary(part) for part in parts)
    if start >= end:
        raise ValueError("window must have start < end; end is exclusive")
    return start, end


def build_window_pulse(
    session: Session,
    workspace: Path,
    *,
    topic: str,
    workspace_topic: str,
    mode: WorkspaceMode,
    window: str,
    timezone: str,
    cutoff: str | None,
    now: str,
    run_id: str | None,
    schedule_id: str | None,
    extract_changes: Callable[[CommitModel, str], list[PulseCognitionChange]],
) -> PulseReportViewModel:
    start, end = window_bounds(window, timezone)
    observed = instant(now)
    if observed is None:
        raise ValueError("report clock requires timezone-aware instant")
    knowledge = instant(cutoff) if cutoff else min(end, observed)
    if knowledge is None or knowledge > observed:
        raise ValueError("knowledge cutoff must be valid and no later than report clock")

    def included(value: str | None) -> bool:
        dt = instant(value)
        return dt is not None and start <= dt < end and dt <= knowledge

    commits = []
    for commit in session.scalars(select(CommitModel)):
        committed = instant(commit.committed_at)
        if committed is not None and committed <= knowledge:
            commits.append(commit)
    commits.sort(key=lambda c: c.state_version)
    version = max((c.state_version for c in commits), default=0)
    if any(
        c.state_version <= version and c.commit_id not in {known.commit_id for known in commits}
        for c in session.scalars(select(CommitModel))
    ):
        raise ValueError("non-monotonic commit clock cannot represent cutoff as a StateVersion")
    current_commits = [
        c for c in commits if included(c.committed_at) and (run_id is None or c.run_id == run_id)
    ]
    changes = [
        change
        for commit in current_commits
        for change in extract_changes(commit, knowledge.isoformat())
    ]
    known_commit_ids = {c.commit_id for c in commits}
    research_linked = set()
    for revision in session.scalars(select(CanonicalRevisionModel)):
        if (
            revision.commit_id in known_commit_ids
            and revision.topic_id == topic
            and revision.kind == ObjectKind.EVIDENCE.value
        ):
            research_linked.add(json.loads(revision.payload_json).get("snapshot_id"))

    materials: list[dict[str, Any]] = []
    unknown: list[dict[str, Any]] = []
    todos: list[dict[str, Any]] = []
    limits = [
        "Acquisition is not confirmed cognition; no research dispatched.",
        "Unscoped saved materials belong only to workspace topic; publication is not event time.",
    ]
    store = ArtifactStore(workspace)
    # Saved-source tables have no topic/schedule field: never imply a foreign scope.
    if topic == workspace_topic and run_id is None and schedule_id is None:
        snapshots = list(session.scalars(select(SourceSnapshotModel)))
        for snapshot in sorted(snapshots, key=lambda s: (s.available_at or "", s.snapshot_id)):
            available = instant(snapshot.available_at)
            acquired = instant(snapshot.acquired_at)
            if (
                available is not None
                and (available > knowledge or not included(snapshot.available_at))
            ) or (acquired is not None and acquired > knowledge):
                continue
            source = session.get(SourceModel, snapshot.source_id)
            if source is None:
                continue
            try:
                metadata = json.loads(snapshot.provenance)
                if (
                    not isinstance(metadata, dict)
                    or metadata.get("schema") != "irh.offline-saved-content-observation.v1"
                ):
                    continue
            except (ValueError, TypeError):
                continue
            observations = [
                o
                for o in session.scalars(
                    select(ObservationModel).where(
                        ObservationModel.snapshot_id == snapshot.snapshot_id
                    )
                )
                if (created := instant(o.created_at)) is not None and created <= knowledge
            ]
            body_present = bool(observations) and metadata.get("document_role") == "article"
            intact = True
            for digest in (snapshot.raw_hash, snapshot.normalized_hash):
                try:
                    store.retrieve(digest)
                except (OSError, ValueError):
                    intact = False
            previous = [
                s
                for s in snapshots
                if s.source_id == snapshot.source_id
                and s.snapshot_id != snapshot.snapshot_id
                and (earlier := instant(s.available_at)) is not None
                and available is not None
                and earlier < available
            ]
            simultaneous = [
                s.snapshot_id for s in snapshots
                if s.source_id == snapshot.source_id and available is not None
                and instant(s.available_at) == available
            ]
            item = {
                "snapshot_id": snapshot.snapshot_id,
                "source_id": snapshot.source_id,
                "publisher": source.publisher,
                "url": source.canonical_locator,
                "title": metadata.get("fields", {}).get("title", {}).get("value", "UNKNOWN"),
                "published_temporal": metadata.get("published_temporal", {}),
                "acquired_at": snapshot.acquired_at,
                "available_at": snapshot.available_at,
                "raw_hash": snapshot.raw_hash,
                "body_hash": snapshot.normalized_hash if body_present else None,
                "raw_locator": f"artifacts/sha256/{snapshot.raw_hash[:2]}/{snapshot.raw_hash}",
                "disposition": ("same_time_versions_order_unknown" if len(simultaneous) > 1
                                else "revised" if previous else "new"),
                "same_time_version_group": sorted(simultaneous) if len(simultaneous) > 1 else [],
                "observation_ids": [o.observation_id for o in observations],
                "material_status": "UNRESEARCHED_MATERIAL"
                if body_present and intact
                else "PARTIAL_RAW_ARCHIVE",
                "artifacts_intact": intact,
                "limitations": metadata.get("limitations", []),
            }
            if available is None or acquired is None:
                item["material_status"] = "UNKNOWN_TIME_NOT_IN_WINDOW"
                unknown.append(item)
                continue
            materials.append(item)
            if snapshot.snapshot_id in research_linked:
                item["material_status"] = "CANONICAL_EVIDENCE_LINKED_NOT_NEW_CONFIRMATION"
                continue
            for observation in observations:
                decisions = [
                    d
                    for d in session.scalars(
                        select(TriageDecisionModel).where(
                            TriageDecisionModel.observation_id == observation.observation_id
                        )
                    )
                    if (created := instant(d.created_at)) is not None and created <= knowledge
                ]
                if not decisions:
                    todos.append(
                        {
                            "observation_id": observation.observation_id,
                            "snapshot_id": snapshot.snapshot_id,
                            "action": "suggest_review",
                            "status": "SUGGESTION_ONLY",
                            "dispatched": False,
                        }
                    )
                else:
                    for decision in decisions:
                        if decision.action in {"ignore", "record"} or decision.dispatch_state in {
                            "dispatched",
                            "rejected",
                            "auto_terminal",
                        }:
                            continue
                        todos.append(
                            {
                                "observation_id": observation.observation_id,
                                "snapshot_id": snapshot.snapshot_id,
                                "decision_id": decision.decision_id,
                                "action": decision.action,
                                "status": decision.dispatch_state,
                                "downstream_run_id": decision.downstream_run_id,
                                "dispatched_by_report": False,
                                "status_time_basis": "persisted current status; dispatch transitions are not timestamped",
                            }
                        )

    schedules = {
        s.schedule_id: s
        for s in session.scalars(select(AutomationScheduleModel))
        if s.topic_id == topic
    }
    if schedule_id is not None and schedule_id not in schedules:
        raise ValueError("schedule does not belong to requested topic")
    windows = [
        w
        for w in session.scalars(select(ScheduledWindowModel))
        if w.schedule_id in schedules
        and run_id is None
        and (schedule_id is None or w.schedule_id == schedule_id)
        and included(w.scheduled_for_utc)
    ]
    collection: list[dict[str, Any]] = []
    summary = dict.fromkeys(
        ("success", "valid_no_change", "partial", "failed", "unknown", "metadata_hash_only"), 0
    )
    summary.update(windows=len(windows), tasks=0, empty_windows=0)
    all_tasks = {t.task_id: t for t in session.scalars(select(FetchTaskModel))}
    all_attempts = [
        a
        for a in session.scalars(select(FetchAttemptModel))
        if (finished := instant(a.finished_at)) is not None and finished <= knowledge
    ]

    def http(attempt: FetchAttemptModel) -> dict[str, Any]:
        try:
            data = json.loads(attempt.http_summary)
            return data if isinstance(data, dict) else {}
        except (ValueError, TypeError):
            return {}

    def retained(attempt: FetchAttemptModel) -> bool:
        data = http(attempt)
        digest = data.get("response_sha256")
        if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
            return False
        if data.get("retention_policy") == "metadata_hash_only":
            return attempt.artifact_hash is None
        if attempt.artifact_hash != digest:
            return False
        try:
            store.retrieve(digest)
            return True
        except (OSError, ValueError):
            return False

    limits.append(
        "Collection categories partition tasks plus empty-window unknown rows; metadata_hash_only is an overlapping retention count. Task creation and mutable statuses have no as-of timestamps."
    )
    for scheduled in sorted(windows, key=lambda w: (w.scheduled_for_utc, w.window_id)):
        tasks = list(
            session.scalars(
                select(FetchTaskModel).where(FetchTaskModel.window_id == scheduled.window_id)
            )
        )
        if not tasks:
            summary["empty_windows"] += 1
            summary["unknown"] += 1
            collection.append(
                {
                    "window_id": scheduled.window_id,
                    "schedule_id": scheduled.schedule_id,
                    "result": "unknown",
                    "reason": "NO_PERSISTED_TASKS",
                    "body_archived": False,
                }
            )
        for task in sorted(tasks, key=lambda t: t.task_id):
            summary["tasks"] += 1
            attempts = [a for a in all_attempts if a.task_id == task.task_id]
            last = max(attempts, key=lambda a: a.attempt_no) if attempts else None
            result = "unknown"
            retention = "UNKNOWN"
            continuity = False
            predecessor = None
            if last:
                transport = http(last)
                retention = transport.get("retention_policy", "UNKNOWN")
                if last.result_class == "no_change":
                    # A canonical 304 carries no new body/hash. Bind it to the latest
                    # earlier successful 200 of this same schedule/source/canonical URL.
                    prior = [
                        a
                        for a in all_attempts
                        if a.result_class == "success"
                        and (a.finished_at or "") < last.started_at
                        and (t := all_tasks.get(a.task_id)) is not None
                        and t.source_id == task.source_id
                        and t.canonical_url == task.canonical_url
                        and (w := session.get(ScheduledWindowModel, t.window_id)) is not None
                        and w.schedule_id == scheduled.schedule_id
                    ]
                    predecessor = max(prior, key=lambda a: a.finished_at or "") if prior else None
                    previous_http = http(predecessor) if predecessor else {}
                    continuity = bool(
                        transport.get("status_code") == 304
                        and not last.error_code
                        and last.artifact_hash is None
                        and predecessor
                        and previous_http.get("status_code") == 200
                        and retained(predecessor)
                        and transport.get("retention_policy")
                        == previous_http.get("retention_policy")
                        and (previous_http.get("etag") or previous_http.get("last_modified"))
                        and all(
                            not transport.get(k) or transport.get(k) == previous_http.get(k)
                            for k in ("etag", "last_modified")
                        )
                    )
                    result = "valid_no_change" if continuity else "unknown"
                elif last.result_class == "success":
                    continuity = (
                        transport.get("status_code") == 200
                        and not last.error_code
                        and retained(last)
                    )
                    result = "success" if continuity else "partial"
                elif last.result_class in {"failed", "rejected"}:
                    result = "failed"
                elif last.result_class == "retryable":
                    result = "partial"
            summary[result] += 1
            if retention == "metadata_hash_only":
                summary["metadata_hash_only"] += 1
            collection.append(
                {
                    "window_id": scheduled.window_id,
                    "schedule_id": scheduled.schedule_id,
                    "source_id": task.source_id,
                    "task_id": task.task_id,
                    "attempt_id": last.attempt_id if last else None,
                    "scheduled_for_utc": scheduled.scheduled_for_utc,
                    "result": result,
                    "error_code": last.error_code if last else None,
                    "retention_policy": retention,
                    "body_archived": retention not in {"metadata_hash_only", "UNKNOWN"}
                    and continuity,
                    "artifact_hash": (
                        predecessor.artifact_hash if predecessor else last.artifact_hash
                    )
                    if last
                    else None,
                    "predecessor_attempt_id": predecessor.attempt_id if predecessor else None,
                    "response_sha256": http(predecessor or last).get("response_sha256")
                    if last
                    else None,
                }
            )

    runs = {
        r.run_id: r
        for r in session.scalars(select(RunModel))
        if r.topic_id == topic and (run_id is None or r.run_id == run_id)
    }
    records = [
        r
        for r in session.scalars(select(RunRecordModel))
        if r.run_id in runs and included(r.created_at)
    ]
    scoped_runs = {r.run_id: runs[r.run_id] for r in records}
    scan_count = 0
    failed_count = summary["failed"]
    for record in records:
        if record.record_kind == "scan_coverage":
            try:
                scan = json.loads(record.payload_json)
                scan_count += int(scan.get("enumerated_count", 0))
                failed_count += int(scan.get("failed_count", 0))
            except (ValueError, TypeError):
                limits.append(f"Unknown scan coverage record: {record.record_id}")
    # Don't call an unresearched acquisition, valid304 or all-failed collection research NO_CHANGE.
    category = (
        CoverageStatusCategory.CHANGES_CONFIRMED
        if changes
        else CoverageStatusCategory.UNVERIFIED_MATERIALS
        if materials or unknown or collection or records
        else CoverageStatusCategory.NO_NEW_MATERIALS
    )
    coverage = PulseCoverageSummary(
        category=category,
        scanned_sources_count=scan_count,
        ingested_count=len(materials),
        failed_count=failed_count,
        total_runs_count=len(scoped_runs),
        pending_relay_runs=[],
        summary_text="No material is not confirmed no-change; TODOs are suggestions or persisted status only.",
    )
    auth = StateAuthority(workspace)
    try:
        background = auth.get_current_state(as_of_version=version)
    finally:
        auth.close()
    theses = [
        PulseActiveThesis(
            thesis_id=obj.object_id,
            revision=obj.revision,
            statement=obj.payload.get("statement", ""),
            hypothesis=obj.payload.get("hypothesis", ""),
            competing_hypotheses=obj.payload.get("competing_hypotheses", []),
            falsifiers=obj.payload.get("falsifiers", []),
            confidence=obj.confidence,
            validity=obj.validity,
        )
        for obj in background
        if obj.topic_id == topic
        and obj.kind == ObjectKind.THESIS
        and obj.validity == ValidityStatus.ACTIVE
    ]
    questions = [
        PulseActiveQuestion(
            question_id=obj.object_id,
            question_text=obj.payload.get("question_text", ""),
            required_evidence=obj.payload.get("required_evidence", ""),
            trigger_condition=obj.payload.get("trigger_condition", ""),
        )
        for obj in background
        if obj.topic_id == topic
        and obj.kind == ObjectKind.QUESTION
        and obj.validity == ValidityStatus.ACTIVE
    ]
    scoped_objects = {
        (obj.object_id, obj.revision): obj for obj in background if obj.topic_id == topic
    }
    counter = []
    for link in session.scalars(select(CanonicalLinkModel)):
        owner = scoped_objects.get((link.owner_id, link.owner_revision))
        if owner is None or (link.target_id, link.target_revision) not in scoped_objects:
            continue
        for thesis in theses:
            if thesis.thesis_id == link.owner_id and thesis.revision == link.owner_revision:
                if link.relation in {"supports", "depends_on"}:
                    thesis.supporting_claims.append(link.target_id)
                elif link.relation == "contradicts":
                    thesis.counter_claims.append(link.target_id)
        if link.relation == "contradicts":
            counter.append(
                PulseCounterEvidence(
                    owner_id=link.owner_id,
                    target_id=link.target_id,
                    statement=owner.payload.get("statement")
                    or owner.payload.get("extracted_text")
                    or "",
                    locator=owner.payload.get("locator", ""),
                    rationale=link.rationale,
                )
            )
    return PulseReportViewModel(
        header=PulseReportHeader(
            mode=mode,
            topic_id=topic,
            topic_name=topic.replace("-", " ").title(),
            window=window,
            timezone=timezone,
            knowledge_cutoff=knowledge.isoformat(),
            state_version=version,
            build_time=now,
            incremental=True,
            window_start=start.isoformat(),
            window_end=end.isoformat(),
        ),
        coverage=coverage,
        confirmed_changes=changes,
        active_theses=theses,
        open_questions=questions,
        counter_evidence=counter,
        materials=materials,
        unknown_time_materials=unknown,
        research_todos=todos,
        collection_results=collection,
        collection_summary=summary,
        window_limits=limits,
        synthetic_sample_disclaimer=mode == WorkspaceMode.FIXTURE
        or any(s.synthetic for s in session.scalars(select(SourceSnapshotModel))),
    )


def pulse_input(view: PulseReportViewModel) -> tuple[dict[str, Any], str]:
    summary = view.model_dump(mode="json")
    summary["header"].pop("build_time")
    return summary, hashlib.sha256(json.dumps(summary, sort_keys=True).encode()).hexdigest()
