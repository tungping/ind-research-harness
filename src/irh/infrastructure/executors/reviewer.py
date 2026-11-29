"""FixtureReviewer: deterministic review playback bound to task digest."""

from __future__ import annotations

from typing import Any

from irh.contracts.review import (
    ReviewResult,
    ReviewResultItem,
    ReviewTask,
    ReviewVerdict,
)
from irh.domain.common import IdFactory, WorkspaceMode
from irh.ports.clock import Clock, SystemClock


class FixtureReviewer:
    """Deterministic reviewer that evaluates tasks based strictly on recorded task hashes."""

    def __init__(
        self,
        recorded_results: dict[str, dict[str, Any]] | None = None,
        clock: Clock | None = None,
    ) -> None:
        self._recorded = recorded_results or {}
        self.clock = clock or SystemClock()

    def review(self, task: ReviewTask) -> ReviewResult:
        """Evaluate a ReviewTask deterministically."""
        task_hash = task.compute_hash()
        now_iso = self.clock.now_iso()

        if task_hash in self._recorded:
            data = dict(self._recorded[task_hash])
            data["task_id"] = task.task_id
            data["task_hash"] = task_hash
            data["phase"] = task.phase
            data["simulated"] = True
            return ReviewResult.model_validate(data)

        # For unknown inputs, deterministic reviewer must return NEEDS_REVIEW, never fabricate approval
        res_id = IdFactory.make_id(WorkspaceMode.FIXTURE, seed=f"rr-needs-review-{task_hash}")
        items = [
            ReviewResultItem(
                target_id=req,
                verdict=ReviewVerdict.NEEDS_REVIEW,
                rule_id="RULE-SEMANTIC-UNKNOWN",
                reason="Unknown input task digest; deterministic fixture reviewer requires pre-recorded judgment.",
                citations=[],
            )
            for req in task.requirements
        ]

        return ReviewResult(
            result_id=res_id,
            task_id=task.task_id,
            task_hash=task_hash,
            reviewer_id="fixture-reviewer-01",
            phase=task.phase,
            verdict=ReviewVerdict.NEEDS_REVIEW,
            items=items,
            material_access="local_permitted_artifacts",
            identified_gaps=["No pre-recorded semantic review matches this task hash."],
            simulated=True,
            created_at=now_iso,
        )
