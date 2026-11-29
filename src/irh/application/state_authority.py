"""State Authority: transactional commit engine, idempotency, and retraction closure."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, select, update
from sqlalchemy.orm import Session

from irh.application.failure_attribution import append_failure_signal
from irh.application.workspace import load_workspace_config
from irh.contracts.canonical import (
    CanonicalLink,
    CanonicalRevision,
    ConfidenceLevel,
    LinkRelation,
    ObjectKind,
    ValidityStatus,
)
from irh.contracts.diff import (
    CommitDisposition,
    CommitOutcome,
    CreateRevisionOp,
    DiffOperation,
    RetractOp,
    StateDiff,
    SupersedeOp,
)
from irh.contracts.explain import ExplainEvidence, ExplainLink, ExplainNode
from irh.domain.common import IdFactory, NumericFact, TemporalValue, WorkspaceMode
from irh.domain.failpoints import trigger_failpoint
from irh.infrastructure.persistence.database import create_sqlite_engine, get_session_factory
from irh.infrastructure.persistence.lock import workspace_lock
from irh.infrastructure.persistence.models import (
    CanonicalLinkModel,
    CanonicalRevisionModel,
    CommitModel,
    CommitOutcomeModel,
    RunModel,
    RunRecordModel,
    WorkspaceMetaModel,
)
from irh.ports.clock import Clock, SystemClock


class StateAuthorityError(Exception):
    """Base exception for State Authority operations."""

    pass


class IdempotencyKeyConflictError(StateAuthorityError):
    """Raised when an idempotency key is reused with a different diff hash."""

    pass


class StateConflictError(StateAuthorityError):
    """Raised when base_state_version does not match current state version."""

    pass


class StateAuthority:
    """Canonical State Authority managing typed diff commits, CAS versioning and history."""

    def __init__(
        self, workspace_path: Path, clock: Clock | None = None, *, engine: Engine | None = None
    ) -> None:
        self.workspace_path = workspace_path
        self.clock = clock or SystemClock()
        self.db_path = workspace_path / "state.sqlite3"
        self._owns_engine = engine is None
        self.engine = engine if engine is not None else create_sqlite_engine(self.db_path)
        self.session_factory = get_session_factory(self.engine)

    def close(self) -> None:
        if self._owns_engine:
            self.engine.dispose()

    def submit_diff(
        self,
        diff: StateDiff,
        run_id: str | None = None,
        *,
        precondition: Callable[[Session, CommitOutcomeModel | None], None] | None = None,
    ) -> CommitOutcome:
        """Submit a StateDiff for atomic validation and commit under exclusive lock."""
        with workspace_lock(self.workspace_path):
            ws_config = load_workspace_config(self.workspace_path)
            diff_hash = diff.canonical_hash()

            with self.session_factory() as session:
                if precondition is not None:
                    # The controlled public workflow rechecks its inputs inside
                    # this transaction, not in an unlocked CLI pre-read.
                    session.connection(execution_options={"irh_immediate_transaction": True})
                # 1. Idempotency check
                existing_outcome = session.get(CommitOutcomeModel, diff.idempotency_key)
                if precondition is not None:
                    precondition(session, existing_outcome)
                if existing_outcome is not None:
                    if existing_outcome.diff_hash == diff_hash:
                        return CommitOutcome(
                            idempotency_key=existing_outcome.idempotency_key,
                            diff_hash=existing_outcome.diff_hash,
                            disposition=CommitDisposition(existing_outcome.disposition),
                            commit_id=existing_outcome.commit_id,
                            resulting_state_version=existing_outcome.resulting_state_version,
                            reason=existing_outcome.reason,
                        )
                    else:
                        raise IdempotencyKeyConflictError(
                            f"Idempotency key '{diff.idempotency_key}' was previously used with a different diff hash."
                        )

                # 1.5 Simulated capability guardrail
                if diff.simulated and ws_config.mode != WorkspaceMode.FIXTURE:
                    return CommitOutcome(
                        idempotency_key=diff.idempotency_key,
                        diff_hash=diff_hash,
                        disposition=CommitDisposition.REJECTED,
                        reason="Simulated result diff cannot be committed to a non-fixture workspace.",
                    )

                # 2. Empty diff handling (NO_CHANGE)
                if not diff.operations:
                    meta = session.get(WorkspaceMetaModel, ws_config.workspace_id)
                    current_ver = meta.state_version if meta else 0
                    if current_ver == diff.base_state_version:
                        outcome_row = CommitOutcomeModel(
                            idempotency_key=diff.idempotency_key,
                            diff_hash=diff_hash,
                            disposition=CommitDisposition.NO_CHANGE.value,
                            commit_id=None,
                            resulting_state_version=current_ver,
                            reason=diff.reason or "No operations in diff",
                        )
                        session.add(outcome_row)
                        session.commit()
                        return CommitOutcome(
                            idempotency_key=diff.idempotency_key,
                            diff_hash=diff_hash,
                            disposition=CommitDisposition.NO_CHANGE,
                            resulting_state_version=current_ver,
                            reason=outcome_row.reason,
                        )
                    else:
                        reason = (
                            f"Base state version mismatch: expected {diff.base_state_version}, "
                            f"current {current_ver}"
                        )
                        evidence_record_id = self._record_conflict_signal(
                            session,
                            run_id=run_id,
                            expected_version=diff.base_state_version,
                            actual_version=current_ver,
                            reason_code="base_state_version_mismatch",
                        )
                        if evidence_record_id is not None:
                            session.commit()
                        return CommitOutcome(
                            idempotency_key=diff.idempotency_key,
                            diff_hash=diff_hash,
                            disposition=CommitDisposition.CONFLICT,
                            resulting_state_version=current_ver,
                            reason=reason,
                            run_record_id=evidence_record_id,
                        )

                # 3. Transactional CAS commit
                meta_stmt = (
                    update(WorkspaceMetaModel)
                    .where(
                        WorkspaceMetaModel.workspace_id == ws_config.workspace_id,
                        WorkspaceMetaModel.state_version == diff.base_state_version,
                    )
                    .values(state_version=WorkspaceMetaModel.state_version + 1)
                )
                res = session.execute(meta_stmt)
                rowcount = getattr(res, "rowcount", 0)
                if rowcount != 1:
                    session.rollback()
                    meta = session.get(WorkspaceMetaModel, ws_config.workspace_id)
                    actual_ver = meta.state_version if meta else 0
                    evidence_record_id = self._record_conflict_signal(
                        session,
                        run_id=run_id,
                        expected_version=diff.base_state_version,
                        actual_version=actual_ver,
                        reason_code="state_version_cas_failed",
                    )
                    if evidence_record_id is not None:
                        session.commit()
                    return CommitOutcome(
                        idempotency_key=diff.idempotency_key,
                        diff_hash=diff_hash,
                        disposition=CommitDisposition.CONFLICT,
                        reason=f"State version CAS failure: base {diff.base_state_version} does not match current state version",
                        resulting_state_version=actual_ver,
                        run_record_id=evidence_record_id,
                    )

                new_state_version = diff.base_state_version + 1
                commit_id = IdFactory.make_id(ws_config.mode, seed=f"commit-{new_state_version}")

                commit_row = CommitModel(
                    commit_id=commit_id,
                    state_version=new_state_version,
                    parent_version=diff.base_state_version,
                    proposal_id=diff.diff_id,
                    run_id=run_id,
                    policy_id=diff.policy_version,
                    committed_at=self.clock.now_iso(),
                )
                session.add(commit_row)
                session.flush()

                # Process operations: Pass 1 - Revisions
                pending_links: list[CanonicalLink] = []
                for op in diff.operations:
                    self._apply_revision_operation(session, commit_id, op, pending_links)
                session.flush()

                # Process operations: Pass 2 - Links (after all revisions exist)
                for link in pending_links:
                    link_row = CanonicalLinkModel(
                        owner_id=link.owner_id,
                        owner_revision=link.owner_revision,
                        target_id=link.target_id,
                        target_revision=link.target_revision,
                        relation=link.relation.value,
                        rationale=link.rationale,
                        qa_record_id=link.qa_record_id,
                    )
                    session.add(link_row)
                session.flush()

                # Record outcome
                outcome_row = CommitOutcomeModel(
                    idempotency_key=diff.idempotency_key,
                    diff_hash=diff_hash,
                    disposition=CommitDisposition.COMMITTED.value,
                    commit_id=commit_id,
                    resulting_state_version=new_state_version,
                    reason=diff.reason,
                )
                session.add(outcome_row)

                # Failpoint right before database transaction commit
                trigger_failpoint("before_commit")

                session.commit()

                # Failpoint right after commit but before response return
                trigger_failpoint("after_commit_before_response")

                return CommitOutcome(
                    idempotency_key=diff.idempotency_key,
                    diff_hash=diff_hash,
                    disposition=CommitDisposition.COMMITTED,
                    commit_id=commit_id,
                    resulting_state_version=new_state_version,
                    reason=diff.reason,
                )

    def _record_conflict_signal(
        self,
        session: Any,
        *,
        run_id: str | None,
        expected_version: int,
        actual_version: int,
        reason_code: str,
    ) -> str | None:
        if run_id is None or session.get(RunModel, run_id) is None:
            return None
        ws_config = load_workspace_config(self.workspace_path)
        return append_failure_signal(
            session,
            run_id=run_id,
            record_kind="state_conflict",
            stage="COMMIT",
            payload={
                "outcome": "conflict",
                "reason_code": reason_code,
                "expected_state_version": expected_version,
                "actual_state_version": actual_version,
                "message": (
                    f"Expected base state version {expected_version}, but current version "
                    f"is {actual_version}."
                ),
            },
            mode=ws_config.mode,
            created_at=self.clock.now_iso(),
        )

    def _apply_revision_operation(
        self,
        session: Any,
        commit_id: str,
        op: DiffOperation,
        pending_links: list[CanonicalLink],
    ) -> None:
        """Apply a single diff operation to create/update revisions."""
        if isinstance(op, CreateRevisionOp):
            rev = op.revision
            rev_row = CanonicalRevisionModel(
                object_id=rev.object_id,
                revision=rev.revision,
                kind=rev.kind.value,
                topic_id=rev.topic_id,
                commit_id=commit_id,
                validity=rev.validity.value,
                confidence=rev.confidence.value,
                superseded_by=rev.superseded_by,
                retraction_reason=rev.retraction_reason,
                payload_json=json.dumps(rev.payload, sort_keys=True),
                search_text=rev.search_text,
            )
            session.add(rev_row)
            pending_links.extend(op.links)

        elif isinstance(op, RetractOp):
            # Fetch latest revision of the object
            stmt = (
                select(CanonicalRevisionModel)
                .where(CanonicalRevisionModel.object_id == op.object_id)
                .order_by(CanonicalRevisionModel.revision.desc())
            )
            latest = session.execute(stmt).scalars().first()
            if latest is None:
                raise StateAuthorityError(f"Cannot retract non-existent object '{op.object_id}'")
            if op.target_revision != latest.revision:
                raise StateAuthorityError(
                    f"Cannot retract '{op.object_id}' revision {op.target_revision}: "
                    f"latest revision is {latest.revision}."
                )
            if latest.validity == ValidityStatus.RETRACTED.value:
                raise StateAuthorityError(
                    f"Object '{op.object_id}' is already retracted at revision {latest.revision}."
                )

            next_revision = latest.revision + 1
            retract_row = CanonicalRevisionModel(
                object_id=op.object_id,
                revision=next_revision,
                kind=latest.kind,
                topic_id=latest.topic_id,
                commit_id=commit_id,
                validity=ValidityStatus.RETRACTED.value,
                confidence=ConfidenceLevel.UNKNOWN.value,
                superseded_by=None,
                retraction_reason=op.reason,
                payload_json=latest.payload_json,
                search_text=latest.search_text,
            )
            session.add(retract_row)

        elif isinstance(op, SupersedeOp):
            stmt = (
                select(CanonicalRevisionModel)
                .where(CanonicalRevisionModel.object_id == op.object_id)
                .order_by(CanonicalRevisionModel.revision.desc())
            )
            latest = session.execute(stmt).scalars().first()
            if latest is None:
                raise StateAuthorityError(f"Cannot supersede non-existent object '{op.object_id}'")

            next_revision = latest.revision + 1
            supersede_row = CanonicalRevisionModel(
                object_id=op.object_id,
                revision=next_revision,
                kind=latest.kind,
                topic_id=latest.topic_id,
                commit_id=commit_id,
                validity=ValidityStatus.SUPERSEDED.value,
                confidence=latest.confidence,
                superseded_by=op.new_object_id,
                retraction_reason=op.reason,
                payload_json=latest.payload_json,
                search_text=latest.search_text,
            )
            session.add(supersede_row)

    def get_current_state_version(self) -> int:
        """Return the current workspace canonical state version."""
        ws_config = load_workspace_config(self.workspace_path)
        with self.session_factory() as session:
            meta = session.get(WorkspaceMetaModel, ws_config.workspace_id)
            return meta.state_version if meta else 0

    def retract_revision(
        self,
        object_id: str,
        reason: str = "Retracted by authority",
        revision: int | None = None,
        run_id: str | None = None,
    ) -> CommitOutcome:
        """Retract a canonical object revision."""
        ws_config = load_workspace_config(self.workspace_path)
        curr_state = self.get_current_state()
        matches = [o for o in curr_state if o.object_id == object_id]
        target_rev = revision if revision is not None else (matches[0].revision if matches else 1)
        current_ver = self.get_current_state_version()
        diff = StateDiff(
            diff_id=IdFactory.make_id(
                ws_config.mode, seed=f"diff-retract-{object_id}-{self.clock.now_iso()}"
            ),
            topic_id=ws_config.topic_id,
            base_state_version=current_ver,
            policy_version=ws_config.policy_name,
            idempotency_key=f"idemp-retract-{object_id}-{current_ver}",
            operations=[
                RetractOp(
                    object_id=object_id,
                    target_revision=target_rev,
                    reason=reason,
                )
            ],
            reason=f"Retraction of {object_id} rev {target_rev}",
        )
        return self.submit_diff(diff, run_id=run_id)

    def get_current_state(self, as_of_version: int | None = None) -> list[CanonicalRevision]:
        """Retrieve canonical objects as of a given state_version (or latest if None)."""
        with self.session_factory() as session:
            # Subquery: get max revision for each object_id within state_version <= as_of_version
            if as_of_version is not None:
                stmt = (
                    select(CanonicalRevisionModel)
                    .join(CommitModel, CanonicalRevisionModel.commit_id == CommitModel.commit_id)
                    .where(CommitModel.state_version <= as_of_version)
                    .order_by(
                        CanonicalRevisionModel.object_id, CanonicalRevisionModel.revision.desc()
                    )
                )
            else:
                stmt = select(CanonicalRevisionModel).order_by(
                    CanonicalRevisionModel.object_id, CanonicalRevisionModel.revision.desc()
                )

            all_revs = session.execute(stmt).scalars().all()
            # Pick latest revision per object_id
            seen_objects: set[str] = set()
            latest_revisions: list[CanonicalRevision] = []
            for r in all_revs:
                if r.object_id not in seen_objects:
                    seen_objects.add(r.object_id)
                    latest_revisions.append(
                        CanonicalRevision(
                            object_id=r.object_id,
                            revision=r.revision,
                            kind=ObjectKind(r.kind),
                            topic_id=r.topic_id,
                            validity=ValidityStatus(r.validity),
                            confidence=ConfidenceLevel(r.confidence),
                            superseded_by=r.superseded_by,
                            retraction_reason=r.retraction_reason,
                            payload=json.loads(r.payload_json),
                            search_text=r.search_text,
                        )
                    )
            return latest_revisions

    def get_object_history(
        self, object_id: str, as_of_version: int | None = None
    ) -> list[CanonicalRevision]:
        """Retrieve an object's chronological history, optionally frozen at a State version."""
        with self.session_factory() as session:
            stmt = select(CanonicalRevisionModel).where(
                CanonicalRevisionModel.object_id == object_id
            )
            if as_of_version is not None:
                stmt = stmt.join(
                    CommitModel,
                    CanonicalRevisionModel.commit_id == CommitModel.commit_id,
                ).where(CommitModel.state_version <= as_of_version)
            stmt = stmt.order_by(CanonicalRevisionModel.revision.asc())
            revs = session.execute(stmt).scalars().all()
            return [
                CanonicalRevision(
                    object_id=r.object_id,
                    revision=r.revision,
                    kind=ObjectKind(r.kind),
                    topic_id=r.topic_id,
                    validity=ValidityStatus(r.validity),
                    confidence=ConfidenceLevel(r.confidence),
                    superseded_by=r.superseded_by,
                    retraction_reason=r.retraction_reason,
                    payload=json.loads(r.payload_json),
                    search_text=r.search_text,
                )
                for r in revs
            ]

    def get_links_for_revision(self, owner_id: str, owner_revision: int) -> list[CanonicalLink]:
        """Retrieve all explicit links owned by a specific object revision."""
        with self.session_factory() as session:
            stmt = select(CanonicalLinkModel).where(
                CanonicalLinkModel.owner_id == owner_id,
                CanonicalLinkModel.owner_revision == owner_revision,
            )
            links = session.execute(stmt).scalars().all()
            return [
                CanonicalLink(
                    owner_id=lnk.owner_id,
                    owner_revision=lnk.owner_revision,
                    target_id=lnk.target_id,
                    target_revision=lnk.target_revision,
                    relation=lnk.relation,  # type: ignore[arg-type]
                    rationale=lnk.rationale,
                    qa_record_id=lnk.qa_record_id,
                )
                for lnk in links
            ]

    def explain_object(self, object_id: str, as_of_version: int | None = None) -> ExplainNode:
        """Reconstruct the complete epistemic explanation graph for an object."""
        with self.session_factory() as session:
            if as_of_version is not None:
                stmt = (
                    select(CanonicalRevisionModel)
                    .join(CommitModel, CanonicalRevisionModel.commit_id == CommitModel.commit_id)
                    .where(
                        CanonicalRevisionModel.object_id == object_id,
                        CommitModel.state_version <= as_of_version,
                    )
                    .order_by(CanonicalRevisionModel.revision.desc())
                )
            else:
                stmt = (
                    select(CanonicalRevisionModel)
                    .where(CanonicalRevisionModel.object_id == object_id)
                    .order_by(CanonicalRevisionModel.revision.desc())
                )
            root_rev = session.execute(stmt).scalars().first()
            if root_rev is None:
                raise StateAuthorityError(
                    f"Object '{object_id}' not found"
                    + (f" as of state version {as_of_version}" if as_of_version is not None else "")
                )

            return self._build_explain_node(
                session, root_rev, visited=set(), as_of_version=as_of_version
            )

    def _build_explain_node(
        self,
        session: Any,
        rev_row: CanonicalRevisionModel,
        visited: set[str],
        as_of_version: int | None = None,
        depth: int = 0,
    ) -> ExplainNode:
        object_id = rev_row.object_id
        visited.add(object_id)

        commit = session.get(CommitModel, rev_row.commit_id)
        state_ver = commit.state_version if commit else None
        committed_at = commit.committed_at if commit else None
        run_id = commit.run_id if commit else None

        qa_digest: str | None = None
        if run_id:
            qa_stmt = (
                select(RunRecordModel)
                .where(
                    RunRecordModel.run_id == run_id,
                    RunRecordModel.record_kind == "qa_report",
                )
                .order_by(RunRecordModel.attempt_no.desc())
            )
            qa_rec = session.execute(qa_stmt).scalars().first()
            if qa_rec:
                qa_digest = qa_rec.input_digest

        payload = json.loads(rev_row.payload_json)
        summary = (
            payload.get("statement")
            or payload.get("extracted_text")
            or payload.get("raw_text")
            or payload.get("question_text")
            or payload.get("hypothesis")
            or ""
        )

        links_stmt = select(CanonicalLinkModel).where(
            CanonicalLinkModel.owner_id == object_id,
            CanonicalLinkModel.owner_revision == rev_row.revision,
        )
        links = session.execute(links_stmt).scalars().all()

        supporting_links: list[ExplainLink] = []
        counter_links: list[ExplainLink] = []
        qualifying_links: list[ExplainLink] = []
        dependencies: list[ExplainNode] = []
        evidence_chain: list[ExplainEvidence] = []

        if rev_row.kind == ObjectKind.EVIDENCE.value:
            ev = self._extract_explain_evidence(session, rev_row, payload)
            evidence_chain.append(ev)

        for lnk in links:
            target_stmt = select(CanonicalRevisionModel).where(
                CanonicalRevisionModel.object_id == lnk.target_id,
                CanonicalRevisionModel.revision == lnk.target_revision,
            )
            target_rev = session.execute(target_stmt).scalars().first()
            if target_rev is not None:
                t_payload = json.loads(target_rev.payload_json)
                t_summary = (
                    t_payload.get("statement")
                    or t_payload.get("extracted_text")
                    or t_payload.get("raw_text")
                    or ""
                )
                t_kind = ObjectKind(target_rev.kind)
                t_val = ValidityStatus(target_rev.validity)
                t_conf = ConfidenceLevel(target_rev.confidence)
            else:
                t_summary = ""
                t_kind = ObjectKind.CLAIM
                t_val = ValidityStatus.ACTIVE
                t_conf = ConfidenceLevel.UNKNOWN

            exp_lnk = ExplainLink(
                target_id=lnk.target_id,
                target_revision=lnk.target_revision,
                target_kind=t_kind,
                relation=LinkRelation(lnk.relation),
                rationale=lnk.rationale,
                target_summary=t_summary,
                target_validity=t_val,
                target_confidence=t_conf,
            )

            if lnk.relation == LinkRelation.CONTRADICTS.value:
                counter_links.append(exp_lnk)
            elif lnk.relation == LinkRelation.QUALIFIES.value:
                qualifying_links.append(exp_lnk)
            else:
                supporting_links.append(exp_lnk)

            if target_rev is not None and lnk.target_id not in visited and depth < 4:
                child_node = self._build_explain_node(
                    session,
                    target_rev,
                    visited=visited.copy(),
                    as_of_version=as_of_version,
                    depth=depth + 1,
                )
                dependencies.append(child_node)
                for ev in child_node.evidence_chain:
                    if ev not in evidence_chain:
                        evidence_chain.append(ev)

        inc_stmt = select(CanonicalLinkModel).where(
            CanonicalLinkModel.target_id == object_id,
            CanonicalLinkModel.target_revision == rev_row.revision,
            CanonicalLinkModel.relation == LinkRelation.CONTRADICTS.value,
        )
        inc_links = session.execute(inc_stmt).scalars().all()
        for inc_lnk in inc_links:
            if as_of_version is not None:
                latest_owner_at_ver_stmt = (
                    select(CanonicalRevisionModel)
                    .join(CommitModel, CanonicalRevisionModel.commit_id == CommitModel.commit_id)
                    .where(
                        CanonicalRevisionModel.object_id == inc_lnk.owner_id,
                        CommitModel.state_version <= as_of_version,
                    )
                    .order_by(CanonicalRevisionModel.revision.desc())
                )
                latest_owner_rev = session.execute(latest_owner_at_ver_stmt).scalars().first()
                if latest_owner_rev is None or latest_owner_rev.revision != inc_lnk.owner_revision:
                    continue
                owner_rev = latest_owner_rev
            else:
                owner_stmt = select(CanonicalRevisionModel).where(
                    CanonicalRevisionModel.object_id == inc_lnk.owner_id,
                    CanonicalRevisionModel.revision == inc_lnk.owner_revision,
                )
                owner_rev = session.execute(owner_stmt).scalars().first()
            if owner_rev:
                o_payload = json.loads(owner_rev.payload_json)
                o_summary = (
                    o_payload.get("statement")
                    or o_payload.get("extracted_text")
                    or o_payload.get("raw_text")
                    or ""
                )
                counter_links.append(
                    ExplainLink(
                        target_id=inc_lnk.owner_id,
                        target_revision=inc_lnk.owner_revision,
                        target_kind=ObjectKind(owner_rev.kind),
                        relation=LinkRelation.CONTRADICTS,
                        rationale=f"Contradicted by {inc_lnk.owner_id}: {inc_lnk.rationale}",
                        target_summary=o_summary,
                        target_validity=ValidityStatus(owner_rev.validity),
                        target_confidence=ConfidenceLevel(owner_rev.confidence),
                    )
                )

        return ExplainNode(
            object_id=object_id,
            revision=rev_row.revision,
            kind=ObjectKind(rev_row.kind),
            topic_id=rev_row.topic_id,
            validity=ValidityStatus(rev_row.validity),
            confidence=ConfidenceLevel(rev_row.confidence),
            superseded_by=rev_row.superseded_by,
            retraction_reason=rev_row.retraction_reason,
            summary=summary,
            payload=payload,
            commit_id=rev_row.commit_id,
            state_version=state_ver,
            committed_at=committed_at,
            run_id=run_id,
            qa_digest=qa_digest,
            supporting_links=supporting_links,
            counter_links=counter_links,
            qualifying_links=qualifying_links,
            evidence_chain=evidence_chain,
            dependencies=dependencies,
        )

    def _extract_explain_evidence(
        self,
        session: Any,
        rev_row: CanonicalRevisionModel,
        payload: dict[str, Any],
    ) -> ExplainEvidence:
        """Extract evidence and snapshot provenance details."""
        snapshot_id = payload.get("snapshot_id", "")
        locator = payload.get("locator", "")
        extracted_text = payload.get("extracted_text", "")
        num_facts = [
            NumericFact.model_validate(nf) if isinstance(nf, dict) else nf
            for nf in payload.get("numeric_facts", [])
        ]
        temp_facts = [
            TemporalValue.model_validate(tf) if isinstance(tf, dict) else tf
            for tf in payload.get("temporal_facts", [])
        ]

        raw_hash: str | None = None
        norm_hash: str | None = None
        source_loc: str | None = None
        publisher: str | None = None
        published_at: str | None = None

        if snapshot_id:
            snap_stmt = (
                select(CanonicalRevisionModel)
                .where(CanonicalRevisionModel.object_id == snapshot_id)
                .order_by(CanonicalRevisionModel.revision.desc())
            )
            snap_rev = session.execute(snap_stmt).scalars().first()
            if snap_rev:
                snap_payload = json.loads(snap_rev.payload_json)
                raw_hash = snap_payload.get("raw_artifact_hash")
                norm_hash = snap_payload.get("normalized_artifact_hash")
                pub = snap_payload.get("published_at")
                if isinstance(pub, dict):
                    published_at = pub.get("raw_text")
                source_id = snap_payload.get("source_id")
                if source_id:
                    src_stmt = (
                        select(CanonicalRevisionModel)
                        .where(CanonicalRevisionModel.object_id == source_id)
                        .order_by(CanonicalRevisionModel.revision.desc())
                    )
                    src_rev = session.execute(src_stmt).scalars().first()
                    if src_rev:
                        src_payload = json.loads(src_rev.payload_json)
                        source_loc = src_payload.get("canonical_locator")
                        publisher = src_payload.get("publisher")

        return ExplainEvidence(
            evidence_id=rev_row.object_id,
            revision=rev_row.revision,
            snapshot_id=snapshot_id,
            locator=locator,
            extracted_text=extracted_text,
            numeric_facts=num_facts,
            temporal_facts=temp_facts,
            raw_artifact_hash=raw_hash,
            normalized_artifact_hash=norm_hash,
            source_locator=source_loc,
            publisher=publisher,
            published_at=published_at,
        )

    def compute_retraction_closure(
        self,
        target_object_id: str,
        reason: str,
        justifying_evidence_id: str | None = None,
    ) -> StateDiff:
        """Compute the backward dependency closure and build a StateDiff marking all dependents as NEEDS_REVIEW."""
        ws_config = load_workspace_config(self.workspace_path)
        current_state = self.get_current_state()
        state_by_id = {obj.object_id: obj for obj in current_state}

        target_obj = state_by_id.get(target_object_id)
        if target_obj is None:
            raise StateAuthorityError(
                f"Target object '{target_object_id}' not found in current state."
            )
        if target_obj.validity == ValidityStatus.RETRACTED:
            raise StateAuthorityError(f"Object '{target_object_id}' is already retracted.")

        # Read all links for active revisions in current state
        with self.session_factory() as session:
            meta = session.get(WorkspaceMetaModel, ws_config.workspace_id)
            current_ver = meta.state_version if meta else 0

            # Find all links where target is in the dependency closure
            affected_ids: set[str] = set()
            to_explore = [target_object_id]

            while to_explore:
                curr_target = to_explore.pop(0)
                # Query owners whose active non-CONTRADICTS link points to curr_target
                stmt = select(CanonicalLinkModel).where(
                    CanonicalLinkModel.target_id == curr_target,
                    CanonicalLinkModel.relation != LinkRelation.CONTRADICTS.value,
                )
                links = session.execute(stmt).scalars().all()
                for link in links:
                    owner_id = link.owner_id
                    owner_obj = state_by_id.get(owner_id)
                    if (
                        owner_obj
                        and link.owner_revision == owner_obj.revision
                        and owner_obj.validity == ValidityStatus.ACTIVE
                        and owner_id not in affected_ids
                        and owner_id != target_object_id
                    ):
                        affected_ids.add(owner_id)
                        to_explore.append(owner_id)

        # Build operations: 1 RetractOp + CreateRevisionOp for all dependents
        operations: list[DiffOperation] = [
            RetractOp(
                object_id=target_object_id,
                target_revision=target_obj.revision,
                reason=reason,
                justifying_evidence_id=justifying_evidence_id,
            )
        ]

        for aff_id in sorted(affected_ids):
            aff_obj = state_by_id[aff_id]
            existing_links = self.get_links_for_revision(aff_id, aff_obj.revision)
            new_links = [
                CanonicalLink(
                    owner_id=lnk.owner_id,
                    owner_revision=aff_obj.revision + 1,
                    target_id=lnk.target_id,
                    target_revision=lnk.target_revision,
                    relation=lnk.relation,
                    rationale=lnk.rationale,
                    qa_record_id=lnk.qa_record_id,
                )
                for lnk in existing_links
            ]
            new_rev = CanonicalRevision(
                object_id=aff_id,
                revision=aff_obj.revision + 1,
                kind=aff_obj.kind,
                topic_id=aff_obj.topic_id,
                validity=ValidityStatus.NEEDS_REVIEW,
                confidence=ConfidenceLevel.UNKNOWN,
                superseded_by=None,
                retraction_reason=f"Upstream dependency '{target_object_id}' was retracted: {reason}",
                payload=aff_obj.payload,
                search_text=aff_obj.search_text,
            )
            operations.append(CreateRevisionOp(revision=new_rev, links=new_links))

        diff_id = IdFactory.make_id(
            ws_config.mode, seed=f"retract-{target_object_id}-{current_ver}"
        )
        idempotency_key = f"retract-closure-{target_object_id}-{current_ver}"

        return StateDiff(
            diff_id=diff_id,
            topic_id=ws_config.topic_id,
            base_state_version=current_ver,
            policy_version=ws_config.policy_name,
            idempotency_key=idempotency_key,
            operations=operations,
            reason=f"Retraction cascade initiated for {target_object_id}: {reason}",
        )
