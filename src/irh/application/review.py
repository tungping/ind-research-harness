"""Review service: constructs blind and compare review tasks."""

from __future__ import annotations

from pathlib import Path

from irh.application.workspace import load_workspace_config
from irh.contracts.context import ContextSlice
from irh.contracts.research import ResearchContract
from irh.contracts.result import ResultPackage
from irh.contracts.review import ReviewPhase, ReviewTask
from irh.domain.common import IdFactory
from irh.ports.clock import Clock, SystemClock


def build_blind_review_task(
    workspace_path: Path,
    contract: ResearchContract,
    clock: Clock | None = None,
) -> ReviewTask:
    """Build a blind review task containing only questions and source context, strictly omitting proposed conclusions."""
    clock = clock or SystemClock()
    ws_config = load_workspace_config(workspace_path)
    now_iso = clock.now_iso()

    task_id = IdFactory.make_id(ws_config.mode, seed=f"rt-blind-{contract.contract_id}-{now_iso}")

    # Whitelist projection: keep factual context, omit executor proposals
    blind_context = ContextSlice(
        topic_id=contract.context.topic_id,
        base_state_version=contract.context.base_state_version,
        theses=contract.context.theses,
        claims=contract.context.claims,
        evidence=contract.context.evidence,
        questions=contract.context.questions,
        falsifiers=contract.context.falsifiers,
        competing_hypotheses=contract.context.competing_hypotheses,
        omissions=contract.context.omissions,
        summary=contract.context.summary,
    )

    task = ReviewTask(
        task_id=task_id,
        run_id=contract.run_id,
        contract_id=contract.contract_id,
        phase=ReviewPhase.BLIND,
        question=contract.question,
        requirements=contract.requirement_ids,
        permitted_source_ids=contract.permitted_source_ids,
        permitted_artifact_hashes=contract.permitted_artifact_hashes,
        context_slice=blind_context,
        proposals_to_review=[],  # STRICTLY EMPTY FOR BLIND
        blind_review_hash=None,
        created_at=now_iso,
    )
    task_dir = workspace_path / "review_tasks"
    task_dir.mkdir(parents=True, exist_ok=True)
    (task_dir / f"{task.task_id}.json").write_text(task.canonical_json(), encoding="utf-8")
    return task


def build_compare_review_task(
    workspace_path: Path,
    contract: ResearchContract,
    result_package: ResultPackage,
    blind_review_hash: str,
    clock: Clock | None = None,
) -> ReviewTask:
    """Build a compare review task evaluating proposals against the prior blind review baseline."""
    clock = clock or SystemClock()
    ws_config = load_workspace_config(workspace_path)
    now_iso = clock.now_iso()

    task_id = IdFactory.make_id(
        ws_config.mode,
        seed=f"rt-compare-{contract.contract_id}-{result_package.compute_hash()}-{blind_review_hash}-{now_iso}",
    )

    task = ReviewTask(
        task_id=task_id,
        run_id=contract.run_id,
        contract_id=contract.contract_id,
        phase=ReviewPhase.COMPARE,
        question=contract.question,
        requirements=contract.requirement_ids,
        permitted_source_ids=contract.permitted_source_ids,
        permitted_artifact_hashes=contract.permitted_artifact_hashes,
        context_slice=contract.context,
        proposals_to_review=result_package.proposed_claims,
        blind_review_hash=blind_review_hash,
        created_at=now_iso,
    )
    task_dir = workspace_path / "review_tasks"
    task_dir.mkdir(parents=True, exist_ok=True)
    (task_dir / f"{task.task_id}.json").write_text(task.canonical_json(), encoding="utf-8")
    return task
