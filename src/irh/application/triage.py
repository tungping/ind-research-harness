"""Triage use case: rule-based classification of observations."""

from __future__ import annotations

import json
from pathlib import Path

from sqlalchemy import select

from irh.application.workspace import load_workspace_config
from irh.contracts.triage import TriageAction, TriageDecision
from irh.domain.common import IdFactory
from irh.domain.domain_pack import (
    DomainPack,
    DomainPackError,
    load_workspace_domain_pack,
    merge_keywords,
)
from irh.infrastructure.artifacts.store import ArtifactStore
from irh.infrastructure.persistence.database import create_sqlite_engine, get_session_factory
from irh.infrastructure.persistence.models import (
    ObservationModel,
    RunModel,
    RunRecordModel,
    SourceSnapshotModel,
)
from irh.ports.clock import Clock, SystemClock

BASE_FALSIFIER_KEYWORDS = (
    "correction",
    "restatement",
    "withdrawn",
    "retracted",
    "downward revision",
    "loss",
    "falsifier",
    "unexpected decline",
    "cancels order",
    "cancelled order",
    "更正",
    "修正",
    "撤回",
    "下滑",
    "下调",
)

BASE_ANALYZE_KEYWORDS = (
    "revenue",
    "operating income",
    "shipment",
    "asp",
    "margin",
    "guidance",
    "units",
    "$",
    "收入",
    "利润",
    "出货",
    "指引",
)

FALSIFIER_KEYWORDS = BASE_FALSIFIER_KEYWORDS

ANALYZE_KEYWORDS = (
    "revenue",
    "operating income",
    "shipment",
    "hbm",
    "dram",
    "asp",
    "margin",
    "guidance",
    "bit growth",
    "units",
    "$",
    "收入",
    "利润",
    "出货",
    "存储",
    "芯片",
    "指引",
)

RECORD_KEYWORDS = (
    "wafer",
    "accelerator",
    "nand",
    "packaging",
    "capacity",
    "inventory",
    "compute",
    "tsmc",
    "nvidia",
    "sk hynix",
    "samsung",
    "micron",
    "晶圆",
    "算力",
    "库存",
    "产能",
)


def triage_observations(
    workspace_path: Path,
    scan_id: str | None = None,
    clock: Clock | None = None,
) -> list[TriageDecision]:
    """Evaluate observations against deterministic triage rules."""
    if clock is None:
        clock = SystemClock()

    ws_config = load_workspace_config(workspace_path)
    try:
        domain_pack: DomainPack | None = load_workspace_domain_pack(workspace_path)
    except DomainPackError:
        domain_pack = None
    store = ArtifactStore(workspace_path)
    engine = create_sqlite_engine(workspace_path / "state.sqlite3")
    session_factory = get_session_factory(engine)

    decisions: list[TriageDecision] = []

    with session_factory() as session:
        # Fetch observations
        stmt = select(ObservationModel, SourceSnapshotModel.normalized_hash).join(
            SourceSnapshotModel, ObservationModel.snapshot_id == SourceSnapshotModel.snapshot_id
        )
        rows = session.execute(stmt).all()

        for obs, norm_hash in rows:
            # Read snippet text
            snippet = ""
            try:
                norm_text = store.retrieve(norm_hash).decode("utf-8")
                # Look for locator in norm_text
                for line in norm_text.split("\n"):
                    if obs.locator in line or obs.text_hash in line:
                        snippet = line
                        break
                if not snippet:
                    snippet = norm_text[:200]
            except Exception:
                snippet = f"locator:{obs.locator}"

            decision = _evaluate_observation(
                obs.observation_id, obs.text_hash, snippet, pack=domain_pack
            )
            decisions.append(decision)

        # Persist triage results
        if decisions:
            triage_id = IdFactory.make_id(ws_config.mode, seed=f"triage-{clock.now_iso()}")
            target_run_id = scan_id or triage_id
            if not session.get(RunModel, target_run_id):
                run = RunModel(
                    run_id=target_run_id,
                    kind="triage",
                    topic_id=ws_config.topic_id,
                    lifecycle="COMPLETED",
                    stage="triage",
                    checkpoint_version=0,
                )
                session.add(run)
                session.flush()

            rec_id = IdFactory.make_id(ws_config.mode, seed=f"rec-{triage_id}")
            run_record = RunRecordModel(
                record_id=rec_id,
                run_id=target_run_id,
                record_kind="triage_decisions",
                stage="triage",
                attempt_no=1,
                input_digest=triage_id,
                artifact_hash=None,
                payload_json=json.dumps([d.model_dump() for d in decisions], sort_keys=True),
                created_at=clock.now_iso(),
            )
            session.add(run_record)
            session.commit()

    engine.dispose()
    return decisions


def _evaluate_observation(
    observation_id: str,
    text_hash: str,
    text: str,
    *,
    pack: DomainPack | None = None,
) -> TriageDecision:
    """Classify a single observation using explainable rule hierarchy."""
    lower_text = text.lower()

    if not lower_text.strip() or len(lower_text.strip()) < 5:
        return TriageDecision(
            observation_id=observation_id,
            action=TriageAction.IGNORE,
            rule_id="RULE-IGNORE-01",
            input_digest=text_hash,
            reason="Observation text is empty or too short",
        )

    if pack is not None:
        falsifier_kws = merge_keywords(pack.triage.falsifier, BASE_FALSIFIER_KEYWORDS)
        analyze_kws = merge_keywords(pack.triage.analyze, BASE_ANALYZE_KEYWORDS)
        record_kws = pack.triage.record
        domain_label = pack.domain_id
    else:
        falsifier_kws = FALSIFIER_KEYWORDS
        analyze_kws = ANALYZE_KEYWORDS
        record_kws = RECORD_KEYWORDS
        domain_label = "semiconductor"

    for kw in falsifier_kws:
        if kw.lower() in lower_text:
            return TriageDecision(
                observation_id=observation_id,
                action=TriageAction.RESEARCH,
                rule_id="RULE-RESEARCH-01",
                input_digest=text_hash,
                reason=f"Matches potential falsifier or critical retraction keyword '{kw}'",
            )

    for kw in analyze_kws:
        if kw.lower() in lower_text:
            return TriageDecision(
                observation_id=observation_id,
                action=TriageAction.ANALYZE,
                rule_id="RULE-ANALYZE-01",
                input_digest=text_hash,
                reason=f"Contains quantitative operational/financial disclosure keyword '{kw}'",
            )

    for kw in record_kws:
        if kw.lower() in lower_text:
            return TriageDecision(
                observation_id=observation_id,
                action=TriageAction.RECORD,
                rule_id="RULE-RECORD-01",
                input_digest=text_hash,
                reason=f"Contains {domain_label} domain context keyword '{kw}'",
            )

    return TriageDecision(
        observation_id=observation_id,
        action=TriageAction.DEFER,
        rule_id="RULE-DEFER-01",
        input_digest=text_hash,
        reason="Peripheral content not triggering immediate analysis or research criteria",
    )
