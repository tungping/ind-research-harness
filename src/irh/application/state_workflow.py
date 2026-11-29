"""Two explicit local steps over existing QA, proposals and StateAuthority."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, create_engine, event, select
from sqlalchemy.orm import Session

from irh.application.qa import QAEngine, QAReport, QAVerdict
from irh.application.runner import build_result_diff
from irh.application.state_authority import StateAuthority
from irh.application.workspace import load_workspace_config
from irh.contracts.canonical import LinkRelation, ObjectKind, ValidityStatus
from irh.contracts.diff import CommitDisposition, CommitOutcome, CreateRevisionOp, StateDiff
from irh.contracts.research import ResearchContract
from irh.contracts.result import Completeness, ResultPackage
from irh.contracts.review import ReviewPhase, ReviewResult, ReviewTask, ReviewVerdict
from irh.domain.failpoints import trigger_failpoint
from irh.infrastructure.artifacts.store import ArtifactStore
from irh.infrastructure.persistence.database import (
    get_current_revision,
    get_head_revision,
    get_session_factory,
)
from irh.infrastructure.persistence.lock import workspace_lock, workspace_owner_lock
from irh.infrastructure.persistence.models import (
    CanonicalRevisionModel,
    CommitModel,
    CommitOutcomeModel,
    ContractModel,
    PolicyVersionModel,
    ProposalModel,
    RunModel,
    RunRecordModel,
    SourceModel,
    SourceSnapshotModel,
    WorkspaceMetaModel,
)
from irh.ports.clock import SimulatedClock, SystemClock


class StateWorkflowConflict(ValueError):
    """An explicit confirmation no longer matches the exact input snapshot."""


def _hash(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()


def _identifier(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", value) or value in {".", ".."}:
        raise ValueError("Unsafe local identifier")
    return value


@contextmanager
def _engine(workspace: Path, apply: bool) -> Iterator[Engine]:
    db = workspace.resolve() / "state.sqlite3"
    if not db.is_file() or not (workspace / "workspace.toml").is_file():
        raise ValueError("Requires an existing workspace database/config")
    with db.open("rb") as stream:
        if stream.read(20)[18:20] == b"\x02\x02":
            raise ValueError("BLOCKED_WAL: this interface requires rollback-journal")
    uri = db.as_uri() + ("?mode=rw" if apply else "?mode=ro")
    engine = create_engine(
        "sqlite://", creator=lambda: sqlite3.connect(uri, uri=True, timeout=0.05)
    )

    @event.listens_for(engine, "connect")
    def connect(connection: Any, _: Any) -> None:
        connection.isolation_level = None
        connection.execute("PRAGMA foreign_keys=ON")

    @event.listens_for(engine, "begin")
    def begin(connection: Any) -> None:
        immediate = connection.get_execution_options().get("irh_immediate_transaction", False)
        connection.exec_driver_sql("BEGIN IMMEDIATE" if immediate else "BEGIN")

    try:
        if get_current_revision(engine=engine) != get_head_revision():
            raise ValueError("Workspace schema is not the current supported schema")
        yield engine
    finally:
        engine.dispose()


def _one(records: list[RunRecordModel], kind: str) -> RunRecordModel:
    matches = [r for r in records if r.record_kind == kind]
    if len(matches) != 1:
        raise ValueError(f"Requires exactly one saved {kind}; found {len(matches)}")
    return matches[0]


def _review_inputs(
    workspace: Path, contract: ResearchContract, review_path: Path | None
) -> tuple[ReviewResult, dict[str, str], str]:
    files: dict[str, str] = {}

    def read(path: Path) -> str:
        data = path.read_bytes()
        files[str(path.resolve())] = hashlib.sha256(data).hexdigest()
        return data.decode("utf-8")

    if review_path is None:
        candidates = []
        for path in sorted((workspace / "review_results").glob("*.json")):
            review = ReviewResult.model_validate_json(path.read_bytes())
            if review.phase != ReviewPhase.COMPARE:
                continue
            task_path = workspace / "review_tasks" / f"{_identifier(review.task_id)}.json"
            task = ReviewTask.model_validate_json(task_path.read_bytes())
            if task.run_id == contract.run_id and task.contract_id == contract.contract_id:
                candidates.append(path)
        if len(candidates) != 1:
            raise ValueError("Requires exactly one saved compare review, or explicit --review")
        review_path = candidates[0]
    review = ReviewResult.model_validate_json(read(review_path))
    task = ReviewTask.model_validate_json(
        read(workspace / "review_tasks" / f"{_identifier(review.task_id)}.json")
    )
    if (
        task.phase != ReviewPhase.COMPARE
        or task.task_id != review.task_id
        or not task.blind_review_hash
        or task.question != contract.question
        or task.requirements != contract.requirement_ids
        or task.context_slice != contract.context
    ):
        raise ValueError("Compare task/phase/blind review binding is invalid")
    blind_candidates = []
    for path in sorted((workspace / "review_results").glob("*.json")):
        blind = ReviewResult.model_validate_json(path.read_bytes())
        if blind.compute_hash() == task.blind_review_hash:
            blind_candidates.append(path)
    if len(blind_candidates) != 1:
        raise ValueError("Missing or ambiguous persisted blind review")
    blind = ReviewResult.model_validate_json(read(blind_candidates[0]))
    blind_task = ReviewTask.model_validate_json(
        read(workspace / "review_tasks" / f"{_identifier(blind.task_id)}.json")
    )
    if (
        blind.phase != ReviewPhase.BLIND
        or blind_task.phase != ReviewPhase.BLIND
        or blind_task.task_id != blind.task_id
        or blind.task_hash != blind_task.compute_hash()
        or blind_task.proposals_to_review
        or blind_task.blind_review_hash is not None
        or blind_task.run_id != contract.run_id
        or blind_task.contract_id != contract.contract_id
        or blind_task.permitted_source_ids != contract.permitted_source_ids
        or blind_task.permitted_artifact_hashes != contract.permitted_artifact_hashes
        or blind_task.requirements != contract.requirement_ids
        or blind_task.question != contract.question
        or blind_task.context_slice != contract.context
        or blind.reviewer_id != review.reviewer_id
        or blind.simulated != review.simulated
        or blind.verdict != ReviewVerdict.APPROVE
        or not blind.items
        or any(i.verdict != ReviewVerdict.APPROVE for i in blind.items)
        or not set(contract.requirement_ids).issubset({i.target_id for i in blind.items})
    ):
        raise ValueError("Persisted blind review protocol/binding rejected")
    for result in (review, blind):
        read(workspace / "review_materials" / f"{_identifier(result.result_id)}.json")
    return review, files, str(review_path.resolve())


def _support(
    session: Session, package: ResultPackage, contract: ResearchContract, *, committed: bool
) -> dict[str, Any]:
    """Canonical links are owner(dependent) -> target(dependency), never reversed."""
    kinds = {c.claim_id: ObjectKind.CLAIM.value for c in package.proposed_claims}
    kinds.update({t.thesis_id: ObjectKind.THESIS.value for t in package.proposed_theses})
    kinds.update({e.evidence_id: ObjectKind.EVIDENCE.value for e in package.proposed_evidence})
    ids = (
        [c.claim_id for c in package.proposed_claims]
        + [t.thesis_id for t in package.proposed_theses]
        + [e.evidence_id for e in package.proposed_evidence]
    )
    if len(ids) != len(set(ids)):
        raise ValueError("Duplicate canonical IDs")
    for object_id in ids:
        if not committed and session.get(CanonicalRevisionModel, (object_id, 1)) is not None:
            raise ValueError(
                "This mapping creates revision 1; cannot overwrite existing canonical history"
            )
    links = {(link.source_id, link.target_id, link.relation) for link in package.proposed_links}
    dependencies = {}
    for evidence in package.proposed_evidence:
        claim = next((c for c in package.proposed_claims if c.claim_id == evidence.claim_id), None)
        if (
            claim is None
            or (claim.claim_id, evidence.evidence_id, LinkRelation.SUPPORTS) not in links
        ):
            raise ValueError("Evidence must be a dependency of its cited claim")
        if (
            not evidence.quote
            or hashlib.sha256(evidence.quote.encode()).hexdigest() != evidence.quote_hash
        ):
            raise ValueError("Evidence quote hash mismatch")
        if not any(
            c.snapshot_id == evidence.snapshot_id
            and c.locator == evidence.locator
            and c.quote == evidence.quote
            for c in claim.citations
        ):
            raise ValueError("Evidence/Claim citation binding is disconnected")
    for claim in package.proposed_claims:
        if not any(e.claim_id == claim.claim_id for e in package.proposed_evidence):
            raise ValueError("Claim requires explicit bound proposed Evidence")
    for thesis in package.proposed_theses:
        if not any(
            link.source_id == thesis.thesis_id
            and kinds.get(link.target_id) == "claim"
            and link.relation in {LinkRelation.SUPPORTS, LinkRelation.DEPENDS_ON}
            for link in package.proposed_links
        ):
            raise ValueError("Thesis requires a Claim dependency")
    for link in package.proposed_links:
        owner = kinds.get(link.source_id)
        target = kinds.get(link.target_id)
        if target is None:
            # Same transaction as the final authority precondition; historical
            # replay must not import revisions committed after this contract base.
            row = session.scalars(
                select(CanonicalRevisionModel)
                .join(CommitModel, CanonicalRevisionModel.commit_id == CommitModel.commit_id)
                .where(
                    CanonicalRevisionModel.object_id == link.target_id,
                    CommitModel.state_version <= contract.base_state_version,
                )
                .order_by(CanonicalRevisionModel.revision.desc())
            ).first()
            if row is None:
                raise ValueError("Link target revision is missing or outside the allowed base")
            if row.topic_id != contract.topic_id:
                raise ValueError("Link target topic mismatch at contract base")
            if row.validity != ValidityStatus.ACTIVE.value:
                raise ValueError("Link target is inactive at contract base")
            if row.revision != 1:
                raise ValueError(
                    "UNSUPPORTED_TARGET_REVISION: v1 requires effective target revision 1"
                )
            target = row.kind
            dependencies[link.target_id] = {
                column.name: getattr(row, column.name) for column in row.__table__.columns
            }
        if owner not in {"claim", "thesis"} or link.source_id == link.target_id:
            raise ValueError("Link owner is missing or relation direction is invalid")
        if (owner == "claim" and target not in {"evidence", "claim"}) or (
            owner == "thesis" and target != "claim"
        ):
            raise ValueError("Canonical relation direction/type mismatch")
    return dependencies


def _prepare(
    workspace: Path,
    engine: Engine,
    session: Session,
    run_id: str,
    review_path: Path | None,
    *,
    committed: bool = False,
) -> dict[str, Any]:
    config = load_workspace_config(workspace)
    metas = list(session.scalars(select(WorkspaceMetaModel)))
    if (
        len(metas) != 1
        or metas[0].workspace_id != config.workspace_id
        or metas[0].mode != config.mode.value
    ):
        raise ValueError("Workspace identity/mode mismatch")
    meta = metas[0]
    run = session.get(RunModel, run_id)
    if run is None or run.kind != "research" or run.topic_id != config.topic_id:
        raise ValueError("Unknown run or wrong workspace/run type")
    if run.lifecycle in {"CANCELLED", "REJECTED"} or (
        run.lifecycle == "FINISHED" and not committed
    ):
        raise ValueError("Terminal run cannot be reopened")
    records = list(session.scalars(select(RunRecordModel).where(RunRecordModel.run_id == run_id)))
    contract_record, result_record = (
        _one(records, "research_contract"),
        _one(records, "executor_result"),
    )
    contract = ResearchContract.model_validate_json(contract_record.payload_json)
    package = ResultPackage.model_validate_json(result_record.payload_json)
    row = session.get(ContractModel, (contract.contract_id, contract.version))
    if (
        row is None
        or contract.run_id != run_id
        or package.run_id != run_id
        or package.contract_id != contract.contract_id
        or package.contract_hash != contract.compute_hash()
        or contract.topic_id != config.topic_id
        or contract.context.base_state_version != contract.base_state_version
        or row.run_id != run_id
        or row.base_state_version != contract.base_state_version
        or row.policy_id != contract.policy_id
        or row.payload_hash != contract.compute_hash()
        or row.schema_version != contract.schema_version
        or contract_record.input_digest != contract.compute_hash()
        or result_record.input_digest != package.compute_hash()
        or meta.active_policy_id != contract.policy_id
    ):
        raise ValueError("Contract/run/package/base/policy binding mismatch")
    if len(list(session.scalars(select(ContractModel).where(ContractModel.run_id == run_id)))) != 1:
        raise ValueError("Ambiguous contract versions")
    review, files, selected_path = _review_inputs(workspace, contract, review_path)
    qa = QAEngine(
        workspace,
        clock=SimulatedClock(contract_record.created_at),
        engine=engine,
        session=session,
        readonly=True,
    )
    report = qa.evaluate(contract, package, review, require_independent_review=True, persist=False)
    # Bind the blind material manifest with the same strict QA material checks.
    task = ReviewTask.model_validate_json(
        (workspace / "review_tasks" / f"{review.task_id}.json").read_bytes()
    )
    blind = next(
        ReviewResult.model_validate_json(p.read_bytes())
        for p in sorted((workspace / "review_results").glob("*.json"))
        if ReviewResult.model_validate_json(p.read_bytes()).compute_hash() == task.blind_review_hash
    )
    blind_checks: list[Any] = []
    qa._validate_persisted_review_materials(contract, blind, blind_checks)
    if any(c.verdict != QAVerdict.PASS for c in blind_checks):
        raise ValueError("Blind review material verification failed")
    canonical_dependencies = _support(session, package, contract, committed=committed)
    store = ArtifactStore(workspace, readonly=True)
    artifacts = {
        h: hashlib.sha256(store.retrieve(h)).hexdigest() for h in contract.permitted_artifact_hashes
    }
    policies = [
        {
            "policy_id": p.policy_id,
            "version": p.version,
            "canonical_hash": p.canonical_hash,
            "payload_json": p.payload_json,
        }
        for p in session.scalars(
            select(PolicyVersionModel)
            .where(PolicyVersionModel.policy_id == contract.policy_id)
            .order_by(PolicyVersionModel.version)
        )
    ]
    if not policies:
        raise ValueError("Missing bound policy")
    inputs = {
        "workspace": config.model_dump(mode="json"),
        "config_sha256": hashlib.sha256((workspace / "workspace.toml").read_bytes()).hexdigest(),
        "contract_record": {
            column.name: getattr(contract_record, column.name)
            for column in contract_record.__table__.columns
        },
        "result_record": {
            column.name: getattr(result_record, column.name)
            for column in result_record.__table__.columns
        },
        "contract": contract.model_dump(mode="json"),
        "package": package.model_dump(mode="json"),
        "review": review.model_dump(mode="json"),
        "files": files,
        "artifacts": artifacts,
        "policies": policies,
        "canonical_dependencies": canonical_dependencies,
        "policy_file_sha256": hashlib.sha256(
            (workspace / "config/policy.toml").read_bytes()
        ).hexdigest(),
    }
    if any(
        hashlib.sha256(policy["payload_json"].encode()).hexdigest() != policy["canonical_hash"]
        for policy in policies
    ):
        raise ValueError("Policy payload/hash integrity mismatch")
    snapshots = {}
    sources = {}
    for citation in package.cited_sources + [
        c for claim in package.proposed_claims for c in claim.citations
    ]:
        snapshot = session.get(SourceSnapshotModel, citation.snapshot_id)
        source = session.get(SourceModel, citation.source_id)
        if snapshot is None or source is None:
            raise ValueError("Missing persisted citation source/snapshot")
        snapshots[snapshot.snapshot_id] = {
            column.name: getattr(snapshot, column.name) for column in snapshot.__table__.columns
        }
        sources[source.source_id] = {
            column.name: getattr(source, column.name) for column in source.__table__.columns
        }
    inputs["snapshots"], inputs["sources"] = snapshots, sources
    blockers = []
    if package.completeness != Completeness.COMPLETE or package.unmet_requirements:
        blockers.append("Research completeness is not COMPLETE; no clean-subset extraction")
    failed = [
        c
        for c in report.checks
        if c.verdict in {QAVerdict.FAIL, QAVerdict.NEEDS_REVIEW}
        and not (committed and c.rule_id == "QA-PRE-01")
    ]
    if failed:
        blockers.append("Full strict QA did not pass")
    diff = build_result_diff(
        contract, package, report.qa_digest, config.mode, controlled_support=True
    )
    return {
        "status": "preview",
        "run_id": run_id,
        "workspace_id": config.workspace_id,
        "inputs": inputs,
        "input_hash": _hash(inputs),
        "current_state_version": meta.state_version,
        "qa": report.model_dump(mode="json"),
        "diff": diff.model_dump(mode="json"),
        "diff_hash": diff.canonical_hash(),
        "operation_summary": [
            {
                "object_id": operation.revision.object_id,
                "revision": operation.revision.revision,
                "kind": operation.revision.kind.value,
            }
            for operation in diff.operations
            if isinstance(operation, CreateRevisionOp)
        ],
        "review_path": selected_path,
        "blockers": blockers,
        "can_apply": not blockers,
        "research_completeness": package.completeness.value,
        "unresolved": {
            "questions": package.questions_raised,
            "gaps": package.identified_gaps,
            "failed_searches": package.failed_searches,
        },
        "canonical_disposition": None,
        "preview_hash": _hash(
            {
                "inputs": inputs,
                "state_version": meta.state_version,
                "qa_digest": report.qa_digest,
                "diff_hash": diff.canonical_hash(),
            }
        ),
    }


def _record(session: Session, run_id: str, kind: str, payload: dict[str, Any], digest: str) -> None:
    session.add(
        RunRecordModel(
            record_id=f"controlled-{kind}-{run_id}-{digest[:20]}",
            run_id=run_id,
            record_kind=kind,
            stage="COMMIT" if kind == "controlled_state_binding" else "VERIFY",
            attempt_no=1,
            input_digest=digest,
            artifact_hash=None,
            payload_json=json.dumps(payload, sort_keys=True),
            created_at=SystemClock().now_iso(),
        )
    )


def propose_state(
    workspace: Path,
    run_id: str,
    *,
    review_path: Path | None = None,
    apply: bool = False,
    expected_preview_hash: str | None = None,
) -> dict[str, Any]:
    _identifier(run_id)
    if apply != bool(expected_preview_hash):
        raise ValueError("Only --apply with --expected-preview-hash can save a proposal")
    with _engine(workspace, apply) as engine:
        factory = get_session_factory(engine)

        def prepare(session: Session) -> dict[str, Any]:
            existing = list(
                session.scalars(
                    select(RunRecordModel).where(
                        RunRecordModel.run_id == run_id,
                        RunRecordModel.record_kind == "controlled_state_binding",
                    )
                )
            )
            if existing:
                if len(existing) != 1:
                    raise ValueError("Ambiguous controlled proposal bindings")
                binding = json.loads(existing[0].payload_json)
                result = _saved(workspace, engine, session, binding["proposal_id"])
                if review_path is not None and str(review_path.resolve()) != result["review_path"]:
                    raise StateWorkflowConflict("Review selection differs from saved proposal")
                if apply and expected_preview_hash != binding["preview_hash"]:
                    raise StateWorkflowConflict("Saved preview hash mismatch")
                if apply and result["blockers"]:
                    raise ValueError("; ".join(result["blockers"]))
                result["status"] = "already_prepared"
                return result
            result = _prepare(workspace, engine, session, run_id, review_path)
            if not apply:
                return result
            if result["preview_hash"] != expected_preview_hash:
                raise StateWorkflowConflict("Preview inputs/state changed; preview again")
            if result["blockers"]:
                raise ValueError("; ".join(result["blockers"]))
            diff = StateDiff.model_validate(result["diff"])
            if session.get(ProposalModel, diff.diff_id) is not None:
                raise StateWorkflowConflict("Proposal ID already exists; never overwrite it")
            contract = ResearchContract.model_validate(result["inputs"]["contract"])
            session.add(
                ProposalModel(
                    proposal_id=diff.diff_id,
                    contract_id=contract.contract_id,
                    contract_version=contract.version,
                    base_state_version=diff.base_state_version,
                    diff_hash=diff.canonical_hash(),
                    payload_json=diff.model_dump_json(),
                )
            )
            _record(session, run_id, "qa_report", result["qa"], result["qa"]["qa_digest"])
            binding = {
                "schema": "irh.controlled-state-binding.v1",
                "proposal_id": diff.diff_id,
                "preview_hash": result["preview_hash"],
                "input_hash": result["input_hash"],
                "review_path": result["review_path"],
                "qa": result["qa"],
                "diff_hash": result["diff_hash"],
            }
            _record(session, run_id, "controlled_state_binding", binding, _hash(binding))
            run = session.get(RunModel, run_id)
            assert run is not None
            run.lifecycle, run.stage, run.wait_reason = (
                "WAITING",
                "COMMIT",
                "PENDING_CANONICAL_COMMIT",
            )
            run.completeness = result["research_completeness"]
            session.flush()
            trigger_failpoint("state_proposal_before_commit")
            session.commit()
            result["status"], result["proposal_id"] = "prepared", diff.diff_id
            return result

        if apply:
            with workspace_owner_lock(workspace), workspace_lock(workspace), factory() as session:
                session.connection(execution_options={"irh_immediate_transaction": True})
                return prepare(session)
        with factory() as session:
            return prepare(session)


def _saved(workspace: Path, engine: Engine, session: Session, proposal_id: str) -> dict[str, Any]:
    proposal = session.get(ProposalModel, proposal_id)
    if proposal is None:
        raise ValueError("Unknown proposal")
    contract_row = session.get(ContractModel, (proposal.contract_id, proposal.contract_version))
    if contract_row is None:
        raise ValueError("Proposal contract missing")
    records = list(
        session.scalars(select(RunRecordModel).where(RunRecordModel.run_id == contract_row.run_id))
    )
    binding_record = _one(records, "controlled_state_binding")
    binding = json.loads(binding_record.payload_json)
    if (
        binding.get("schema") != "irh.controlled-state-binding.v1"
        or _hash(binding) != binding_record.input_digest
        or binding.get("proposal_id") != proposal_id
    ):
        raise ValueError("Not an intact controlled proposal")
    diff = StateDiff.model_validate_json(proposal.payload_json)
    if (
        diff.diff_id != proposal_id
        or diff.base_state_version != proposal.base_state_version
        or diff.canonical_hash() != proposal.diff_hash
        or binding["diff_hash"] != proposal.diff_hash
    ):
        raise StateWorkflowConflict("Proposal hash/base binding mismatch")
    durable = session.get(CommitOutcomeModel, diff.idempotency_key)
    if durable is not None and durable.diff_hash != diff.canonical_hash():
        raise StateWorkflowConflict("Idempotency key belongs to a different payload")
    run = session.get(RunModel, contract_row.run_id)
    if run is None or run.stage != "COMMIT":
        raise ValueError("Controlled run checkpoint is missing")
    if durable is None or run.lifecycle != "FINISHED":
        if run.lifecycle != "WAITING" or run.wait_reason != "PENDING_CANONICAL_COMMIT":
            raise ValueError("Run is not waiting at the controlled commit checkpoint")
    elif (
        run.commit_disposition != durable.disposition
        or run.checkpoint_version != durable.resulting_state_version
    ):
        raise ValueError("Finished run checkpoint differs from durable outcome")
    result = _prepare(
        workspace,
        engine,
        session,
        contract_row.run_id,
        Path(binding["review_path"]),
        committed=durable is not None,
    )
    if result["input_hash"] != binding["input_hash"]:
        raise StateWorkflowConflict("Saved proposal input/policy/material changed")
    qa_records = [
        r
        for r in records
        if r.record_kind == "qa_report" and r.record_id.startswith("controlled-qa_report-")
    ]
    if len(qa_records) != 1:
        raise ValueError("Missing or ambiguous controlled QA records")
    qa_record = qa_records[0]
    saved_qa = QAReport.model_validate(binding["qa"])
    digest = hashlib.sha256(
        json.dumps([c.model_dump() for c in saved_qa.checks], sort_keys=True).encode()
    ).hexdigest()
    if (
        qa_record is None
        or json.loads(qa_record.payload_json) != binding["qa"]
        or qa_record.input_digest != digest
        or saved_qa.qa_digest != digest
        or saved_qa.overall_verdict != QAVerdict.PASS
        or saved_qa.run_id != contract_row.run_id
        or saved_qa.contract_id != proposal.contract_id
        or any(c.verdict in {QAVerdict.FAIL, QAVerdict.NEEDS_REVIEW} for c in saved_qa.checks)
    ):
        raise ValueError("Saved QA report/digest is not intact")
    old_checks = [c.model_dump(mode="json") for c in saved_qa.checks if c.rule_id != "QA-PRE-01"]
    new_checks = [c for c in result["qa"]["checks"] if c["rule_id"] != "QA-PRE-01"]
    if old_checks != new_checks:
        raise StateWorkflowConflict("QA preconditions changed")
    contract = ResearchContract.model_validate(result["inputs"]["contract"])
    package = ResultPackage.model_validate(result["inputs"]["package"])
    rebuilt = build_result_diff(
        contract,
        package,
        saved_qa.qa_digest,
        load_workspace_config(workspace).mode,
        controlled_support=True,
    )
    if rebuilt.canonical_hash() != proposal.diff_hash:
        raise StateWorkflowConflict("Saved diff does not match QA/package mapping")
    result["diff"], result["diff_hash"], result["proposal_id"] = (
        diff.model_dump(mode="json"),
        diff.canonical_hash(),
        proposal_id,
    )
    result["saved_qa"] = saved_qa.model_dump(mode="json")
    if durable is not None:
        _validate_durable(session, diff, contract_row.run_id, durable)
        result["outcome"] = CommitOutcome(
            idempotency_key=durable.idempotency_key,
            diff_hash=durable.diff_hash,
            disposition=CommitDisposition(durable.disposition),
            commit_id=durable.commit_id,
            resulting_state_version=durable.resulting_state_version,
            reason=durable.reason,
        ).model_dump(mode="json")
        result["canonical_disposition"] = durable.disposition
    return result


def _validate_durable(
    session: Session, diff: StateDiff, run_id: str, durable: CommitOutcomeModel
) -> None:
    metas = list(session.scalars(select(WorkspaceMetaModel)))
    if (
        len(metas) != 1
        or durable.resulting_state_version is None
        or metas[0].state_version < durable.resulting_state_version
    ):
        raise ValueError("Durable outcome version is outside workspace history")
    if durable.disposition == "no_change":
        if (
            diff.operations
            or durable.commit_id is not None
            or durable.resulting_state_version != diff.base_state_version
        ):
            raise ValueError("Invalid durable NO_CHANGE binding")
        return
    if durable.disposition != "committed" or durable.commit_id is None:
        raise ValueError("Only a durable committed/NO_CHANGE outcome can recover this workflow")
    commit = session.get(CommitModel, durable.commit_id)
    if (
        commit is None
        or commit.proposal_id != diff.diff_id
        or commit.run_id != run_id
        or commit.policy_id != diff.policy_version
        or commit.parent_version != diff.base_state_version
        or commit.state_version != diff.base_state_version + 1
        or durable.resulting_state_version != commit.state_version
    ):
        raise ValueError("Durable outcome has no matching canonical commit lineage")
    from irh.infrastructure.persistence.models import CanonicalLinkModel

    for operation in diff.operations:
        if not isinstance(operation, CreateRevisionOp):
            raise ValueError("Controlled mapping contains an unsupported operation")
        revision = operation.revision
        row = session.get(CanonicalRevisionModel, (revision.object_id, revision.revision))
        if (
            row is None
            or row.commit_id != commit.commit_id
            or row.kind != revision.kind.value
            or row.topic_id != revision.topic_id
            or row.validity != revision.validity.value
            or row.confidence != revision.confidence.value
            or json.loads(row.payload_json) != revision.payload
        ):
            raise ValueError("Durable canonical revision differs from saved proposal")
        actual = list(
            session.scalars(
                select(CanonicalLinkModel).where(
                    CanonicalLinkModel.owner_id == revision.object_id,
                    CanonicalLinkModel.owner_revision == revision.revision,
                )
            )
        )
        projected = [
            (link.target_id, link.target_revision, link.relation, link.rationale, link.qa_record_id)
            for link in actual
        ]
        expected = [
            (
                link.target_id,
                link.target_revision,
                link.relation.value,
                link.rationale,
                link.qa_record_id,
            )
            for link in operation.links
        ]
        if sorted(projected) != sorted(expected):
            raise ValueError("Durable canonical links differ from saved proposal")


def commit_state(
    workspace: Path,
    proposal_id: str,
    *,
    apply: bool = False,
    expected_diff_hash: str | None = None,
    expected_base_version: int | None = None,
) -> dict[str, Any]:
    _identifier(proposal_id)
    if apply and (not expected_diff_hash or expected_base_version is None):
        raise ValueError("--apply requires --expected-diff-hash and --expected-base-version")
    if not apply and (expected_diff_hash is not None or expected_base_version is not None):
        raise ValueError("Commit guards are only used with --apply")
    with _engine(workspace, apply) as engine:
        factory = get_session_factory(engine)
        with factory() as session:
            result = _saved(workspace, engine, session, proposal_id)
        if not apply:
            return result
        diff = StateDiff.model_validate(result["diff"])
        if (
            diff.canonical_hash() != expected_diff_hash
            or diff.base_state_version != expected_base_version
        ):
            raise StateWorkflowConflict("Explicit diff/base guards mismatch")

        def precondition(session: Session, existing: CommitOutcomeModel | None) -> None:
            fresh = _saved(workspace, engine, session, proposal_id)
            if (
                fresh["diff_hash"] != expected_diff_hash
                or fresh["diff"]["base_state_version"] != expected_base_version
            ):
                raise StateWorkflowConflict("Proposal changed inside authority transaction")
            if fresh["blockers"]:
                raise ValueError("; ".join(fresh["blockers"]))
            if existing is None and fresh["current_state_version"] != expected_base_version:
                raise StateWorkflowConflict("Base state changed; no automatic rebase")

        with workspace_owner_lock(workspace):
            authority = StateAuthority(workspace, engine=engine)
            outcome = authority.submit_diff(
                diff, run_id=result["run_id"], precondition=precondition
            )
            # Separate recoverable checkpoint: only the durable outcome is authority.
            with workspace_lock(workspace), factory() as session:
                session.connection(execution_options={"irh_immediate_transaction": True})
                durable = session.get(CommitOutcomeModel, diff.idempotency_key)
                if durable is None or durable.diff_hash != outcome.diff_hash:
                    raise ValueError("Cannot finish run without matching durable outcome")
                run = session.get(RunModel, result["run_id"])
                if (
                    run is None
                    or run.lifecycle not in {"WAITING", "FINISHED"}
                    or run.stage != "COMMIT"
                ):
                    raise ValueError("Durable commit exists, but run checkpoint cannot be reopened")
                if run.lifecycle == "WAITING" and run.wait_reason != "PENDING_CANONICAL_COMMIT":
                    raise ValueError("Durable commit exists, but run checkpoint changed")
                run.lifecycle, run.stage, run.wait_reason = "FINISHED", "COMMIT", None
                run.commit_disposition, run.resolution = (
                    durable.disposition,
                    durable.disposition.upper(),
                )
                run.checkpoint_version = durable.resulting_state_version or diff.base_state_version
                session.commit()
        result["status"] = "applied"
        result["outcome"] = outcome.model_dump(mode="json")
        result["canonical_disposition"] = outcome.disposition.value
        return result
