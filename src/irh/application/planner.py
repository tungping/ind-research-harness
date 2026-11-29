"""Contract Planner: builds immutable research contracts from workspace context."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime
from pathlib import Path

from sqlalchemy import select

from irh.application.context_builder import build_context_slice
from irh.application.workspace import load_workspace_config
from irh.contracts.research import (
    BudgetRequirements,
    CapabilityRequirements,
    QuestionType,
    ResearchContract,
    ResearchDepth,
)
from irh.domain.common import IdFactory, WorkspaceMode
from irh.infrastructure.persistence.database import create_sqlite_engine, get_session_factory
from irh.infrastructure.persistence.models import (
    ContractModel,
    RunModel,
    RunRecordModel,
    SourceSnapshotModel,
    WorkspaceMetaModel,
)
from irh.ports.clock import Clock, SystemClock

_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def parse_iso_to_utc(raw: str, *, end_of_day_for_date_only: bool = False) -> datetime | None:
    """Parse an ISO-8601 date or timestamp into a timezone-aware UTC datetime.

    Recognizes date-only ``YYYY-MM-DD`` (00:00:00+00:00 or 23:59:59.999999+00:00 when
    ``end_of_day_for_date_only=True``), ISO instants with ``Z`` or ``+/-HH:MM`` offsets,
    and naive datetimes (assumed UTC). Returns ``None`` if unparseable.
    """
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if _DATE_ONLY_RE.fullmatch(text):
        try:
            parsed_date = date.fromisoformat(text)
        except ValueError:
            return None
        if end_of_day_for_date_only:
            return datetime(
                parsed_date.year,
                parsed_date.month,
                parsed_date.day,
                23,
                59,
                59,
                999999,
                tzinfo=UTC,
            )
        return datetime(
            parsed_date.year,
            parsed_date.month,
            parsed_date.day,
            0,
            0,
            0,
            0,
            tzinfo=UTC,
        )
    normalized = f"{text[:-1]}+00:00" if text.endswith(("Z", "z")) else text
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def is_timestamp_on_or_before(left: str, right: str) -> bool:
    """Compare two timestamps in UTC (``left <= right``), falling back to raw strings if unparseable."""
    left_dt = parse_iso_to_utc(left)
    right_dt = parse_iso_to_utc(right, end_of_day_for_date_only=True)
    if left_dt is not None and right_dt is not None:
        return left_dt <= right_dt
    return left <= right


def is_timestamp_after(left: str, right: str) -> bool:
    """Compare two timestamps in UTC (``left > right``), falling back to raw strings if unparseable."""
    left_dt = parse_iso_to_utc(left)
    right_dt = parse_iso_to_utc(right, end_of_day_for_date_only=True)
    if left_dt is not None and right_dt is not None:
        return left_dt > right_dt
    return left > right


class ContractPlanner:
    """Planner assembling research contracts within explicit capability and context boundaries."""

    def __init__(self, workspace_path: Path, clock: Clock | None = None) -> None:
        self.workspace_path = workspace_path
        self.clock = clock or SystemClock()
        self.ws_config = load_workspace_config(workspace_path)
        self.engine = create_sqlite_engine(workspace_path / "state.sqlite3")
        self.session_factory = get_session_factory(self.engine)

    def plan_contract(
        self,
        question: str,
        question_type: QuestionType = QuestionType.FACTUAL,
        purpose: str = "Evaluate question against verified state",
        depth: ResearchDepth = ResearchDepth.STANDARD,
        run_id: str | None = None,
        requirement_ids: list[str] | None = None,
        permitted_source_ids: list[str] | None = None,
        permitted_artifact_hashes: list[str] | None = None,
        cutoff_iso: str | None = None,
        budget: BudgetRequirements | None = None,
    ) -> ResearchContract:
        """Create a new research contract and record it in the database."""
        now_iso = cutoff_iso or self.clock.now_iso()
        mode = self.ws_config.mode

        with self.session_factory() as session:
            meta = session.execute(select(WorkspaceMetaModel)).scalars().first()
            if not meta:
                raise RuntimeError("Workspace state not initialized.")

            base_state_version = meta.state_version
            policy_id = meta.active_policy_id

            if not run_id:
                run_id = IdFactory.make_id(mode, seed=f"run-{question}-{now_iso}")

            # Ensure run entity exists
            run = session.get(RunModel, run_id)
            if not run:
                run = RunModel(
                    run_id=run_id,
                    kind="research",
                    topic_id=self.ws_config.topic_id,
                    lifecycle="READY",
                    stage="NORMALIZE",
                    wait_reason=None,
                    completeness=None,
                    resolution=None,
                    commit_disposition=None,
                    checkpoint_version=0,
                )
                session.add(run)
                session.flush()

            # Query permitted sources & artifacts if not explicitly passed (filtered by cutoff)
            if permitted_source_ids is None or permitted_artifact_hashes is None:
                stmt = select(SourceSnapshotModel).order_by(
                    SourceSnapshotModel.available_at,
                    SourceSnapshotModel.snapshot_id,
                )
                all_snaps = session.execute(stmt).scalars().all()
                snaps = [
                    s
                    for s in all_snaps
                    if s.available_at is not None
                    and is_timestamp_on_or_before(s.available_at, now_iso)
                ]
                auto_source_ids = sorted({s.source_id for s in snaps})
                auto_hashes = sorted(
                    {s.raw_hash for s in snaps} | {s.normalized_hash for s in snaps}
                )
                if permitted_source_ids is None:
                    permitted_source_ids = auto_source_ids
                if permitted_artifact_hashes is None:
                    permitted_artifact_hashes = auto_hashes

            # Context assembly
            context = build_context_slice(
                self.workspace_path,
                topic_id=self.ws_config.topic_id,
                as_of_version=base_state_version,
                session=session,
            )

            req_ids = requirement_ids or [
                f"REQ-{question_type.value}-01",
                f"REQ-{question_type.value}-02",
            ]

            contract_id = IdFactory.make_id(mode, seed=f"contract-{run_id}-v1")

            contract = ResearchContract(
                contract_id=contract_id,
                version=1,
                run_id=run_id,
                topic_id=self.ws_config.topic_id,
                base_state_version=base_state_version,
                policy_id=policy_id,
                question=question,
                question_type=question_type,
                purpose=purpose,
                depth=depth,
                context=context,
                requirement_ids=req_ids,
                permitted_source_ids=permitted_source_ids,
                permitted_artifact_hashes=permitted_artifact_hashes,
                knowledge_cutoff=now_iso,
                capabilities_required=CapabilityRequirements(
                    simulated=(mode == WorkspaceMode.FIXTURE),
                    tools=[],
                ),
                budget=budget
                or BudgetRequirements(
                    max_tokens=None,
                    max_cost_usd="0",
                    max_external_calls=0,
                ),
                delivery_requirements=[
                    "Return only valid proposals adhering to result-package schema",
                    "Provide explicit locator citations for all factual claims",
                ],
                deadline_at=None,
            )

            # Persist contract in DB
            c_model = ContractModel(
                contract_id=contract.contract_id,
                version=contract.version,
                run_id=run_id,
                base_state_version=base_state_version,
                policy_id=policy_id,
                payload_hash=contract.compute_hash(),
                schema_version="1.0",
            )
            session.add(c_model)

            # Record plan in run_records
            rec_id = IdFactory.make_id(mode, seed=f"rec-plan-{contract.contract_id}")
            run_rec = RunRecordModel(
                record_id=rec_id,
                run_id=run_id,
                record_kind="research_contract",
                stage="NORMALIZE",
                attempt_no=1,
                input_digest=contract.compute_hash(),
                artifact_hash=None,
                payload_json=contract.canonical_json(),
                created_at=now_iso,
            )
            session.add(run_rec)
            session.commit()

        self.engine.dispose()
        return contract
