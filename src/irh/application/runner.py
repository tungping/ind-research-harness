"""Controlled Runner state machine orchestrating research run lifecycles."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Protocol

from pydantic import ValidationError
from sqlalchemy import select

from irh.application.planner import ContractPlanner
from irh.application.qa import QAEngine, QAVerdict, extract_clean_subset
from irh.application.scope_guard import (
    ScopeVerdict,
    ScopeViolationError,
    evaluate_question_scope,
    record_scope_guard_audit,
    try_load_workspace_domain_pack,
)
from irh.application.state_authority import StateAuthority
from irh.application.workspace import load_workspace_config
from irh.contracts.canonical import (
    CanonicalLink,
    CanonicalRevision,
    ClaimPayload,
    ConfidenceLevel,
    EvidencePayload,
    LinkRelation,
    ObjectKind,
    ThesisPayload,
    ValidityStatus,
)
from irh.contracts.diff import CreateRevisionOp, DiffOperation, StateDiff
from irh.contracts.research import (
    BudgetRequirements,
    QuestionType,
    ResearchContract,
    ResearchDepth,
)
from irh.contracts.result import ResultPackage
from irh.contracts.review import ReviewResult
from irh.domain.common import (
    IdFactory,
    NumericFact,
    TemporalPrecision,
    TemporalValue,
    WorkspaceMode,
)
from irh.infrastructure.persistence.database import create_sqlite_engine, get_session_factory
from irh.infrastructure.persistence.lock import workspace_lock
from irh.infrastructure.persistence.models import (
    CommitModel,
    ContractModel,
    ProposalModel,
    RunModel,
    RunRecordModel,
)
from irh.ports.clock import Clock, SystemClock


def _build_claim_time_scope(valid_from: str | None, valid_to: str | None) -> TemporalValue | None:
    """Convert optional claim validity window strings into a structured TemporalValue."""
    vf = (valid_from or "").strip()
    vt = (valid_to or "").strip()
    if not vf and not vt:
        return None
    primary = vf or vt
    if "T" in primary:
        precision = TemporalPrecision.INSTANT
    elif re.fullmatch(r"\d{4}-\d{2}-\d{2}", primary):
        precision = TemporalPrecision.DAY
    elif re.fullmatch(r"\d{4}-\d{2}", primary):
        precision = TemporalPrecision.MONTH
    elif re.fullmatch(r"(?:\d{4}-?Q[1-4]|(?:CY|FY)\d{2,4}Q[1-4])", primary, re.IGNORECASE):
        precision = TemporalPrecision.QUARTER
    elif re.fullmatch(r"\d{4}", primary):
        precision = TemporalPrecision.YEAR
    else:
        precision = TemporalPrecision.UNKNOWN
    raw_text = f"{vf}..{vt}" if vf and vt else primary
    return TemporalValue(
        raw_text=raw_text,
        normalized_value=primary,
        precision=precision,
        basis="claim_validity_window",
    )


def _dedup_numeric_facts(facts: list[NumericFact]) -> list[NumericFact]:
    """Deduplicate NumericFact entries while preserving first-seen order."""
    seen: set[str] = set()
    result: list[NumericFact] = []
    for nf in facts:
        key = json.dumps(nf.model_dump(mode="json"), sort_keys=True, ensure_ascii=False)
        if key not in seen:
            seen.add(key)
            result.append(nf)
    return result


def build_result_diff(
    contract: ResearchContract,
    pkg: ResultPackage,
    qa_digest: str,
    mode: WorkspaceMode,
    *,
    controlled_support: bool = False,
) -> StateDiff:
    """Pure existing Runner mapping shared by the controlled proposal interface."""
    operations: list[DiffOperation] = []
    claim_by_id = {c.claim_id: c for c in pkg.proposed_claims}
    claim_time_scopes: dict[str, TemporalValue | None] = {}
    used_object_ids: set[str] = (
        {c.claim_id for c in pkg.proposed_claims}
        | {t.thesis_id for t in pkg.proposed_theses}
        | {e.evidence_id for e in pkg.proposed_evidence}
    )

    # Convert claims
    for clm in pkg.proposed_claims:
        claim_links = [
            CanonicalLink(
                owner_id=clm.claim_id,
                owner_revision=1,
                target_id=lnk.target_id,
                target_revision=1,
                relation=lnk.relation,
                rationale=f"Claim link: {lnk.relation.value}",
            )
            for lnk in pkg.proposed_links
            if lnk.source_id == clm.claim_id and lnk.source_id != lnk.target_id
        ]
        claim_time_scope = _build_claim_time_scope(clm.valid_from, clm.valid_to)
        claim_time_scopes[clm.claim_id] = claim_time_scope

        op = CreateRevisionOp(
            revision=CanonicalRevision(
                object_id=clm.claim_id,
                revision=1,
                kind=ObjectKind.CLAIM,
                topic_id=contract.topic_id,
                validity=ValidityStatus.ACTIVE,
                confidence=clm.confidence,
                payload=ClaimPayload(
                    claim_type=clm.claim_type,
                    subject=clm.title,
                    statement=clm.statement,
                    time_scope=claim_time_scope,
                    applicable_scope="general",
                ).model_dump(),
                search_text=f"{clm.title} {clm.statement}",
            ),
            links=claim_links,
        )
        operations.append(op)

    # Convert theses
    for ths in pkg.proposed_theses:
        thesis_links = [
            CanonicalLink(
                owner_id=ths.thesis_id,
                owner_revision=1,
                target_id=lnk.target_id,
                target_revision=1,
                relation=lnk.relation,
                rationale=f"Thesis link: {lnk.relation.value}",
            )
            for lnk in pkg.proposed_links
            if lnk.source_id == ths.thesis_id and lnk.source_id != lnk.target_id
        ]

        op = CreateRevisionOp(
            revision=CanonicalRevision(
                object_id=ths.thesis_id,
                revision=1,
                kind=ObjectKind.THESIS,
                topic_id=contract.topic_id,
                validity=ValidityStatus.ACTIVE,
                confidence=ths.confidence,
                payload=ThesisPayload(
                    statement=ths.statement,
                    hypothesis=ths.title,
                    competing_hypotheses=[],
                    falsifiers=ths.falsifiers,
                ).model_dump(),
                search_text=f"{ths.title} {ths.statement}",
            ),
            links=thesis_links,
        )
        operations.append(op)

    # Convert explicit evidence and record covered citations/claims
    covered_full: set[tuple[str, str, str, str]] = set()
    covered_quote: set[tuple[str, str, str]] = set()
    claim_facts_attached: set[str] = set()

    for ev in pkg.proposed_evidence:
        parent_claim = claim_by_id.get(ev.claim_id)
        raw_facts: list[NumericFact] = []
        if parent_claim is not None:
            for cit in parent_claim.citations:
                if cit.numeric_fact is not None and (
                    (cit.snapshot_id, cit.locator) == (ev.snapshot_id, ev.locator)
                    or cit.quote == ev.quote
                ):
                    raw_facts.append(cit.numeric_fact)
            if ev.claim_id not in claim_facts_attached:
                raw_facts.extend(parent_claim.numeric_facts)
                claim_facts_attached.add(ev.claim_id)
        ev_numeric_facts = _dedup_numeric_facts(raw_facts)
        claim_time_scope = claim_time_scopes.get(ev.claim_id)
        temporal_facts = [claim_time_scope] if claim_time_scope is not None else []

        covered_full.add((ev.claim_id, ev.snapshot_id, ev.locator, ev.quote))
        covered_quote.add((ev.claim_id, ev.snapshot_id, ev.quote))

        op = CreateRevisionOp(
            revision=CanonicalRevision(
                object_id=ev.evidence_id,
                revision=1,
                kind=ObjectKind.EVIDENCE,
                topic_id=contract.topic_id,
                validity=ValidityStatus.ACTIVE,
                confidence=ConfidenceLevel.HIGH,
                payload=EvidencePayload(
                    snapshot_id=ev.snapshot_id,
                    locator=ev.locator,
                    extracted_text=ev.quote,
                    numeric_facts=ev_numeric_facts,
                    temporal_facts=temporal_facts,
                ).model_dump(),
                search_text=ev.quote,
            ),
            links=[]
            if controlled_support
            else [
                CanonicalLink(
                    owner_id=ev.evidence_id,
                    owner_revision=1,
                    target_id=ev.claim_id,
                    target_revision=1,
                    relation=LinkRelation.SUPPORTS,
                    rationale="Supporting evidence",
                )
            ],
        )
        operations.append(op)

    # Synthesize evidence revisions for any claim citations not covered by explicit evidence
    for clm in pkg.proposed_claims:
        claim_time_scope = claim_time_scopes.get(clm.claim_id)
        temporal_facts = [claim_time_scope] if claim_time_scope is not None else []
        for idx, cit in enumerate(clm.citations):
            if (clm.claim_id, cit.snapshot_id, cit.locator, cit.quote) in covered_full or (
                clm.claim_id,
                cit.snapshot_id,
                cit.quote,
            ) in covered_quote:
                continue

            base_id = f"ev-{IdFactory.make_id(mode, seed=f'ev-{contract.run_id}-{clm.claim_id}-{idx}-{cit.snapshot_id}-{cit.locator}')[:12]}"
            ev_id = base_id
            suffix = 2
            while ev_id in used_object_ids:
                ev_id = f"{base_id}-{suffix}"
                suffix += 1
            used_object_ids.add(ev_id)

            raw_facts = []
            if cit.numeric_fact is not None:
                raw_facts.append(cit.numeric_fact)
            if clm.claim_id not in claim_facts_attached:
                raw_facts.extend(clm.numeric_facts)
                claim_facts_attached.add(clm.claim_id)
            ev_numeric_facts = _dedup_numeric_facts(raw_facts)

            op = CreateRevisionOp(
                revision=CanonicalRevision(
                    object_id=ev_id,
                    revision=1,
                    kind=ObjectKind.EVIDENCE,
                    topic_id=contract.topic_id,
                    validity=ValidityStatus.ACTIVE,
                    confidence=clm.confidence,
                    payload=EvidencePayload(
                        snapshot_id=cit.snapshot_id,
                        locator=cit.locator,
                        extracted_text=cit.quote,
                        numeric_facts=ev_numeric_facts,
                        temporal_facts=temporal_facts,
                    ).model_dump(),
                    search_text=cit.quote,
                ),
                links=[]
                if controlled_support
                else [
                    CanonicalLink(
                        owner_id=ev_id,
                        owner_revision=1,
                        target_id=clm.claim_id,
                        target_revision=1,
                        relation=LinkRelation.SUPPORTS,
                        rationale="Supporting citation evidence",
                    )
                ],
            )
            operations.append(op)

    diff_id = IdFactory.make_id(mode, seed=f"diff-{contract.run_id}-{pkg.compute_hash()[:16]}")
    idempotency_key = f"idem-{contract.run_id}-{pkg.compute_hash()[:16]}"

    return StateDiff(
        diff_id=diff_id,
        topic_id=contract.topic_id,
        base_state_version=contract.base_state_version,
        policy_version=contract.policy_id,
        idempotency_key=idempotency_key,
        operations=operations,
        qa_record_digest=qa_digest,
        reason=f"Diff generated from research run {contract.run_id}",
        simulated=pkg.simulated,
    )


class ResearchExecutor(Protocol):
    """Protocol for research executors executing a planned research contract."""

    def execute(self, contract: ResearchContract) -> ResultPackage: ...


class RunnerExecutionError(Exception):
    """Error during run orchestration."""

    def __init__(self, message: str, *, evidence_record_id: str | None = None) -> None:
        super().__init__(message)
        self.evidence_record_id = evidence_record_id


class ControlledRunner:
    """State machine managing execution through discrete checkpoints."""

    def __init__(self, workspace_path: Path, clock: Clock | None = None) -> None:
        self.workspace_path = workspace_path
        self.clock = clock or SystemClock()
        self.ws_config = load_workspace_config(workspace_path)
        self.db_path = workspace_path / "state.sqlite3"
        self.engine = create_sqlite_engine(self.db_path)
        self.session_factory = get_session_factory(self.engine)
        self.last_built_diff: StateDiff | None = None

    def close(self) -> None:
        self.engine.dispose()

    def create_run(
        self,
        question: str,
        question_type: QuestionType = QuestionType.FACTUAL,
        purpose: str = "Investigate question",
        depth: ResearchDepth = ResearchDepth.STANDARD,
        run_id: str | None = None,
        budget: BudgetRequirements | None = None,
        permitted_source_ids: list[str] | None = None,
        permitted_artifact_hashes: list[str] | None = None,
        *,
        enforce_scope_guard: bool = True,
    ) -> tuple[str, ResearchContract]:
        """Initialize a new research run and plan its contract."""
        if enforce_scope_guard:
            scope_res = evaluate_question_scope(
                question,
                purpose=purpose,
                domain_pack=try_load_workspace_domain_pack(self.workspace_path),
            )
            if scope_res.verdict != ScopeVerdict.ALLOWED:
                record_scope_guard_audit(
                    self.workspace_path,
                    stage="create_run",
                    result=scope_res,
                    text=question,
                    purpose=purpose,
                    clock=self.clock,
                )
                raise ScopeViolationError(scope_res)
        with workspace_lock(self.workspace_path):
            planner = ContractPlanner(self.workspace_path, clock=self.clock)
            contract = planner.plan_contract(
                question=question,
                question_type=question_type,
                purpose=purpose,
                depth=depth,
                run_id=run_id,
                budget=budget,
                permitted_source_ids=permitted_source_ids,
                permitted_artifact_hashes=permitted_artifact_hashes,
            )
            return contract.run_id, contract

    def execute_run(
        self,
        run_id: str,
        executor: ResearchExecutor | None = None,
        review_result: ReviewResult | None = None,
        result_package: ResultPackage | None = None,
        stop_at_review: bool = False,
    ) -> RunModel:
        """Advance run through execution stages."""
        # 1. Fetch run entity and contract
        existing_commit_ver: int | None = None
        contract_validation_payload: dict[str, object] | None = None
        contract_record_digest = ""
        with self.session_factory() as session:
            run = session.get(RunModel, run_id)
            if not run:
                raise RunnerExecutionError(f"Run '{run_id}' not found.")

            if run.lifecycle in ("FINISHED", "CANCELLED"):
                return run

            # Check if this run already produced a commit (e.g. crash after commit before response)
            existing_commit = (
                session.execute(select(CommitModel).where(CommitModel.run_id == run_id))
                .scalars()
                .first()
            )
            if existing_commit is not None:
                existing_commit_ver = existing_commit.state_version

        if existing_commit_ver is not None:
            self._update_run_state(
                run_id=run_id,
                lifecycle="FINISHED",
                stage="COMMIT",
                resolution="COMMITTED",
                commit_disposition="committed",
                checkpoint_version=existing_commit_ver,
            )
            with self.session_factory() as s2:
                return s2.get(RunModel, run_id)  # type: ignore[return-value]

        with self.session_factory() as session:
            c_row = (
                session.execute(select(ContractModel).where(ContractModel.run_id == run_id))
                .scalars()
                .first()
            )
            if not c_row:
                raise RunnerExecutionError(f"Contract for run '{run_id}' not found.")

            rec = (
                session.execute(
                    select(RunRecordModel).where(
                        RunRecordModel.run_id == run_id,
                        RunRecordModel.record_kind == "research_contract",
                    )
                )
                .scalars()
                .first()
            )
            if not rec:
                raise RunnerExecutionError(f"Research contract record missing for run '{run_id}'.")

            contract_record_digest = rec.input_digest
            try:
                contract = ResearchContract.model_validate_json(rec.payload_json)
            except ValidationError as exc:
                issues = [
                    {
                        "field": ".".join(str(part) for part in issue["loc"]) or "$",
                        "code": str(issue["type"]),
                        "message": str(issue["msg"]),
                    }
                    for issue in exc.errors(include_input=False)
                ]
                contract_validation_payload = {
                    "contract_id": c_row.contract_id,
                    "contract_version": c_row.version,
                    "issues": issues,
                    "outcome": "failed",
                    "validation": "research_contract",
                }
                contract = None

            if contract is not None:
                binding_issues: list[dict[str, str]] = []
                if contract.run_id != run_id:
                    binding_issues.append(
                        {
                            "field": "run_id",
                            "code": "run_binding_mismatch",
                            "message": "The Research Contract references a different Run.",
                        }
                    )
                if contract.contract_id != c_row.contract_id or contract.version != c_row.version:
                    binding_issues.append(
                        {
                            "field": "contract_id/version",
                            "code": "contract_binding_mismatch",
                            "message": "The Research Contract identity differs from its stored row.",
                        }
                    )
                if contract.compute_hash() != c_row.payload_hash:
                    binding_issues.append(
                        {
                            "field": "payload_hash",
                            "code": "contract_payload_hash_mismatch",
                            "message": "The Research Contract payload does not match its stored hash.",
                        }
                    )
                if binding_issues:
                    contract_validation_payload = {
                        "contract_id": c_row.contract_id,
                        "contract_version": c_row.version,
                        "issues": binding_issues,
                        "outcome": "failed",
                        "validation": "research_contract",
                    }

        if contract_validation_payload is not None:
            evidence_record_id = self._record_run_step(
                run_id=run_id,
                record_kind="contract_validation_failure",
                stage="NORMALIZE",
                input_digest=contract_record_digest or "invalid-contract",
                payload_json=json.dumps(contract_validation_payload, sort_keys=True),
            )
            self._update_run_state(
                run_id=run_id,
                lifecycle="FINISHED",
                stage="NORMALIZE",
                wait_reason="CONTRACT_INVALID",
                resolution="REJECTED",
                commit_disposition="REJECTED",
            )
            raise RunnerExecutionError(
                f"Stored Research Contract for Run '{run_id}' failed validation.",
                evidence_record_id=evidence_record_id,
            )

        if contract is None:
            raise RunnerExecutionError(f"Contract for Run '{run_id}' is unavailable.")

        # Persist the trust boundary before invoking the provider; recovery must retain it.
        if getattr(executor, "requires_independent_review", False):
            self._record_run_step(
                run_id=run_id,
                record_kind="independent_review_required",
                stage="NORMALIZE",
                input_digest=contract.compute_hash(),
                payload_json="true",
            )
        with self.session_factory() as session:
            requires_review = (
                session.execute(
                    select(RunRecordModel).where(
                        RunRecordModel.run_id == run_id,
                        RunRecordModel.record_kind == "independent_review_required",
                    )
                )
                .scalars()
                .first()
                is not None
            )
            saved = (
                session.execute(
                    select(RunRecordModel).where(
                        RunRecordModel.run_id == run_id,
                        RunRecordModel.record_kind == "executor_result",
                    )
                )
                .scalars()
                .first()
            )
            if requires_review and result_package is None and saved is not None:
                result_package = ResultPackage.model_validate_json(saved.payload_json)

        # 2. Obtain result package (via executor, explicit package, or prior record)
        package: ResultPackage | None = result_package
        if package is None and executor is not None:
            try:
                package = executor.execute(contract)
            except Exception as exc:
                self._update_run_state(
                    run_id=run_id,
                    lifecycle="WAITING",
                    stage="NORMALIZE",
                    wait_reason=f"EXECUTOR_FAILED: {exc}",
                )
                self._record_run_step(
                    run_id=run_id,
                    record_kind="executor_failure",
                    stage="NORMALIZE",
                    input_digest="failure",
                    payload_json=json.dumps(
                        {
                            "outcome": "failed",
                            "exception_type": type(exc).__name__,
                            "error": str(exc),
                        }
                    ),
                )
                raise
        elif package is None:
            # Check if an executor result was previously recorded
            with self.session_factory() as session:
                res_rec = (
                    session.execute(
                        select(RunRecordModel).where(
                            RunRecordModel.run_id == run_id,
                            RunRecordModel.record_kind == "executor_result",
                        )
                    )
                    .scalars()
                    .first()
                )
                if res_rec:
                    package = ResultPackage.model_validate_json(res_rec.payload_json)

        if package is None:
            # Awaiting human/relay result package
            self._update_run_state(
                run_id=run_id,
                lifecycle="WAITING",
                stage="NORMALIZE",
                wait_reason="HUMAN_RELAY",
            )
            with self.session_factory() as session:
                return session.get(RunModel, run_id)  # type: ignore[return-value]

        # Record result package if newly generated
        self._record_run_step(
            run_id=run_id,
            record_kind="executor_result",
            stage="NORMALIZE",
            input_digest=package.compute_hash(),
            payload_json=package.canonical_json(),
        )

        if stop_at_review or (requires_review and review_result is None):
            self._update_run_state(
                run_id=run_id,
                lifecycle="WAITING",
                stage="REVIEW",
                wait_reason="PENDING_INDEPENDENT_REVIEW",
            )
            with self.session_factory() as session:
                return session.get(RunModel, run_id)  # type: ignore[return-value]

        # 3. Deterministic QA Gate
        qa_engine = QAEngine(self.workspace_path, clock=self.clock)
        qa_report = qa_engine.evaluate(
            contract, package, review_result, require_independent_review=requires_review
        )
        qa_engine.close()

        if qa_report.overall_verdict == QAVerdict.NEEDS_REVIEW:
            self._update_run_state(
                run_id=run_id,
                lifecycle="WAITING",
                stage="VERIFY",
                wait_reason="NEEDS_REVIEW",
            )
            with self.session_factory() as session:
                return session.get(RunModel, run_id)  # type: ignore[return-value]

        active_pkg = package
        if qa_report.overall_verdict == QAVerdict.FAIL:
            has_security_fail = any(
                c.rule_id.startswith("QA-SEC-") and c.verdict == QAVerdict.FAIL
                for c in qa_report.checks
            )
            if has_security_fail:
                self._update_run_state(
                    run_id=run_id,
                    lifecycle="FINISHED",
                    stage="VERIFY",
                    resolution="REJECTED",
                    commit_disposition="REJECTED",
                )
                with self.session_factory() as session:
                    return session.get(RunModel, run_id)  # type: ignore[return-value]
            # Attempt independent clean subset extraction
            failed_targets = {c.target_id for c in qa_report.checks if c.verdict == QAVerdict.FAIL}
            subset_pkg, _ = extract_clean_subset(package, failed_targets, qa_report=qa_report)
            if subset_pkg.proposed_claims:
                qa_engine2 = QAEngine(self.workspace_path, clock=self.clock)
                qa_report2 = qa_engine2.evaluate(
                    contract, subset_pkg, review_result, require_independent_review=requires_review
                )
                qa_engine2.close()
                if qa_report2.overall_verdict == QAVerdict.PASS:
                    active_pkg = subset_pkg
                    qa_report = qa_report2
                else:
                    self._update_run_state(
                        run_id=run_id,
                        lifecycle="FINISHED",
                        stage="VERIFY",
                        resolution="REJECTED",
                        commit_disposition="REJECTED",
                    )
                    with self.session_factory() as session:
                        return session.get(RunModel, run_id)  # type: ignore[return-value]
            else:
                self._update_run_state(
                    run_id=run_id,
                    lifecycle="FINISHED",
                    stage="VERIFY",
                    resolution="REJECTED",
                    commit_disposition="REJECTED",
                )
                with self.session_factory() as session:
                    return session.get(RunModel, run_id)  # type: ignore[return-value]

        # 4. Construct StateDiff from proposals
        diff = self._build_diff(contract, active_pkg, qa_report.qa_digest)
        self.last_built_diff = diff

        with self.session_factory() as session:
            proposal = ProposalModel(
                proposal_id=diff.diff_id,
                contract_id=contract.contract_id,
                contract_version=contract.version,
                base_state_version=diff.base_state_version,
                diff_hash=diff.canonical_hash(),
                payload_json=diff.model_dump_json(),
            )
            session.merge(proposal)
            session.commit()

        # 5. Submit to StateAuthority
        authority = StateAuthority(self.workspace_path, clock=self.clock)
        outcome = authority.submit_diff(diff, run_id=run_id)
        authority.close()

        # 6. Update Run to FINISHED with disposition
        commit_disp = outcome.disposition.value
        res_val = (
            "COMMITTED"
            if outcome.disposition.value == "committed"
            else outcome.disposition.value.upper()
        )
        ckpt_ver = outcome.resulting_state_version or contract.base_state_version

        self._update_run_state(
            run_id=run_id,
            lifecycle="FINISHED",
            stage="COMMIT",
            resolution=res_val,
            commit_disposition=commit_disp,
            checkpoint_version=ckpt_ver,
        )

        with self.session_factory() as session:
            return session.get(RunModel, run_id)  # type: ignore[return-value]

    def resume_run(
        self,
        run_id: str,
        case_id: str | None = None,
        result_package: ResultPackage | None = None,
        review_result: ReviewResult | None = None,
    ) -> RunModel:
        """Resume a waiting research run, checking expiry, relay imports, and advancing."""
        from datetime import datetime

        from irh.application.budget import BudgetService, load_budget_policy

        is_expired = False
        with self.session_factory() as session:
            run = session.get(RunModel, run_id)
            if not run:
                raise RunnerExecutionError(f"Run '{run_id}' not found.")

            if run.lifecycle in ("FINISHED", "CANCELLED"):
                return run

            # Check contract expiration against policy
            policy = load_budget_policy(self.workspace_path)
            rec = (
                session.execute(
                    select(RunRecordModel).where(
                        RunRecordModel.run_id == run_id,
                        RunRecordModel.record_kind == "research_contract",
                    )
                )
                .scalars()
                .first()
            )
            if rec:
                created_dt = datetime.fromisoformat(rec.created_at)
                now_dt = self.clock.now()
                # Ensure tz awareness consistency if needed
                if created_dt.tzinfo is not None and now_dt.tzinfo is None:
                    from datetime import UTC

                    now_dt = now_dt.replace(tzinfo=UTC)
                elif created_dt.tzinfo is None and now_dt.tzinfo is not None:
                    created_dt = created_dt.replace(tzinfo=now_dt.tzinfo)

                diff_seconds = (now_dt - created_dt).total_seconds()
                if diff_seconds > policy.wait_expiry_hours * 3600:
                    is_expired = True

        if is_expired:
            self._update_run_state(
                run_id=run_id,
                lifecycle="FINISHED",
                stage="ABORT",
                wait_reason="CONTRACT_EXPIRED",
                resolution="UNRESOLVED",
                completeness="TIMEOUT",
            )
            budget_svc = BudgetService(self.workspace_path, self.clock)
            budget_svc.release_run_reservations(run_id)
            budget_svc.close()
            with self.session_factory() as s2:
                return s2.get(RunModel, run_id)  # type: ignore[return-value]

        # Check for imported relay result package if none provided
        pkg = result_package
        rev = review_result

        if pkg is None:
            import_dir = self.workspace_path / "exchanges" / "import" / run_id
            if import_dir.is_dir() and (import_dir / "exchange-manifest.json").is_file():
                from irh.application.relay import import_research_relay

                pkg = import_research_relay(self.workspace_path, import_dir, clock=self.clock)
            elif import_dir.is_dir() and (import_dir / "result.json").is_file():
                pkg_data = (import_dir / "result.json").read_text(encoding="utf-8")
                pkg = ResultPackage.model_validate_json(pkg_data)

            if import_dir.is_dir() and (import_dir / "review.json").is_file() and rev is None:
                rev_data = (import_dir / "review.json").read_text(encoding="utf-8")
                rev = ReviewResult.model_validate_json(rev_data)

        if pkg is None and case_id is not None:
            case_result_path = (
                Path("tests/fixtures/acceptance") / case_id / "recorded-execution" / "result.json"
            )
            if case_result_path.is_file():
                pkg = ResultPackage.model_validate_json(
                    case_result_path.read_text(encoding="utf-8")
                )

        if pkg is None:
            # Check if an executor result was previously recorded (e.g. paused at REVIEW stage)
            with self.session_factory() as session:
                res_rec = (
                    session.execute(
                        select(RunRecordModel).where(
                            RunRecordModel.run_id == run_id,
                            RunRecordModel.record_kind == "executor_result",
                        )
                    )
                    .scalars()
                    .first()
                )
                if res_rec:
                    pkg = ResultPackage.model_validate_json(res_rec.payload_json)

        if pkg is not None:
            return self.execute_run(run_id, result_package=pkg, review_result=rev)

        # Still waiting for input
        self._update_run_state(
            run_id=run_id,
            lifecycle="WAITING",
            stage="NORMALIZE",
            wait_reason="HUMAN_RELAY",
        )
        with self.session_factory() as session:
            return session.get(RunModel, run_id)  # type: ignore[return-value]

    def cancel_run(self, run_id: str, reason: str = "Cancelled by user") -> RunModel:
        """Cancel an in-flight or waiting run and release its budget reservations."""
        from irh.application.budget import BudgetService

        with self.session_factory() as session:
            run = session.get(RunModel, run_id)
            if not run:
                raise RunnerExecutionError(f"Run '{run_id}' not found.")
            if run.lifecycle in ("FINISHED", "CANCELLED"):
                return run

        self._update_run_state(
            run_id=run_id,
            lifecycle="CANCELLED",
            stage="ABORT",
            wait_reason=reason,
            resolution="CANCELLED",
            completeness="ABORTED",
        )

        budget_svc = BudgetService(self.workspace_path, self.clock)
        budget_svc.release_run_reservations(run_id)
        budget_svc.close()

        with self.session_factory() as session:
            return session.get(RunModel, run_id)  # type: ignore[return-value]

    def _build_diff(
        self,
        contract: ResearchContract,
        pkg: ResultPackage,
        qa_digest: str,
    ) -> StateDiff:
        return build_result_diff(contract, pkg, qa_digest, self.ws_config.mode)

    def _update_run_state(
        self,
        run_id: str,
        lifecycle: str,
        stage: str,
        wait_reason: str | None = None,
        completeness: str | None = None,
        resolution: str | None = None,
        commit_disposition: str | None = None,
        checkpoint_version: int | None = None,
    ) -> None:
        with self.session_factory() as session:
            run = session.get(RunModel, run_id)
            if run:
                run.lifecycle = lifecycle
                run.stage = stage
                run.wait_reason = wait_reason
                if completeness is not None:
                    run.completeness = completeness
                if resolution is not None:
                    run.resolution = resolution
                if commit_disposition is not None:
                    run.commit_disposition = commit_disposition
                if checkpoint_version is not None:
                    run.checkpoint_version = checkpoint_version
                session.commit()

    def _record_run_step(
        self,
        run_id: str,
        record_kind: str,
        stage: str,
        input_digest: str,
        payload_json: str,
    ) -> str:
        from sqlalchemy import func

        with self.session_factory() as session:
            existing_count = (
                session.query(func.count(RunRecordModel.record_id))
                .filter(
                    RunRecordModel.run_id == run_id,
                    RunRecordModel.record_kind == record_kind,
                )
                .scalar()
                or 0
            )
            attempt_no = existing_count + 1
            rec_id = IdFactory.make_id(
                self.ws_config.mode,
                seed=f"rec-{run_id}-{record_kind}-att{attempt_no}",
            )
            run_rec = RunRecordModel(
                record_id=rec_id,
                run_id=run_id,
                record_kind=record_kind,
                stage=stage,
                attempt_no=attempt_no,
                input_digest=input_digest,
                artifact_hash=None,
                payload_json=payload_json,
                created_at=self.clock.now_iso(),
            )
            session.add(run_rec)
            session.commit()
            return rec_id
