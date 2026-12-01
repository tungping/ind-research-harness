"""End-to-end research review ('irh run review') and porcelain 'irh ask' workflow service."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from irh.application.cli_config import load_effective_cli_config
from irh.application.quick_add import quick_search_and_ingest
from irh.application.review import build_blind_review_task, build_compare_review_task
from irh.application.runner import ControlledRunner
from irh.application.scope_guard import (
    ScopeVerdict,
    ScopeViolationError,
    evaluate_question_scope_with_llm,
    evaluate_search_query_scope,
    record_scope_guard_audit,
    try_load_workspace_domain_pack,
)
from irh.application.watch_plan import build_second_hop_work_items
from irh.application.workspace import load_workspace_config
from irh.contracts.research import (
    BudgetRequirements,
    QuestionType,
    ResearchContract,
    ResearchDepth,
)
from irh.contracts.result import ResultPackage
from irh.contracts.review import ReviewPhase, ReviewResult, ReviewResultItem, ReviewVerdict
from irh.domain.common import IdFactory
from irh.infrastructure.artifacts.store import ArtifactStore
from irh.infrastructure.executors.call_ledger import (
    get_real_call_ledger,
    is_real_execution_opted_in,
)
from irh.infrastructure.executors.capabilities import probe_provider_capability
from irh.infrastructure.executors.fixture import FixtureExecutor
from irh.infrastructure.executors.subscribed import SubscribedAgentExecutor
from irh.infrastructure.executors.subscribed_reviewer import SubscribedReviewer
from irh.infrastructure.persistence.database import create_sqlite_engine, get_session_factory
from irh.infrastructure.persistence.models import (
    ContractModel,
    RunModel,
    RunRecordModel,
    SourceSnapshotModel,
)
from irh.ports.clock import Clock, SystemClock


class RunReviewOutcome(BaseModel):
    """Structured result of executing 2-phase review and advancing a waiting run."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    contract_id: str
    reviewer_id: str
    blind_review_id: str | None = None
    compare_review_id: str
    review_verdict: str
    lifecycle: str
    stage: str
    resolution: str | None = None
    commit_disposition: str | None = None
    checkpoint_version: int
    wait_reason: str | None = None
    identified_gaps: list[str] = Field(default_factory=list)
    review_hold_items: list[str] = Field(default_factory=list)


class AskWorkflowResult(BaseModel):
    """Structured result of an end-to-end 'irh ask' porcelain workflow."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    contract_id: str
    question: str
    question_type: str
    depth: str
    base_state_version: int
    permitted_snapshots_count: int
    executor_mode: str
    executor_identity: str
    reviewer_identity: str | None = None
    proposed_claims_count: int = 0
    proposed_theses_count: int = 0
    proposed_claims: list[dict[str, Any]] = Field(default_factory=list)
    proposed_theses: list[dict[str, Any]] = Field(default_factory=list)
    search_queries_used: list[str] = Field(default_factory=list)
    second_hop_queries_used: list[str] = Field(default_factory=list)
    second_hop_ingested_sources: int = 0
    second_hop_run_id: str | None = None
    second_hop_resolution: str | None = None
    second_hop_commit_disposition: str | None = None
    second_hop_claims_count: int = 0
    second_hop_theses_count: int = 0
    review_verdict: str | None = None
    lifecycle: str
    stage: str
    resolution: str | None = None
    commit_disposition: str | None = None
    resulting_state_version: int
    steps_completed: list[str] = Field(default_factory=list)


def _load_stored_contract_and_package(
    workspace_path: Path, run_id: str
) -> tuple[ResearchContract, ResultPackage]:
    engine = create_sqlite_engine(workspace_path / "state.sqlite3")
    session_factory = get_session_factory(engine)
    try:
        with session_factory() as session:
            run_row = session.get(RunModel, run_id)
            if run_row is None:
                raise ValueError(f"Run '{run_id}' not found in workspace.")

            c_row = (
                session.execute(
                    select(ContractModel)
                    .where(ContractModel.run_id == run_id)
                    .order_by(ContractModel.version.desc())
                )
                .scalars()
                .first()
            )
            c_rec = (
                session.execute(
                    select(RunRecordModel)
                    .where(
                        RunRecordModel.run_id == run_id,
                        RunRecordModel.record_kind == "research_contract",
                    )
                    .order_by(RunRecordModel.attempt_no.desc())
                )
                .scalars()
                .first()
            )
            if c_row is None or c_rec is None:
                raise ValueError(f"No stored ResearchContract found for Run '{run_id}'.")

            pkg_rec = (
                session.execute(
                    select(RunRecordModel)
                    .where(
                        RunRecordModel.run_id == run_id,
                        RunRecordModel.record_kind == "executor_result",
                    )
                    .order_by(RunRecordModel.attempt_no.desc())
                )
                .scalars()
                .first()
            )
            if pkg_rec is None:
                raise ValueError(
                    f"Run '{run_id}' has no stored executor_result yet; run 'irh run execute' first."
                )

            contract = ResearchContract.model_validate_json(c_rec.payload_json)
            package = ResultPackage.model_validate_json(pkg_rec.payload_json)
            return contract, package
    finally:
        engine.dispose()


def _build_fixture_compare_review(
    workspace_path: Path,
    contract: ResearchContract,
    package: ResultPackage,
    review_fixture_path: Path | None,
    clock: Clock,
) -> tuple[ReviewResult | None, ReviewResult]:
    ws_config = load_workspace_config(workspace_path)
    blind_task = build_blind_review_task(workspace_path, contract, clock=clock)
    now_iso = clock.now_iso()

    blind_res = ReviewResult(
        result_id=IdFactory.make_id(ws_config.mode, seed=f"rr-blind-fix-{blind_task.task_id}"),
        task_id=blind_task.task_id,
        task_hash=blind_task.compute_hash(),
        reviewer_id="fixture-reviewer",
        phase=ReviewPhase.BLIND,
        verdict=ReviewVerdict.APPROVE,
        items=[],
        material_access="local_permitted_artifacts",
        identified_gaps=[],
        simulated=True,
        created_at=now_iso,
    )

    compare_task = build_compare_review_task(
        workspace_path,
        contract,
        package,
        blind_review_hash=blind_res.compute_hash(),
        clock=clock,
    )

    if review_fixture_path is not None and not review_fixture_path.is_file():
        raise FileNotFoundError(f"Review fixture file not found: {review_fixture_path}")

    compare_res: ReviewResult
    if review_fixture_path is not None:
        raw_data = json.loads(review_fixture_path.read_text(encoding="utf-8"))
        if "task_id" in raw_data and "task_hash" in raw_data:
            raw_data["task_id"] = compare_task.task_id
            raw_data["task_hash"] = compare_task.compute_hash()
            raw_data["simulated"] = True
            compare_res = ReviewResult.model_validate(raw_data)
        else:
            verdict = ReviewVerdict(str(raw_data.get("verdict", "APPROVE")).upper())
            items = [ReviewResultItem.model_validate(item) for item in raw_data.get("items", [])]
            compare_res = ReviewResult(
                result_id=IdFactory.make_id(
                    ws_config.mode, seed=f"rr-compare-fix-{compare_task.task_id}"
                ),
                task_id=compare_task.task_id,
                task_hash=compare_task.compute_hash(),
                reviewer_id="fixture-reviewer",
                phase=ReviewPhase.COMPARE,
                verdict=verdict,
                items=items,
                material_access="local_permitted_artifacts",
                identified_gaps=[],
                simulated=True,
                created_at=now_iso,
            )
    else:
        verdict = ReviewVerdict.APPROVE
        items = [
            ReviewResultItem(
                target_id=clm.claim_id,
                verdict=ReviewVerdict.APPROVE,
                rule_id="QA-REV-03",
                reason=f"Verified claim '{clm.claim_id}' against permitted snapshot citations.",
                citations=[cit.quote for cit in clm.citations if cit.quote.strip()]
                or [clm.statement],
            )
            for clm in package.proposed_claims
        ]
        compare_res = ReviewResult(
            result_id=IdFactory.make_id(
                ws_config.mode, seed=f"rr-compare-fix-{compare_task.task_id}"
            ),
            task_id=compare_task.task_id,
            task_hash=compare_task.compute_hash(),
            reviewer_id="fixture-reviewer",
            phase=ReviewPhase.COMPARE,
            verdict=verdict,
            items=items,
            material_access="local_permitted_artifacts",
            identified_gaps=[],
            simulated=True,
            created_at=now_iso,
        )
    # Persist review_results and review_materials manifests for QA-REV-10 verification
    for directory in ("review_results", "review_materials"):
        (workspace_path / directory).mkdir(parents=True, exist_ok=True)

    store = ArtifactStore(workspace_path, readonly=True)
    engine = create_sqlite_engine(workspace_path / "state.sqlite3")
    session_factory = get_session_factory(engine)
    materials: dict[str, dict[str, str]] = {}
    try:
        with session_factory() as session:
            for s_id in contract.permitted_source_ids:
                snap = (
                    session.execute(
                        select(SourceSnapshotModel)
                        .where(SourceSnapshotModel.source_id == s_id)
                        .order_by(SourceSnapshotModel.acquired_at.desc())
                    )
                    .scalars()
                    .first()
                )
                if snap is not None:
                    art_hash = (
                        snap.normalized_hash
                        if snap.normalized_hash in contract.permitted_artifact_hashes
                        else snap.raw_hash
                    )
                    txt = store.retrieve(art_hash).decode("utf-8", errors="replace")
                    materials[s_id] = {
                        "snapshot_id": snap.snapshot_id,
                        "artifact_hash": art_hash,
                        "text": txt,
                    }
    finally:
        engine.dispose()

    for res in (blind_res, compare_res):
        (workspace_path / "review_results" / f"{res.result_id}.json").write_text(
            res.canonical_json(), encoding="utf-8"
        )
        (workspace_path / "review_materials" / f"{res.result_id}.json").write_text(
            json.dumps(materials, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )
    return blind_res, compare_res


def review_and_advance_run(
    workspace_path: Path,
    run_id: str,
    *,
    reviewer_provider: str | None = None,
    reviewer_model: str | None = None,
    reviewer_reasoning_effort: str | None = None,
    review_fixture: Path | None = None,
    offline_fixture_review: bool = False,
    timeout_seconds: int = 180,
    on_stage: Callable[[str, str], None] | None = None,
    register_cancel: Callable[[Callable[[], Any]], None] | None = None,
    cancel_event: threading.Event | None = None,
    confirm_commit: Callable[[ResearchContract, ResultPackage, ReviewResult | None], bool]
    | None = None,
    clock: Clock | None = None,
) -> RunReviewOutcome:
    """Execute 2-phase Blind -> Compare review for a waiting run and advance through 5-stage QA & commit."""
    clock = clock or SystemClock()
    ws = workspace_path.resolve()
    contract, package = _load_stored_contract_and_package(ws, run_id)

    if cancel_event is not None and cancel_event.is_set():
        raise RuntimeError("INTERRUPTED_BY_ESC")
    if offline_fixture_review or review_fixture is not None:
        if on_stage:
            on_stage("3_REVIEWER", "Running deterministic fixture review...")
        blind_res, compare_res = _build_fixture_compare_review(
            ws, contract, package, review_fixture, clock
        )
    else:
        if not is_real_execution_opted_in():
            raise RuntimeError(
                "Real reviewer execution is disabled by default. Set IRH_REAL_EXECUTION=1 to opt in, "
            )

        eff_cfg = load_effective_cli_config(workspace_path=ws)
        prov = (reviewer_provider or eff_cfg.reviewer.provider).lower()
        mod = reviewer_model or (
            eff_cfg.reviewer.model if prov == eff_cfg.reviewer.provider else None
        )
        effort = reviewer_reasoning_effort or (
            eff_cfg.reviewer.reasoning_effort if prov == eff_cfg.reviewer.provider else None
        )

        probe = probe_provider_capability(prov, check_auth=True, workspace_path=ws)
        if not probe.installed:
            raise RuntimeError(
                f"Reviewer provider '{prov}' CLI not installed: {probe.error_message}"
            )
        if probe.auth_status != "CONFIGURED":
            raise RuntimeError(
                f"Reviewer provider '{prov}' auth check failed ({probe.auth_status})."
            )

        ledger = get_real_call_ledger(workspace_path=ws)
        if ledger.remaining_calls < 2:
            raise RuntimeError(
                f"Two-phase independent review requires at least 2 remaining call slots "
                f"(remaining={ledger.remaining_calls}, used={ledger.calls_count}/{ledger.max_calls})."
            )

        isolated_scratch = ws / "scratch" / f"rev_{run_id}"
        reviewer = SubscribedReviewer(
            provider=prov,
            model=mod or probe.default_model,
            reasoning_effort=effort,
            timeout_seconds=max(timeout_seconds, eff_cfg.tui.timeout_seconds),
            clock=clock,
            isolated_dir=isolated_scratch,
            workspace_path=ws,
        )
        if register_cancel:
            register_cancel(lambda: reviewer.cancel_active("Interrupted by Esc"))
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("INTERRUPTED_BY_ESC")
        if on_stage:
            on_stage(
                "3_REVIEWER_BLIND", f"Running Phase 1 Blind Review ({prov}:{reviewer.model})..."
            )
        blind_task = build_blind_review_task(ws, contract, clock=clock)
        blind_res = reviewer.review_blind(blind_task, workspace_path=ws)
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("INTERRUPTED_BY_ESC")
        if on_stage:
            on_stage(
                "3_REVIEWER_COMPARE", f"Running Phase 2 Compare Review ({prov}:{reviewer.model})..."
            )
        compare_task = build_compare_review_task(
            ws,
            contract,
            package,
            blind_review_hash=blind_res.compute_hash(),
            clock=clock,
        )
        compare_res = reviewer.review_compare(compare_task, blind_res, workspace_path=ws)
    runner = ControlledRunner(ws, clock=clock)
    try:
        if blind_res is not None:
            runner._record_run_step(
                run_id=run_id,
                record_kind="blind_review_result",
                stage="REVIEW",
                input_digest=blind_res.compute_hash(),
                payload_json=blind_res.canonical_json(),
            )
        runner._record_run_step(
            run_id=run_id,
            record_kind="compare_review_result",
            stage="REVIEW",
            input_digest=compare_res.compute_hash(),
            payload_json=compare_res.canonical_json(),
        )
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("INTERRUPTED_BY_ESC")
        if on_stage:
            on_stage("4_QA_GATE", "Running 5-Stage deterministic QA & verification...")
        if confirm_commit is not None and not confirm_commit(contract, package, compare_res):
            return RunReviewOutcome(
                run_id=run_id,
                contract_id=contract.contract_id,
                reviewer_id=compare_res.reviewer_id,
                blind_review_id=blind_res.result_id if blind_res else None,
                compare_review_id=compare_res.result_id,
                review_verdict=compare_res.verdict.value,
                lifecycle="WAITING",
                stage="REVIEW",
                resolution="DEFERRED_BY_USER",
                commit_disposition="DEFERRED",
                checkpoint_version=int(contract.base_state_version),
            )
        if on_stage:
            on_stage("5_COMMIT", "Committing StateDiff to Canonical State...")
        run_state = runner.execute_run(
            run_id=run_id,
            result_package=package,
            review_result=compare_res,
            stop_at_review=False,
        )
    finally:
        runner.close()
    hold_items = [
        f"{item.target_id} [{item.verdict.value}] ({item.rule_id}): {item.reason}"
        for item in compare_res.items
        if item.verdict != ReviewVerdict.APPROVE
    ]
    return RunReviewOutcome(
        run_id=run_id,
        contract_id=contract.contract_id,
        reviewer_id=compare_res.reviewer_id,
        blind_review_id=blind_res.result_id if blind_res else None,
        compare_review_id=compare_res.result_id,
        review_verdict=compare_res.verdict.value,
        lifecycle=run_state.lifecycle,
        stage=run_state.stage,
        resolution=run_state.resolution,
        commit_disposition=run_state.commit_disposition,
        checkpoint_version=int(run_state.checkpoint_version or contract.base_state_version),
        wait_reason=run_state.wait_reason,
        identified_gaps=list(compare_res.identified_gaps),
        review_hold_items=hold_items,
    )


@dataclass(frozen=True)
class _HopOutcome:
    run_id: str
    contract: ResearchContract
    package: ResultPackage
    exec_mode: str
    exec_identity: str
    reviewer_identity: str | None
    review_verdict: str | None
    reviewed: bool
    lifecycle: str
    stage: str
    resolution: str | None
    commit_disposition: str | None
    resulting_state_version: int


def _execute_research_hop(
    ws: Path,
    question: str,
    *,
    question_type: QuestionType,
    depth: ResearchDepth,
    purpose: str,
    fixture: Path | None,
    review_fixture: Path | None,
    executor_provider: str | None,
    executor_model: str | None,
    executor_reasoning_effort: str | None,
    reviewer_provider: str | None,
    reviewer_model: str | None,
    reviewer_reasoning_effort: str | None,
    timeout_seconds: int,
    on_stage: Callable[[str, str], None] | None,
    register_cancel: Callable[[Callable[[], Any]], None] | None,
    cancel_event: threading.Event | None,
    confirm_commit: Callable[[ResearchContract, ResultPackage, ReviewResult | None], bool] | None,
    clock: Clock,
) -> _HopOutcome:
    """Execute one bounded research hop (Contract -> Executor -> Review -> QA -> Commit)."""
    runner = ControlledRunner(ws, clock=clock)
    try:
        live_budget = (
            BudgetRequirements(
                max_tokens=None,
                max_cost_usd=None,
                cost_status="UNKNOWN_ACCEPTED",
                max_external_calls=3,
            )
            if fixture is None
            else None
        )
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("INTERRUPTED_BY_ESC")
        if on_stage:
            on_stage("1_CONTRACT", "Locking ResearchContract & permitted source snapshots...")
        run_id, contract = runner.create_run(
            question=question,
            question_type=question_type,
            depth=depth,
            purpose=purpose,
            budget=live_budget,
        )

        executor: Any = None
        if fixture is not None:
            executor = FixtureExecutor(fixture_path=fixture)
            exec_mode = "fixture"
            exec_identity = f"fixture:{fixture.name}"
            stop_at_rev = review_fixture is not None or confirm_commit is not None
        else:
            if not is_real_execution_opted_in():
                raise RuntimeError(
                    "Real provider execution is disabled by default. Set IRH_REAL_EXECUTION=1 to opt in, "
                    "or pass --fixture <path> for deterministic offline execution."
                )
            eff_cfg = load_effective_cli_config(workspace_path=ws)
            e_prov = (executor_provider or eff_cfg.executor.provider).lower()
            e_mod = executor_model or (
                eff_cfg.executor.model if e_prov == eff_cfg.executor.provider else None
            )
            e_effort = executor_reasoning_effort or (
                eff_cfg.executor.reasoning_effort if e_prov == eff_cfg.executor.provider else None
            )

            probe = probe_provider_capability(e_prov, check_auth=True, workspace_path=ws)
            if not probe.installed:
                raise RuntimeError(
                    f"Executor provider '{e_prov}' CLI not installed: {probe.error_message}"
                )
            if probe.auth_status != "CONFIGURED":
                raise RuntimeError(
                    f"Executor provider '{e_prov}' auth check failed ({probe.auth_status})."
                )

            ledger = get_real_call_ledger(workspace_path=ws)
            if ledger.remaining_calls < 3:
                raise RuntimeError(
                    f"End-to-end live 'irh ask' requires at least 3 call slots "
                    f"(1 executor + 2 review phases); remaining={ledger.remaining_calls}."
                )

            eff_timeout = max(timeout_seconds, eff_cfg.tui.timeout_seconds)
            isolated_scratch = ws / "scratch" / f"exec_{run_id}"
            executor = SubscribedAgentExecutor(
                provider=e_prov,
                model=e_mod or probe.default_model,
                reasoning_effort=e_effort,
                timeout_seconds=eff_timeout,
                isolated_dir=isolated_scratch,
                workspace_path=ws,
            )
            if register_cancel:
                register_cancel(lambda: executor.cancel_active("Interrupted by Esc"))
            exec_mode = "subscribed_live"
            exec_identity = f"{executor.provider}:{executor.model}"
            stop_at_rev = True

        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("INTERRUPTED_BY_ESC")
        if on_stage:
            on_stage("2_EXECUTOR", f"Running Executor ({exec_identity})...")
        run_state = runner.execute_run(
            run_id=run_id,
            executor=executor,
            stop_at_review=stop_at_rev,
        )
    finally:
        runner.close()

    _, package = _load_stored_contract_and_package(ws, run_id)

    reviewer_identity: str | None = None
    review_verdict: str | None = None
    reviewed = False
    if run_state.lifecycle == "WAITING" and run_state.stage == "REVIEW":
        rev_outcome = review_and_advance_run(
            ws,
            run_id,
            reviewer_provider=reviewer_provider,
            reviewer_model=reviewer_model,
            reviewer_reasoning_effort=reviewer_reasoning_effort,
            review_fixture=review_fixture,
            offline_fixture_review=(fixture is not None),
            timeout_seconds=timeout_seconds,
            on_stage=on_stage,
            register_cancel=register_cancel,
            cancel_event=cancel_event,
            confirm_commit=confirm_commit,
            clock=clock,
        )
        reviewed = True
        reviewer_identity = rev_outcome.reviewer_id
        review_verdict = rev_outcome.review_verdict
        final_lifecycle = rev_outcome.lifecycle
        final_stage = rev_outcome.stage
        final_resolution = rev_outcome.resolution
        final_disposition = rev_outcome.commit_disposition
        final_version = rev_outcome.checkpoint_version
    else:
        final_lifecycle = run_state.lifecycle
        final_stage = run_state.stage
        final_resolution = run_state.resolution
        final_disposition = run_state.commit_disposition
        final_version = int(run_state.checkpoint_version or contract.base_state_version)

    return _HopOutcome(
        run_id=run_id,
        contract=contract,
        package=package,
        exec_mode=exec_mode,
        exec_identity=exec_identity,
        reviewer_identity=reviewer_identity,
        review_verdict=review_verdict,
        reviewed=reviewed,
        lifecycle=final_lifecycle,
        stage=final_stage,
        resolution=final_resolution,
        commit_disposition=final_disposition,
        resulting_state_version=final_version,
    )


def run_ask_workflow(
    workspace_path: Path,
    question: str,
    *,
    question_type: QuestionType = QuestionType.FACTUAL,
    depth: ResearchDepth = ResearchDepth.STANDARD,
    purpose: str = "Porcelain irh ask end-to-end research inquiry",
    fixture: Path | None = None,
    review_fixture: Path | None = None,
    executor_provider: str | None = None,
    executor_model: str | None = None,
    executor_reasoning_effort: str | None = None,
    reviewer_provider: str | None = None,
    reviewer_model: str | None = None,
    reviewer_reasoning_effort: str | None = None,
    timeout_seconds: int = 300,
    auto_search: bool | None = None,
    second_hop_synthesis: bool = True,
    second_hop_fixture: Path | None = None,
    second_hop_review_fixture: Path | None = None,
    on_stage: Callable[[str, str], None] | None = None,
    register_cancel: Callable[[Callable[[], Any]], None] | None = None,
    cancel_event: threading.Event | None = None,
    confirm_commit: Callable[[ResearchContract, ResultPackage, ReviewResult | None], bool]
    | None = None,
    clock: Clock | None = None,
) -> AskWorkflowResult:
    """Execute the complete 5-step research pipeline in a single call ('irh ask')."""
    clock = clock or SystemClock()
    ws = workspace_path.resolve()
    if not (ws / "workspace.toml").is_file() or not (ws / "state.sqlite3").is_file():
        raise ValueError(f"Not an initialized IRH workspace: {ws}")

    domain_pack = try_load_workspace_domain_pack(ws)
    scope_check = evaluate_question_scope_with_llm(
        question,
        workspace_path=ws,
        purpose=purpose,
        domain_pack=domain_pack,
    )
    if scope_check.verdict != ScopeVerdict.ALLOWED:
        record_scope_guard_audit(
            ws,
            stage="ask_workflow",
            result=scope_check,
            text=question,
            purpose=purpose,
            clock=clock,
        )
        raise ScopeViolationError(scope_check)

    steps_completed: list[str] = []
    search_queries_used: list[str] = []

    # Step 0: Check if workspace has any snapshots; if empty in live mode (or auto_search=True), search & ingest automatically
    if fixture is None:
        eng = create_sqlite_engine(ws / "state.sqlite3")
        sf = get_session_factory(eng)
        try:
            with sf() as sess:
                existing_snaps = len(sess.execute(select(SourceSnapshotModel)).scalars().all())
        finally:
            eng.dispose()
        should_search = auto_search is True or (
            auto_search is None and existing_snaps == 0 and is_real_execution_opted_in()
        )
        if should_search:
            if cancel_event is not None and cancel_event.is_set():
                raise RuntimeError("INTERRUPTED_BY_ESC")
            if on_stage:
                on_stage(
                    "0_AGENT_SEARCH",
                    "Passing prompt directly to AI Agent for autonomous search & research...",
                )
            search_res = quick_search_and_ingest(
                ws,
                question,
                max_results=6,
                clock=clock,
                register_cancel=register_cancel,
                cancel_event=cancel_event,
            )
            if search_res.target_path.startswith("search:"):
                search_queries_used = [
                    q.strip()
                    for q in search_res.target_path.removeprefix("search:").split("|")
                    if q.strip()
                ]
            steps_completed.append("0_AUTO_WEB_SEARCH_INGESTED")

    # Steps 1..5: Primary research hop
    hop1 = _execute_research_hop(
        ws,
        question,
        question_type=question_type,
        depth=depth,
        purpose=purpose,
        fixture=fixture,
        review_fixture=review_fixture,
        executor_provider=executor_provider,
        executor_model=executor_model,
        executor_reasoning_effort=executor_reasoning_effort,
        reviewer_provider=reviewer_provider,
        reviewer_model=reviewer_model,
        reviewer_reasoning_effort=reviewer_reasoning_effort,
        timeout_seconds=timeout_seconds,
        on_stage=on_stage,
        register_cancel=register_cancel,
        cancel_event=cancel_event,
        confirm_commit=confirm_commit,
        clock=clock,
    )
    steps_completed.append("1_CONTRACT_PLANNED")
    steps_completed.append("2_EXECUTOR_COMPLETED")
    if hop1.reviewed:
        steps_completed.append("3_INDEPENDENT_REVIEW_COMPLETED")
    steps_completed.append("4_QA_GATE_EVALUATED")
    if hop1.resolution == "COMMITTED":
        steps_completed.append("5_STATE_COMMITTED")

    reviewer_identity = hop1.reviewer_identity
    review_verdict = hop1.review_verdict
    final_lifecycle = hop1.lifecycle
    final_stage = hop1.stage
    final_resolution = hop1.resolution
    final_disposition = hop1.commit_disposition
    final_version = hop1.resulting_state_version
    permitted_snapshots_count = len(hop1.contract.permitted_source_ids)
    package = hop1.package

    second_hop_queries_used: list[str] = []
    second_hop_ingested_sources = 0
    second_hop_run_id: str | None = None
    second_hop_resolution: str | None = None
    second_hop_commit_disposition: str | None = None
    second_hop_claims_count = 0
    second_hop_theses_count = 0

    if depth == ResearchDepth.DEEP and "5_STATE_COMMITTED" in steps_completed:
        can_run_second_hop = auto_search is True or (
            auto_search is not False and fixture is None and is_real_execution_opted_in()
        )
        if can_run_second_hop:
            second_hop_items = build_second_hop_work_items(ws, max_items=2)
            if second_hop_items:
                ledger = get_real_call_ledger(workspace_path=ws)
                for item in second_hop_items:
                    if cancel_event is not None and cancel_event.is_set():
                        raise RuntimeError("INTERRUPTED_BY_ESC")
                    q_scope = evaluate_search_query_scope(item.query, domain_pack=domain_pack)
                    if q_scope.verdict != ScopeVerdict.ALLOWED:
                        record_scope_guard_audit(
                            ws,
                            stage="second_hop_query",
                            result=q_scope,
                            text=item.query,
                            clock=clock,
                        )
                        if "6_SECOND_HOP_QUERY_BLOCKED" not in steps_completed:
                            steps_completed.append("6_SECOND_HOP_QUERY_BLOCKED")
                        if on_stage:
                            on_stage(
                                "6_SECOND_HOP_BLOCKED",
                                f"Blocked unsafe 2nd-hop query ({q_scope.verdict.value}): {item.query[:80]}",
                            )
                        continue
                    if ledger.remaining_calls < 1:
                        if not second_hop_queries_used:
                            steps_completed.append("6_SECOND_HOP_QUOTA_EXHAUSTED")
                        break
                    if on_stage:
                        on_stage(
                            "6_SECOND_HOP_SEARCH",
                            f"Executing 2nd-hop targeted retrieval ({item.reason.value}): {item.query}",
                        )
                    hop_res = quick_search_and_ingest(
                        ws,
                        item.query,
                        max_results=4,
                        clock=clock,
                        register_cancel=register_cancel,
                        cancel_event=cancel_event,
                    )
                    second_hop_queries_used.append(item.query)
                    second_hop_ingested_sources += hop_res.successful_sources
                if second_hop_queries_used:
                    steps_completed.append("6_SECOND_HOP_INGESTED")
                    if second_hop_ingested_sources <= 0:
                        steps_completed.append("6_SECOND_HOP_NO_NEW_SOURCES")
                    elif not second_hop_synthesis or (
                        fixture is not None and second_hop_fixture is None
                    ):
                        steps_completed.append("6_SECOND_HOP_SYNTHESIS_PENDING")
                    else:
                        if cancel_event is not None and cancel_event.is_set():
                            raise RuntimeError("INTERRUPTED_BY_ESC")
                        can_synthesize = True
                        if second_hop_fixture is None:
                            ledger = get_real_call_ledger(workspace_path=ws)
                            if ledger.remaining_calls < 3:
                                can_synthesize = False
                                steps_completed.append("6_SECOND_HOP_SYNTHESIS_QUOTA_EXHAUSTED")
                                steps_completed.append("6_SECOND_HOP_SYNTHESIS_PENDING")
                        if can_synthesize:
                            if on_stage:
                                on_stage(
                                    "7_SECOND_HOP_SYNTHESIS",
                                    f"Synthesizing {second_hop_ingested_sources} 2nd-hop source(s) into updated state...",
                                )
                            hop2_question = (
                                f"{question}\n\n[Second-Hop Follow-Up Verification: "
                                f"{'; '.join(second_hop_queries_used)}]"
                            )
                            hop2 = _execute_research_hop(
                                ws,
                                hop2_question,
                                question_type=question_type,
                                depth=ResearchDepth.STANDARD,
                                purpose=f"{purpose} (2nd-hop synthesis)",
                                fixture=second_hop_fixture,
                                review_fixture=(
                                    second_hop_review_fixture
                                    if second_hop_fixture is not None
                                    else None
                                ),
                                executor_provider=executor_provider,
                                executor_model=executor_model,
                                executor_reasoning_effort=executor_reasoning_effort,
                                reviewer_provider=reviewer_provider,
                                reviewer_model=reviewer_model,
                                reviewer_reasoning_effort=reviewer_reasoning_effort,
                                timeout_seconds=timeout_seconds,
                                on_stage=on_stage,
                                register_cancel=register_cancel,
                                cancel_event=cancel_event,
                                confirm_commit=confirm_commit,
                                clock=clock,
                            )
                            second_hop_run_id = hop2.run_id
                            second_hop_resolution = hop2.resolution
                            second_hop_commit_disposition = hop2.commit_disposition
                            second_hop_claims_count = len(hop2.package.proposed_claims)
                            second_hop_theses_count = len(hop2.package.proposed_theses)
                            steps_completed.append("7_SECOND_HOP_SYNTHESIS_COMPLETED")
                            if hop2.resolution == "COMMITTED":
                                steps_completed.append("7_SECOND_HOP_COMMITTED")
                                final_version = hop2.resulting_state_version
                                final_lifecycle = hop2.lifecycle
                                final_stage = hop2.stage
                                final_resolution = hop2.resolution
                                final_disposition = hop2.commit_disposition
                                reviewer_identity = hop2.reviewer_identity or reviewer_identity
                                review_verdict = hop2.review_verdict or review_verdict
                                permitted_snapshots_count = len(hop2.contract.permitted_source_ids)
                                package = hop2.package
                            elif hop2.commit_disposition == "DEFERRED":
                                steps_completed.append("7_SECOND_HOP_DEFERRED")
                            else:
                                steps_completed.append("7_SECOND_HOP_REJECTED")

    return AskWorkflowResult(
        run_id=hop1.run_id,
        contract_id=hop1.contract.contract_id,
        question=question,
        question_type=question_type.value,
        depth=depth.value,
        base_state_version=hop1.contract.base_state_version,
        permitted_snapshots_count=permitted_snapshots_count,
        executor_mode=hop1.exec_mode,
        executor_identity=hop1.exec_identity,
        reviewer_identity=reviewer_identity,
        proposed_claims_count=len(package.proposed_claims),
        proposed_theses_count=len(package.proposed_theses),
        proposed_claims=[c.model_dump(mode="json") for c in package.proposed_claims],
        proposed_theses=[t.model_dump(mode="json") for t in package.proposed_theses],
        search_queries_used=search_queries_used,
        second_hop_queries_used=second_hop_queries_used,
        second_hop_ingested_sources=second_hop_ingested_sources,
        second_hop_run_id=second_hop_run_id,
        second_hop_resolution=second_hop_resolution,
        second_hop_commit_disposition=second_hop_commit_disposition,
        second_hop_claims_count=second_hop_claims_count,
        second_hop_theses_count=second_hop_theses_count,
        review_verdict=review_verdict,
        lifecycle=final_lifecycle,
        stage=final_stage,
        resolution=final_resolution,
        commit_disposition=final_disposition,
        resulting_state_version=final_version,
        steps_completed=steps_completed,
    )
