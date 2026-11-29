"""Reporting application service: Daily Pulse generation, caching, and audit viewing."""

from __future__ import annotations

import hashlib
import html
import json
import re
import uuid
from enum import Enum
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlalchemy import select

from irh.application.state_authority import StateAuthority
from irh.application.window_pulse import build_window_pulse, instant, pulse_input
from irh.application.workspace import load_workspace_config
from irh.contracts.canonical import (
    ConfidenceLevel,
    ObjectKind,
    ValidityStatus,
)
from irh.contracts.reporting import (
    CoverageStatusCategory,
    InvestmentBoundary,
    PulseActiveQuestion,
    PulseActiveThesis,
    PulseCognitionChange,
    PulseCounterEvidence,
    PulseCoverageSummary,
    PulseReportHeader,
    PulseReportViewModel,
    ReportBuildResult,
    ReportCorrectionNotice,
)
from irh.domain.common import IdFactory, WorkspaceMode
from irh.infrastructure.persistence.database import create_sqlite_engine, get_session_factory
from irh.infrastructure.persistence.lock import workspace_lock
from irh.infrastructure.persistence.models import (
    ArtifactModel,
    CanonicalLinkModel,
    CanonicalRevisionModel,
    CommitModel,
    ReportBuildModel,
    RunModel,
    RunRecordModel,
    SourceSnapshotModel,
    WorkspaceMetaModel,
)
from irh.ports.clock import Clock, SystemClock


class ReportServiceError(Exception):
    """Base exception for report service operations."""

    pass


class ReportNotFoundError(ReportServiceError):
    """Raised when a report build or file is not found."""

    pass


class ReportService:
    """Service for building and viewing immutable research reports with correction tracking."""

    def __init__(self, workspace_path: Path, clock: Clock | None = None) -> None:
        self.workspace_path = workspace_path
        self.clock = clock or SystemClock()
        self.db_path = workspace_path / "state.sqlite3"
        self.reports_dir = workspace_path / "reports"
        self.reports_dir.mkdir(parents=True, exist_ok=True)
        self.engine = create_sqlite_engine(self.db_path)
        self.session_factory = get_session_factory(self.engine)
        self.template_version = "1.0"

        # Jinja2 environment
        template_dir = Path(__file__).resolve().parent.parent / "resources" / "templates"
        self.jinja_env = Environment(
            loader=FileSystemLoader(template_dir),
            autoescape=select_autoescape(["html", "xml"]),
            trim_blocks=True,
            lstrip_blocks=True,
        )

    def close(self) -> None:
        self.engine.dispose()

    def build_pulse_report(
        self,
        window: str,
        topic_id: str | None = None,
        run_id: str | None = None,
        force: bool = False,
        incremental: bool = False,
        timezone: str = "UTC",
        knowledge_cutoff: str | None = None,
        schedule_id: str | None = None,
    ) -> ReportBuildResult:
        """Build Daily Pulse report for the specified window and state version."""
        ws_config = load_workspace_config(self.workspace_path)
        active_topic_id = topic_id or ws_config.topic_id
        if not incremental and (
            timezone != "UTC" or knowledge_cutoff is not None or schedule_id is not None
        ):
            raise ReportServiceError("timezone/cutoff/schedule require --incremental")
        template_version = "window-1.0" if incremental else self.template_version
        window_summary = None

        # 1-7: Read data in a focused read session
        with self.session_factory() as session:
            if not incremental:
                meta = session.get(WorkspaceMetaModel, ws_config.workspace_id)
                state_version = meta.state_version if meta else 0

                # 1. Compute Coverage Summary
                coverage = self._compute_coverage(session, window)

                # 2. Extract Confirmed Changes for this state version / run
                confirmed_changes = self._extract_confirmed_changes(
                    session, active_topic_id, state_version, run_id
                )

                # Refine coverage category if changes were confirmed
                if (
                    confirmed_changes
                    and coverage.category != CoverageStatusCategory.CHANGES_CONFIRMED
                ):
                    coverage.category = CoverageStatusCategory.CHANGES_CONFIRMED

                # 3. Extract Active Theses, Counter-Evidence and Questions
                active_theses = self._extract_active_theses(session, active_topic_id)
                counter_evidence = self._extract_counter_evidence(session, active_topic_id)
                open_questions = self._extract_open_questions(session, active_topic_id)

                # 4. Check for synthetic snapshots
                has_synthetic = (
                    ws_config.mode == WorkspaceMode.FIXTURE
                    or self._has_synthetic_snapshots(session)
                )

                # 5. Build ViewModel
                header = PulseReportHeader(
                    mode=ws_config.mode,
                    topic_id=active_topic_id,
                    topic_name=ws_config.topic_id.replace("-", " ").title(),
                    window=window,
                    timezone="UTC",
                    knowledge_cutoff=self.clock.now_iso(),
                    state_version=state_version,
                    build_time=self.clock.now_iso(),
                )

                view_model = PulseReportViewModel(
                    header=header,
                    coverage=coverage,
                    confirmed_changes=confirmed_changes,
                    investment_boundary=InvestmentBoundary(),
                    active_theses=active_theses,
                    counter_evidence=counter_evidence,
                    open_questions=open_questions,
                    synthetic_sample_disclaimer=has_synthetic,
                    offline_boundary_disclaimer=True,
                )

                # 6. Compute deterministic input_hash
                input_summary = {
                    "topic_id": active_topic_id,
                    "window": window,
                    "run_id": run_id,
                    "state_version": state_version,
                    "category": coverage.category.value,
                    "changes": [f"{c.object_id}:r{c.revision}" for c in confirmed_changes],
                    "active_theses": [f"{t.thesis_id}:r{t.revision}" for t in active_theses],
                    "mode": ws_config.mode.value,
                }
                input_hash = hashlib.sha256(
                    json.dumps(input_summary, sort_keys=True).encode("utf-8")
                ).hexdigest()
            if incremental:
                try:
                    view_model = build_window_pulse(
                        session,
                        self.workspace_path,
                        topic=active_topic_id,
                        workspace_topic=ws_config.topic_id,
                        mode=ws_config.mode,
                        window=window,
                        timezone=timezone,
                        cutoff=knowledge_cutoff,
                        now=self.clock.now_iso(),
                        run_id=run_id,
                        schedule_id=schedule_id,
                        extract_changes=lambda commit, cutoff: self._extract_confirmed_changes(
                            session,
                            active_topic_id,
                            commit.state_version,
                            commit_id=commit.commit_id,
                            cutoff=cutoff,
                        ),
                    )
                except ValueError as exc:
                    raise ReportServiceError(str(exc)) from exc
                state_version = view_model.header.state_version
                has_synthetic = view_model.synthetic_sample_disclaimer
                window_summary, input_hash = pulse_input(view_model)
                input_hash = hashlib.sha256(
                    json.dumps(
                        {"view": window_summary, "run": run_id, "schedule": schedule_id},
                        sort_keys=True,
                    ).encode()
                ).hexdigest()

            # 7. Check idempotency / caching
            if not force:
                existing_stmt = select(ReportBuildModel).where(
                    ReportBuildModel.input_hash == input_hash,
                    ReportBuildModel.template_version == template_version,
                    ReportBuildModel.status == "SUCCESS",
                )
                existing_build = session.execute(existing_stmt).scalars().first()
                if existing_build:
                    artifact_file = self.reports_dir / f"pulse_{existing_build.build_id}.md"
                    if artifact_file.exists():
                        if (
                            incremental
                            and hashlib.sha256(artifact_file.read_bytes()).hexdigest()
                            != existing_build.artifact_hash
                        ):
                            raise ReportServiceError("cached immutable report hash mismatch")
                        return ReportBuildResult(
                            build_id=existing_build.build_id,
                            run_id=existing_build.run_id,
                            topic_id=existing_build.topic_id,
                            window=existing_build.window,
                            state_version=existing_build.state_version,
                            input_hash=existing_build.input_hash,
                            template_version=existing_build.template_version,
                            artifact_hash=existing_build.artifact_hash,
                            artifact_path=str(artifact_file),
                            status="SUCCESS",
                            reused_existing=True,
                            window_summary=window_summary,
                        )

        # 8. Render Report Artifact outside read session
        build_id = IdFactory.make_id(
            ws_config.mode, seed=f"pulse-{input_hash[:12]}-{state_version}"
        )
        if incremental:
            build_id = f"pulse-{uuid.uuid4().hex}"
        template = self.jinja_env.get_template("daily_pulse.md.j2")

        try:
            render_data = view_model.model_dump()
            if incremental:
                render_data = _safe_markdown_data(render_data)
                render_data["build_id"] = build_id
            rendered_md = template.render(render_data)
            artifact_hash = hashlib.sha256(rendered_md.encode("utf-8")).hexdigest()
            artifact_file = self.reports_dir / f"pulse_{build_id}.md"
            artifact_file.write_text(rendered_md, encoding="utf-8")

            with workspace_lock(self.workspace_path):
                with self.session_factory() as write_session:
                    build_row = ReportBuildModel(
                        build_id=build_id,
                        run_id=run_id,
                        topic_id=active_topic_id,
                        window=window,
                        state_version=state_version,
                        input_hash=input_hash,
                        template_version=template_version,
                        artifact_hash=artifact_hash,
                        status="SUCCESS",
                    )
                    write_session.merge(build_row)

                    # Register report artifact for complete artifact closure & backup/restore
                    rel_report_path = f"reports/pulse_{build_id}.md"
                    art_row = ArtifactModel(
                        sha256=artifact_hash,
                        relative_path=rel_report_path,
                        byte_size=len(rendered_md.encode("utf-8")),
                        media_type="text/markdown",
                        synthetic=has_synthetic,
                        created_at=self.clock.now_iso(),
                    )
                    write_session.merge(art_row)
                    write_session.commit()

            return ReportBuildResult(
                build_id=build_id,
                run_id=run_id,
                topic_id=active_topic_id,
                window=window,
                state_version=state_version,
                input_hash=input_hash,
                template_version=template_version,
                artifact_hash=artifact_hash,
                artifact_path=str(artifact_file),
                status="SUCCESS",
                reused_existing=False,
                window_summary=window_summary,
            )

        except Exception as exc:
            with workspace_lock(self.workspace_path):
                with self.session_factory() as write_session:
                    fail_row = ReportBuildModel(
                        build_id=build_id,
                        run_id=run_id,
                        topic_id=active_topic_id,
                        window=window,
                        state_version=state_version,
                        input_hash=input_hash,
                        template_version=template_version,
                        artifact_hash="",
                        status="FAILED",
                    )
                    write_session.merge(fail_row)
                    write_session.commit()
            raise ReportServiceError(f"Report rendering failed: {exc}") from exc

    def view_report(self, build_id: str) -> tuple[str, ReportCorrectionNotice | None]:
        """View immutable report artifact prepended with dynamic correction alert if state has moved."""
        with self.session_factory() as session:
            build = session.get(ReportBuildModel, build_id)
            if build is None:
                raise ReportNotFoundError(f"Report build '{build_id}' not found in database.")

            artifact_path = self.reports_dir / f"pulse_{build_id}.md"
            if not artifact_path.exists():
                raise ReportNotFoundError(
                    f"Report artifact file for '{build_id}' not found on disk."
                )

            raw_content = artifact_path.read_text(encoding="utf-8")

            ws_config = load_workspace_config(self.workspace_path)
            meta = session.get(WorkspaceMetaModel, ws_config.workspace_id)
            current_state_ver = meta.state_version if meta else 0

            # If state has progressed, check for any subsequent retractions or invalidations
            if current_state_ver <= build.state_version:
                return raw_content, None

            # Detect referenced object IDs in markdown
            referenced_ids = set(
                re.findall(
                    r"`([a-zA-Z0-9_.:-]+)`",
                    raw_content,
                )
            )
            if not referenced_ids:
                return raw_content, None

            auth = StateAuthority(self.workspace_path, clock=self.clock)
            try:
                current_state = auth.get_current_state()
            finally:
                auth.close()

            current_by_id = {obj.object_id: obj for obj in current_state}

            retracted: list[dict[str, Any]] = []
            needs_review: list[dict[str, Any]] = []
            superseded: list[dict[str, Any]] = []

            for ref_id in sorted(referenced_ids):
                curr_obj = current_by_id.get(ref_id)
                if curr_obj is None:
                    continue

                if curr_obj.validity == ValidityStatus.RETRACTED:
                    retracted.append(
                        {
                            "object_id": ref_id,
                            "revision": curr_obj.revision,
                            "kind": curr_obj.kind.value,
                            "reason": curr_obj.retraction_reason
                            or "Retracted without explicit reason",
                        }
                    )
                elif curr_obj.validity == ValidityStatus.NEEDS_REVIEW:
                    needs_review.append(
                        {
                            "object_id": ref_id,
                            "revision": curr_obj.revision,
                            "kind": curr_obj.kind.value,
                            "reason": curr_obj.retraction_reason
                            or "Flagged as needs review due to dependency changes",
                        }
                    )
                elif curr_obj.validity == ValidityStatus.SUPERSEDED:
                    superseded.append(
                        {
                            "object_id": ref_id,
                            "revision": curr_obj.revision,
                            "kind": curr_obj.kind.value,
                            "superseded_by": curr_obj.superseded_by,
                        }
                    )

            if not (retracted or needs_review or superseded):
                return raw_content, None

            notice = ReportCorrectionNotice(
                build_id=build_id,
                build_state_version=build.state_version,
                current_state_version=current_state_ver,
                retracted_objects=retracted,
                needs_review_objects=needs_review,
                superseded_objects=superseded,
            )

            # Generate prominent correction alert banner
            banner_lines = [
                "> [!WARNING]",
                f"> **【历史报告更正警示】** (POST-PUBLICATION CORRECTION NOTICE) (报告基准版本: `v{build.state_version}` → 当前状态版本: `v{current_state_ver}`)",
                "> 本报告引用的以下认知对象在后续研究周期中已被更正、撤回或重评：",
            ]
            for r in retracted:
                banner_lines.append(
                    f"> - ❌ **`{r['object_id']}`** (`{r['kind']}` r{r['revision']}): 已撤回 (原因: {r['reason']})"
                )
            for nr in needs_review:
                banner_lines.append(
                    f"> - ⚠️ **`{nr['object_id']}`** (`{nr['kind']}` r{nr['revision']}): 需重评 / NEEDS_REVIEW (原因: {nr['reason']})"
                )
            for sp in superseded:
                banner_lines.append(
                    f"> - 🔄 **`{sp['object_id']}`** (`{sp['kind']}` r{sp['revision']}): 已被替代为 `{sp['superseded_by']}`"
                )

            banner_lines.append("")
            corrected_content = "\n".join(banner_lines) + "\n" + raw_content
            return corrected_content, notice

    def _compute_coverage(self, session: Any, window: str) -> PulseCoverageSummary:
        """Compute scan and ingest coverage within the given window."""
        scan_records = (
            session.execute(
                select(RunRecordModel).where(RunRecordModel.record_kind == "scan_coverage")
            )
            .scalars()
            .all()
        )
        snapshots = session.execute(select(SourceSnapshotModel)).scalars().all()
        runs = session.execute(select(RunModel)).scalars().all()

        scanned_count = 0
        ingested_count = 0
        failed_count = 0
        for s in scan_records:
            try:
                data = json.loads(s.payload_json)
                scanned_count += data.get("enumerated_count", 0)
                ingested_count += data.get("successful_count", 0)
                failed_count += data.get("failed_count", 0)
            except Exception:
                pass

        pending_runs = [r.run_id for r in runs if r.lifecycle == "WAITING"]

        if not scan_records and not snapshots:
            category = CoverageStatusCategory.NO_NEW_MATERIALS
        elif any(r.wait_reason == "NEEDS_REVIEW" or r.lifecycle == "WAITING" for r in runs):
            category = CoverageStatusCategory.UNVERIFIED_MATERIALS
        elif any(r.commit_disposition == "no_change" for r in runs) and not any(
            r.commit_disposition == "committed" for r in runs
        ):
            category = CoverageStatusCategory.RESEARCHED_NO_CHANGE
        elif any(r.commit_disposition == "committed" for r in runs):
            category = CoverageStatusCategory.CHANGES_CONFIRMED
        else:
            category = CoverageStatusCategory.RESEARCHED_NO_CHANGE

        return PulseCoverageSummary(
            category=category,
            scanned_sources_count=scanned_count,
            ingested_count=ingested_count or len(snapshots),
            failed_count=failed_count,
            total_runs_count=len(runs),
            pending_relay_runs=pending_runs,
        )

    def _extract_confirmed_changes(
        self,
        session: Any,
        topic_id: str,
        state_version: int,
        run_id: str | None = None,
        commit_id: str | None = None,
        cutoff: str | None = None,
    ) -> list[PulseCognitionChange]:
        """Extract changes confirmed in the current state version or specified run."""
        if state_version == 0:
            return []

        # A report associated with a run must render that run's committed changes,
        # even if the workspace has advanced since.  An aggregate Pulse (no run ID)
        # intentionally remains scoped to the latest state version.
        if commit_id is not None:
            commit_stmt = select(CommitModel).where(CommitModel.commit_id == commit_id)
        elif run_id is None:
            commit_stmt = select(CommitModel).where(CommitModel.state_version == state_version)
        else:
            commit_stmt = (
                select(CommitModel)
                .where(CommitModel.run_id == run_id)
                .order_by(CommitModel.state_version.desc())
            )
        commit = session.execute(commit_stmt).scalars().first()
        if not commit:
            return []

        exec_payload: dict[str, Any] | None = None
        if commit.run_id:
            exec_records = (
                session.execute(
                    select(RunRecordModel)
                    .where(
                        RunRecordModel.run_id == commit.run_id,
                        RunRecordModel.record_kind == "executor_result",
                    )
                    .order_by(RunRecordModel.attempt_no.desc())
                )
                .scalars()
                .all()
            )
            cutoff_time = instant(cutoff)
            exec_rec = next(
                (
                    record
                    for record in exec_records
                    if cutoff is None
                    or (
                        (created := instant(record.created_at)) is not None
                        and cutoff_time is not None
                        and created <= cutoff_time
                    )
                ),
                None,
            )
            if exec_rec and exec_rec.payload_json:
                try:
                    exec_payload = json.loads(exec_rec.payload_json)
                except Exception:
                    exec_payload = None

        rev_stmt = select(CanonicalRevisionModel).where(
            CanonicalRevisionModel.commit_id == commit.commit_id,
            CanonicalRevisionModel.topic_id == topic_id,
        )
        revs = session.execute(rev_stmt).scalars().all()

        changes: list[PulseCognitionChange] = []
        for r in revs:
            payload = json.loads(r.payload_json)
            statement = (
                payload.get("statement")
                or payload.get("extracted_text")
                or payload.get("raw_text")
                or payload.get("question_text")
                or payload.get("hypothesis")
                or ""
            )

            # Determine change_kind
            if r.validity == ValidityStatus.RETRACTED.value:
                ch_kind = "RETRACTED"
            elif r.validity == ValidityStatus.NEEDS_REVIEW.value:
                ch_kind = "NEEDS_REVIEW"
            elif r.validity == ValidityStatus.SUPERSEDED.value:
                ch_kind = "SUPERSEDED"
            elif r.revision == 1:
                ch_kind = "NEW"
            else:
                ch_kind = "UPDATED"

            # Locators from links
            locators: list[str] = []
            link_stmt = select(CanonicalLinkModel).where(
                CanonicalLinkModel.owner_id == r.object_id,
                CanonicalLinkModel.owner_revision == r.revision,
            )
            links = session.execute(link_stmt).scalars().all()
            for lnk in links:
                target_stmt = select(CanonicalRevisionModel).where(
                    CanonicalRevisionModel.object_id == lnk.target_id,
                    CanonicalRevisionModel.revision == lnk.target_revision,
                )
                tgt = session.execute(target_stmt).scalars().first()
                if tgt and tgt.kind == ObjectKind.EVIDENCE.value:
                    tgt_payload = json.loads(tgt.payload_json)
                    loc = tgt_payload.get("locator")
                    snp_id = tgt_payload.get("snapshot_id")
                    parts = []
                    if snp_id:
                        snp_row = session.get(SourceSnapshotModel, snp_id)
                        if snp_row and snp_row.source_id:
                            parts.append(f"source: {snp_row.source_id}")
                        else:
                            snp_rev_row = (
                                session.execute(
                                    select(CanonicalRevisionModel).where(
                                        CanonicalRevisionModel.object_id == snp_id
                                    )
                                )
                                .scalars()
                                .first()
                            )
                            if snp_rev_row:
                                try:
                                    src_id_val = json.loads(snp_rev_row.payload_json).get(
                                        "source_id", ""
                                    )
                                    if src_id_val:
                                        parts.append(f"source: {src_id_val}")
                                except Exception:
                                    pass
                        parts.append(f"snapshot: {snp_id}")
                    if loc:
                        parts.append(f"locator: {loc}")
                    if parts:
                        locators.append(f"{tgt.object_id} -> " + " | ".join(parts))
                    elif loc:
                        locators.append(f"{tgt.object_id} -> {loc}")

            # Fallback to persistent citations from executor result if no link locators
            if not locators and exec_payload:
                for prop_clm in exec_payload.get("proposed_claims", []):
                    if prop_clm.get("claim_id") == r.object_id:
                        for cit in prop_clm.get("citations", []):
                            src_val = cit.get("source_id", "")
                            snp_val = cit.get("snapshot_id", "")
                            loc_val = cit.get("locator", "")
                            parts = []
                            if src_val:
                                parts.append(f"source: {src_val}")
                            if snp_val:
                                parts.append(f"snapshot: {snp_val}")
                            if loc_val:
                                parts.append(f"locator: {loc_val}")
                            if parts:
                                locators.append(" | ".join(parts))

            # If revision is EVIDENCE itself, extract its own locator
            if not locators and r.kind == ObjectKind.EVIDENCE.value:
                ev_payload = json.loads(r.payload_json)
                snp_id = ev_payload.get("snapshot_id", "")
                loc_val = ev_payload.get("locator", "")
                parts = []
                if snp_id:
                    snp_row = session.get(SourceSnapshotModel, snp_id)
                    if snp_row and snp_row.source_id:
                        parts.append(f"source: {snp_row.source_id}")
                    parts.append(f"snapshot: {snp_id}")
                if loc_val:
                    parts.append(f"locator: {loc_val}")
                if parts:
                    locators.append(" | ".join(parts))

            changes.append(
                PulseCognitionChange(
                    object_id=r.object_id,
                    revision=r.revision,
                    kind=ObjectKind(r.kind),
                    change_kind=ch_kind,
                    statement=statement,
                    old_confidence=None,
                    new_confidence=ConfidenceLevel(r.confidence),
                    old_validity=None,
                    new_validity=ValidityStatus(r.validity),
                    supporting_evidence_locators=locators,
                    rationale=r.retraction_reason or "",
                )
            )

        return changes

    def _extract_active_theses(self, session: Any, topic_id: str) -> list[PulseActiveThesis]:
        """Extract active theses held in current state."""
        auth = StateAuthority(self.workspace_path, clock=self.clock)
        try:
            current_state = auth.get_current_state()
        finally:
            auth.close()

        theses: list[PulseActiveThesis] = []
        for obj in current_state:
            if obj.kind == ObjectKind.THESIS and obj.topic_id == topic_id:
                p = obj.payload
                # Find links for supporting/contradicting claims
                link_stmt = select(CanonicalLinkModel).where(
                    CanonicalLinkModel.owner_id == obj.object_id,
                    CanonicalLinkModel.owner_revision == obj.revision,
                )
                links = session.execute(link_stmt).scalars().all()
                supporting = [
                    lnk.target_id for lnk in links if lnk.relation in ("supports", "depends_on")
                ]
                counter = [lnk.target_id for lnk in links if lnk.relation == "contradicts"]

                theses.append(
                    PulseActiveThesis(
                        thesis_id=obj.object_id,
                        revision=obj.revision,
                        statement=p.get("statement", ""),
                        hypothesis=p.get("hypothesis", ""),
                        competing_hypotheses=p.get("competing_hypotheses", []),
                        falsifiers=p.get("falsifiers", []),
                        confidence=obj.confidence,
                        validity=obj.validity,
                        supporting_claims=supporting,
                        counter_claims=counter,
                    )
                )
        return theses

    def _extract_counter_evidence(self, session: Any, topic_id: str) -> list[PulseCounterEvidence]:
        """Extract explicit counter-evidence links in current state."""
        stmt = select(CanonicalLinkModel).where(CanonicalLinkModel.relation == "contradicts")
        links = session.execute(stmt).scalars().all()

        counter_list: list[PulseCounterEvidence] = []
        for lnk in links:
            owner_stmt = select(CanonicalRevisionModel).where(
                CanonicalRevisionModel.object_id == lnk.owner_id,
                CanonicalRevisionModel.revision == lnk.owner_revision,
            )
            owner_rev = session.execute(owner_stmt).scalars().first()
            if owner_rev:
                p = json.loads(owner_rev.payload_json)
                stmt_text = p.get("statement") or p.get("extracted_text") or ""
                loc = p.get("locator") or ""
                counter_list.append(
                    PulseCounterEvidence(
                        owner_id=lnk.owner_id,
                        target_id=lnk.target_id,
                        statement=stmt_text,
                        locator=loc,
                        rationale=lnk.rationale,
                    )
                )
        return counter_list

    def _extract_open_questions(self, session: Any, topic_id: str) -> list[PulseActiveQuestion]:
        """Extract active research questions from current state."""
        auth = StateAuthority(self.workspace_path, clock=self.clock)
        try:
            current_state = auth.get_current_state()
        finally:
            auth.close()

        questions: list[PulseActiveQuestion] = []
        for obj in current_state:
            if obj.kind == ObjectKind.QUESTION and obj.validity == ValidityStatus.ACTIVE:
                p = obj.payload
                questions.append(
                    PulseActiveQuestion(
                        question_id=obj.object_id,
                        question_text=p.get("question_text", ""),
                        required_evidence=p.get("required_evidence", ""),
                        trigger_condition=p.get("trigger_condition", ""),
                    )
                )
        return questions

    def _has_synthetic_snapshots(self, session: Any) -> bool:
        """Check if any snapshots in workspace are synthetic."""
        stmt = select(CanonicalRevisionModel).where(
            CanonicalRevisionModel.kind == ObjectKind.SOURCE_SNAPSHOT.value
        )
        revs = session.execute(stmt).scalars().all()
        for r in revs:
            p = json.loads(r.payload_json)
            if p.get("synthetic", False):
                return True
        return False


def _safe_markdown_data(value: Any) -> Any:
    """Neutralize source-controlled HTML, links, table cells and code delimiters."""
    if isinstance(value, Enum):
        return value
    if isinstance(value, str):
        escaped = html.escape(value, quote=True)
        for char, entity in (("[", "&#91;"), ("]", "&#93;"), ("|", "&#124;"), ("`", "&#96;")):
            escaped = escaped.replace(char, entity)
        return escaped.replace("\n", " ").replace("\r", " ")
    if isinstance(value, list):
        return [_safe_markdown_data(item) for item in value]
    if isinstance(value, dict):
        return {key: _safe_markdown_data(item) for key, item in value.items()}
    return value
