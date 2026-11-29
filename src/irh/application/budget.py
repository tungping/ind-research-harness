"""Budget ledger application service: quota enforcement and spend tracking."""

from __future__ import annotations

import hashlib
import tomllib
from decimal import Decimal
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict
from sqlalchemy import select

from irh.application.failure_attribution import append_failure_signal
from irh.application.workspace import load_workspace_config
from irh.domain.common import IdFactory
from irh.infrastructure.persistence.database import create_sqlite_engine, get_session_factory
from irh.infrastructure.persistence.models import (
    BudgetLedgerModel,
    PolicyVersionModel,
    RunModel,
    WorkspaceMetaModel,
)
from irh.ports.adapter import ExternalCallAdapter
from irh.ports.clock import Clock, SystemClock


class BudgetError(Exception):
    """Base exception for budget and quota operations."""

    pass


class BudgetExceededError(BudgetError):
    """Raised when an operation would exceed allowed API spend or external calls."""

    def __init__(self, message: str, *, evidence_record_id: str | None = None) -> None:
        super().__init__(message)
        self.evidence_record_id = evidence_record_id


class BudgetPolicy(BaseModel):
    """Operational limits defined in policy.toml."""

    model_config = ConfigDict(extra="ignore")

    network_enabled: bool = False
    api_spend_limit_usd: str = "0"
    max_external_calls: int = 0
    wait_expiry_hours: int = 168


def load_budget_policy(workspace_path: Path) -> BudgetPolicy:
    """Load policy limits from workspace config/policy.toml."""
    policy_file = workspace_path / "config" / "policy.toml"
    if not policy_file.exists():
        return BudgetPolicy()
    try:
        data = tomllib.loads(policy_file.read_text(encoding="utf-8"))
        return BudgetPolicy.model_validate(data)
    except Exception:
        return BudgetPolicy()


class BudgetService:
    """Manages transactional quota reservations and spend enforcement for runs."""

    def __init__(self, workspace_path: Path, clock: Clock | None = None) -> None:
        self.workspace_path = workspace_path
        self.clock = clock or SystemClock()
        self.db_path = workspace_path / "state.sqlite3"
        self.engine = create_sqlite_engine(self.db_path)
        self.session_factory = get_session_factory(self.engine)

    def close(self) -> None:
        self.engine.dispose()

    def reserve(
        self,
        run_id: str,
        kind: str,
        amount: str,
        unit: str,
        attempt_key: str,
    ) -> BudgetLedgerModel:
        """Reserve quota for an attempt, enforcing zero-spend/zero-call offline guardrails."""
        policy = load_budget_policy(self.workspace_path)
        ws_config = load_workspace_config(self.workspace_path)

        # 1. Enforce strict offline limits
        if kind == "external_api_call":
            calls_req = int(amount)
            if calls_req > policy.max_external_calls:
                reason = (
                    f"Requested {calls_req} external API calls, exceeding policy limit of "
                    f"{policy.max_external_calls}."
                )
                evidence_record_id = self._record_policy_rejection(
                    run_id=run_id,
                    ws_config=ws_config,
                    rule_id="external_api_call_limit",
                    reason=reason,
                    requested_amount=amount,
                    limit_amount=str(policy.max_external_calls),
                    unit=unit,
                )
                raise BudgetExceededError(reason, evidence_record_id=evidence_record_id)
        elif kind == "external_api_spend":
            spend_req = Decimal(amount)
            spend_limit = Decimal(policy.api_spend_limit_usd)
            if spend_req > spend_limit:
                reason = (
                    f"Requested ${spend_req} API spend, exceeding policy limit of ${spend_limit}."
                )
                evidence_record_id = self._record_policy_rejection(
                    run_id=run_id,
                    ws_config=ws_config,
                    rule_id="external_api_spend_limit",
                    reason=reason,
                    requested_amount=amount,
                    limit_amount=str(spend_limit),
                    unit=unit,
                )
                raise BudgetExceededError(reason, evidence_record_id=evidence_record_id)

        # 2. Idempotency check on attempt_key
        with self.session_factory() as session:
            stmt = select(BudgetLedgerModel).where(BudgetLedgerModel.attempt_key == attempt_key)
            existing = session.execute(stmt).scalars().first()
            if existing is not None:
                return existing

            res_id = IdFactory.make_id(ws_config.mode, seed=attempt_key)
            ledger_entry = BudgetLedgerModel(
                reservation_id=res_id,
                run_id=run_id,
                attempt_key=attempt_key,
                kind=kind,
                reserved=amount,
                actual="0",
                unit=unit,
                status="RESERVED",
            )
            session.add(ledger_entry)
            session.commit()
            return ledger_entry

    def _record_policy_rejection(
        self,
        *,
        run_id: str,
        ws_config: Any,
        rule_id: str,
        reason: str,
        requested_amount: str,
        limit_amount: str,
        unit: str,
    ) -> str | None:
        policy_path = self.workspace_path / "config" / "policy.toml"
        try:
            active_policy_hash = hashlib.sha256(policy_path.read_bytes()).hexdigest()
        except OSError:
            return None

        with self.session_factory() as session:
            workspace = session.get(WorkspaceMetaModel, ws_config.workspace_id)
            if workspace is None or session.get(RunModel, run_id) is None:
                return None
            policy_versions = session.scalars(
                select(PolicyVersionModel).where(
                    PolicyVersionModel.policy_id == workspace.active_policy_id
                )
            ).all()
            matching_versions = [
                version
                for version in policy_versions
                if version.canonical_hash == active_policy_hash
                and hashlib.sha256(version.payload_json.encode("utf-8")).hexdigest()
                == version.canonical_hash
            ]
            if len(matching_versions) != 1:
                return None
            active_version = matching_versions[0]
            record_id = append_failure_signal(
                session,
                run_id=run_id,
                record_kind="policy_gate_rejected",
                stage="EXECUTE",
                payload={
                    "decision": "rejected",
                    "policy_id": workspace.active_policy_id,
                    "policy_version": active_version.version,
                    "rule_id": rule_id,
                    "reason": reason,
                    "requested_amount": requested_amount,
                    "limit_amount": limit_amount,
                    "unit": unit,
                },
                mode=ws_config.mode,
                created_at=self.clock.now_iso(),
            )
            session.commit()
            return record_id

    def commit_spend(self, reservation_id: str, actual_amount: str) -> None:
        """Record actual spend and transition reservation to COMMITTED."""
        with self.session_factory() as session:
            entry = session.get(BudgetLedgerModel, reservation_id)
            if entry is not None:
                entry.actual = actual_amount
                entry.status = "COMMITTED"
                session.commit()

    def release(self, reservation_id: str) -> None:
        """Release reservation and transition to CANCELLED."""
        with self.session_factory() as session:
            entry = session.get(BudgetLedgerModel, reservation_id)
            if entry is not None:
                entry.status = "CANCELLED"
                session.commit()

    def release_run_reservations(self, run_id: str) -> int:
        """Cancel all pending RESERVED entries for a run."""
        with self.session_factory() as session:
            stmt = select(BudgetLedgerModel).where(
                BudgetLedgerModel.run_id == run_id,
                BudgetLedgerModel.status == "RESERVED",
            )
            entries = session.execute(stmt).scalars().all()
            count = 0
            for entry in entries:
                entry.status = "CANCELLED"
                count += 1
            session.commit()
            return count

    def get_run_usage(self, run_id: str) -> list[BudgetLedgerModel]:
        """Query all ledger records for a run."""
        with self.session_factory() as session:
            stmt = select(BudgetLedgerModel).where(BudgetLedgerModel.run_id == run_id)
            return list(session.execute(stmt).scalars().all())


class BudgetedCallService:
    """Coordinates quota reservation, external adapter invocation, spend commit and failure release."""

    def __init__(self, budget_service: BudgetService, adapter: ExternalCallAdapter) -> None:
        self.budget_service = budget_service
        self.adapter = adapter

    def execute(
        self,
        run_id: str,
        attempt_key: str,
        calls: int,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Execute call through adapter with strict pre-call quota reservation and failure release."""
        # 1. Idempotency check: if already committed, return without re-invoking adapter
        with self.budget_service.session_factory() as session:
            stmt = select(BudgetLedgerModel).where(BudgetLedgerModel.attempt_key == attempt_key)
            existing = session.execute(stmt).scalars().first()
            if existing is not None and existing.status == "COMMITTED":
                return {"status": "already_committed", "attempt_key": attempt_key}

        # 2. Reserve quota: will raise BudgetExceededError before adapter invocation if quota exceeded
        res = self.budget_service.reserve(
            run_id=run_id,
            kind="external_api_call",
            amount=str(calls),
            unit="calls",
            attempt_key=attempt_key,
        )

        # 3. Invoke adapter; commit spend on success, release reservation on failure
        try:
            result = self.adapter.execute_call(payload)
            self.budget_service.commit_spend(res.reservation_id, str(calls))
            return result
        except Exception:
            self.budget_service.release(res.reservation_id)
            raise
