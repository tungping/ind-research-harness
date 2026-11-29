"""TUI-Driven 3-Day Flagship Showcase, Multi-Domain Micro-Showcases, and GitHub Pages Portal Exporter.

Supports both instant deterministic execution inside the interactive TUI (``/showcase``)
and hybrid 3-day live collection where the user also adds real URLs/PDFs via ``/add`` or
``/search`` on Day 1, Day 2, and Day 3.
"""

from __future__ import annotations

import json
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select

from irh import __version__
from irh.application.failure_attribution import FailureAttributionLedger
from irh.application.html_visualizer import (
    build_workspace_visualization_bundle,
    export_workspace_html_report,
)
from irh.application.ingest import ingest_manifest
from irh.application.paper_sandbox import run_epistemic_paper_simulation
from irh.application.qa import QAEngine
from irh.application.quick_add import quick_search_and_ingest
from irh.application.reporting import ReportService
from irh.application.runner import ControlledRunner
from irh.application.service_adapter import build_dify_openapi_schema
from irh.application.state_authority import StateAuthority
from irh.application.storyline_replay import export_storyline_replay_html
from irh.application.workspace import init_workspace, load_workspace_config
from irh.contracts.canonical import (
    CanonicalLink,
    CanonicalRevision,
    ClaimPayload,
    ClaimType,
    ConfidenceLevel,
    EvidencePayload,
    LinkRelation,
    ObjectKind,
    QuestionPayload,
    ThesisPayload,
    ValidityStatus,
)
from irh.contracts.diff import CreateRevisionOp, RetractOp, StateDiff
from irh.contracts.failure_attribution import (
    FailureAttributionRequest,
    FailureCause,
    FailureCauseCategory,
    FailureEventKind,
)
from irh.contracts.research import QuestionType, ResearchContract
from irh.contracts.result import (
    Citation,
    Completeness,
    ProposedClaim,
    ResultPackage,
)
from irh.domain.common import NumericFact, WorkspaceMode
from irh.domain.domain_pack import load_domain_pack, normalize_domain_id
from irh.infrastructure.persistence.database import create_sqlite_engine, get_session_factory
from irh.infrastructure.persistence.models import (
    ReportBuildModel,
    RunModel,
    RunRecordModel,
    SourceSnapshotModel,
)
from irh.ports.clock import SimulatedClock
from irh.resources import DOMAINS_DIR


def switch_workspace_domain(workspace_path: Path, domain_id: str) -> dict[str, Any]:
    """Validate and switch the active DomainPack for an existing workspace."""
    ws = Path(workspace_path).resolve()
    norm_id = normalize_domain_id(domain_id)
    pack = load_domain_pack(norm_id)
    cfg = load_workspace_config(ws)

    toml_path = ws / "workspace.toml"
    raw_lines = toml_path.read_text(encoding="utf-8").splitlines()
    updated_lines: list[str] = []
    replaced = False
    for line in raw_lines:
        if line.strip().startswith("domain ="):
            updated_lines.append(f'domain = "{pack.domain_id}"')
            replaced = True
        else:
            updated_lines.append(line)
    if not replaced:
        updated_lines.append(f'domain = "{pack.domain_id}"')
    toml_path.write_text("\n".join(updated_lines) + "\n", encoding="utf-8")

    cfg_dir = ws / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    domain_src = DOMAINS_DIR / f"{pack.domain_id}.toml"
    if domain_src.is_file():
        shutil.copy2(domain_src, cfg_dir / "domain.toml")

    return {
        "workspace_path": str(ws),
        "previous_domain": cfg.domain,
        "domain_id": pack.domain_id,
        "name": pack.name,
        "playbook_id": pack.playbook_id,
        "playbook_version": pack.playbook_version,
        "analyst_role": pack.analyst_role,
    }


def _ensure_workspace_initialized(
    workspace_path: Path,
    *,
    domain: str,
    topic_id: str,
    clock: SimulatedClock,
) -> None:
    ws = Path(workspace_path).resolve()
    if (ws / "workspace.toml").is_file() and (ws / "state.sqlite3").is_file():
        cfg = load_workspace_config(ws)
        if cfg.domain != domain:
            switch_workspace_domain(ws, domain)
        return
    init_workspace(
        ws,
        mode=WorkspaceMode.OFFLINE,
        topic_id=topic_id,
        domain=domain,
        clock=clock,
    )


def _lookup_snapshot_meta(workspace_path: Path, snapshot_id: str) -> tuple[str, str]:
    """Return (source_id, normalized_hash) for a given snapshot_id."""
    engine = create_sqlite_engine(workspace_path / "state.sqlite3")
    try:
        session_factory = get_session_factory(engine)
        with session_factory() as session:
            snap = session.get(SourceSnapshotModel, snapshot_id)
            if snap is None:
                raise ValueError(f"Snapshot '{snapshot_id}' not found in workspace.")
            return snap.source_id, snap.normalized_hash
    finally:
        engine.dispose()


def _latest_qa_record_id(workspace_path: Path, run_id: str) -> str:
    """Return the latest qa_report RunRecordModel.record_id for a run_id."""
    engine = create_sqlite_engine(workspace_path / "state.sqlite3")
    try:
        session_factory = get_session_factory(engine)
        with session_factory() as session:
            rec = (
                session.execute(
                    select(RunRecordModel)
                    .where(
                        RunRecordModel.run_id == run_id,
                        RunRecordModel.record_kind == "qa_report",
                    )
                    .order_by(RunRecordModel.attempt_no.desc())
                )
                .scalars()
                .first()
            )
            if rec is None:
                raise ValueError(f"No qa_report record found for run '{run_id}'.")
            return rec.record_id
    finally:
        engine.dispose()


def _create_or_load_run(
    runner: ControlledRunner,
    *,
    question: str,
    question_type: QuestionType,
    run_id: str,
) -> tuple[str, ResearchContract, bool]:
    """Create a new run or load its existing contract if run_id already exists."""
    with runner.session_factory() as session:
        existing = session.get(RunModel, run_id)
        if existing is not None:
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
            if rec is not None:
                return run_id, ResearchContract.model_validate_json(rec.payload_json), True
    created_id, contract = runner.create_run(
        question=question,
        question_type=question_type,
        run_id=run_id,
    )
    return created_id, contract, False


def run_showcase_day1(
    workspace_path: Path,
    *,
    live_search_query: str | None = None,
) -> dict[str, Any]:
    """Execute Day 1 of the Flagship 3-Day Semiconductor HBM3E Showcase."""
    ws = Path(workspace_path).resolve()
    clock = SimulatedClock("2026-10-21T09:00:00Z")
    _ensure_workspace_initialized(
        ws,
        domain="semiconductor",
        topic_id="semiconductors-chips-memory",
        clock=clock,
    )
    cfg = load_workspace_config(ws)
    is_fixture = cfg.mode == WorkspaceMode.FIXTURE

    live_search_summary: dict[str, Any] | None = None
    if live_search_query and live_search_query.strip():
        live_search_summary = quick_search_and_ingest(
            ws,
            live_search_query.strip(),
            max_results=2,
        ).model_dump(mode="json")

    inbox_dir = ws / "inbox"
    inbox_dir.mkdir(parents=True, exist_ok=True)

    doc_table = inbox_dir / "day1_hbm3e_capacity_table.md"
    table_text = (
        "# CY2025Q4 HBM3E Wafer Capacity, ASP & Market Share Benchmark\n\n"
        "<!-- locator: page.1.table.1 -->\n"
        "| Vendor | Fiscal/Calendar Period | HBM3E Wafer Capacity | Market Share | 12-High Status |\n"
        "| --- | --- | --- | --- | --- |\n"
        "| SK hynix | 2025Q4 | 95000 WSPM | 52% | Volume leadership in 12-high HBM3E |\n"
        "| Samsung | 2025Q4 | 70000 WSPM | 30% | 8-high steady; 12-high qualification ongoing |\n"
        "| Micron | FY26Q1 | 45 kWSPM | 18% | Rapid 12-high ramp on 1-beta node |\n\n"
        "SK hynix 2025Q4 HBM3E wafer capacity reached 95000 WSPM with 52% market share.\n"
        "Samsung 2025Q4 HBM3E wafer capacity reached 70000 WSPM with 30% market share.\n"
    )
    doc_table.write_text(table_text, encoding="utf-8")

    doc_micron = inbox_dir / "day1_micron_fy26q1_filing.txt"
    micron_quote = (
        "Micron FY26Q1 HBM3E wafer capacity reached 45 kWSPM (45000 WSPM) "
        "with 18% market share as 12-high qualification ramps."
    )
    doc_micron.write_text(micron_quote + "\n", encoding="utf-8")

    manifest_day1 = {
        "manifest_id": "man-showcase-day1",
        "sources": [
            {
                "path": "day1_hbm3e_capacity_table.md",
                "source_type": "md",
                "publisher": "Semiconductor Supply Chain Quarterly",
                "canonical_locator": "https://semi-quarterly.example.com/2025q4-hbm3e-capacity-table",
                "identity_key": "semi-quarterly:hbm3e-table:2026-10-21",
                "published_at": "2026-10-21",
                "data_period": "2025Q4",
                "synthetic": True,
            },
            {
                "path": "day1_micron_fy26q1_filing.txt",
                "source_type": "txt",
                "publisher": "Micron Technology IR",
                "canonical_locator": "https://investors.micron.example.com/fy26q1-hbm3e",
                "identity_key": "micron-ir:fy26q1-hbm3e:2026-10-21",
                "published_at": "2026-10-21",
                "data_period": "FY26Q1",
                "synthetic": True,
            },
        ],
    }
    manifest_path = inbox_dir / "manifest_showcase_day1.json"
    manifest_path.write_text(json.dumps(manifest_day1, indent=2), encoding="utf-8")
    ingest_res = ingest_manifest(ws, manifest_path, clock=clock)
    snap_table_id = ingest_res.items[0].snapshot_id or "snp-day1-table"
    snap_micron_id = ingest_res.items[1].snapshot_id or "snp-day1-micron"
    src_table_id, hash_table = _lookup_snapshot_meta(ws, snap_table_id)
    src_micron_id, hash_micron = _lookup_snapshot_meta(ws, snap_micron_id)

    auth = StateAuthority(ws, clock=clock)
    try:
        current_objs = {r.object_id: r for r in auth.get_current_state()}
        if "ths-hbm-bull" not in current_objs:
            # Evaluate Day 1 baseline package through QAEngine (verifying FY26Q1->CY2025Q4 & 45 kWSPM->45000 WSPM & 18+52+30=100% share)
            runner = ControlledRunner(ws, clock=clock)
            try:
                run1_id, contract1, _ = _create_or_load_run(
                    runner,
                    question="Establish CY2025Q4 HBM3E capacity, market share & Bull/Base/Bear competing scenarios",
                    question_type=QuestionType.FACTUAL,
                    run_id="run-showcase-day1",
                )
                sk_quote = (
                    "SK hynix 2025Q4 HBM3E wafer capacity reached 95000 WSPM with 52% market share."
                )
                sam_quote = (
                    "Samsung 2025Q4 HBM3E wafer capacity reached 70000 WSPM with 30% market share."
                )
                pkg_day1 = ResultPackage(
                    run_id=run1_id,
                    contract_id=contract1.contract_id,
                    contract_hash=contract1.compute_hash(),
                    executor_id="showcase-day1-executor",
                    completeness=Completeness.COMPLETE,
                    simulated=is_fixture,
                    requirement_manifest=dict.fromkeys(contract1.requirement_ids, "MET"),
                    proposed_claims=[
                        ProposedClaim(
                            claim_id="clm-micron-q4",
                            title="Micron HBM3E Capacity and Market Share",
                            statement="Micron CY2025Q4 (aligned from FY26Q1) HBM3E wafer capacity reached 45000 WSPM with 18% market share.",
                            claim_type=ClaimType.FACT,
                            confidence=ConfidenceLevel.HIGH,
                            numeric_facts=[
                                NumericFact(
                                    raw_text="Micron: HBM3E Wafer Capacity 45000",
                                    value="45000",
                                    unit="WSPM",
                                    period="CY2025Q4",
                                    basis="conversion: 45 kWSPM = 45000 WSPM",
                                ),
                                NumericFact(
                                    raw_text="Micron: HBM3E Market Share 18%",
                                    value="18",
                                    unit="%",
                                    period="CY2025Q4",
                                    basis="conversion: FY26Q1 aligned to CY2025Q4",
                                ),
                            ],
                            citations=[
                                Citation(
                                    source_id=src_micron_id,
                                    snapshot_id=snap_micron_id,
                                    locator="sec:fy26q1",
                                    text_hash=hash_micron,
                                    quote=micron_quote,
                                    reported_origin="micron_ir",
                                    numeric_fact=NumericFact(
                                        raw_text="45 kWSPM",
                                        value="45",
                                        unit="kWSPM",
                                        period="FY26Q1",
                                    ),
                                ),
                                Citation(
                                    source_id=src_table_id,
                                    snapshot_id=snap_table_id,
                                    locator="page.1.table.1",
                                    text_hash=hash_table,
                                    quote="45 kWSPM",
                                    reported_origin="semi_quarterly",
                                    numeric_fact=NumericFact(
                                        raw_text="18%",
                                        value="18",
                                        unit="%",
                                        period="FY26Q1",
                                    ),
                                ),
                            ],
                        ),
                        ProposedClaim(
                            claim_id="clm-skhynix-q4",
                            title="SK hynix HBM3E Capacity and Market Share",
                            statement=sk_quote,
                            claim_type=ClaimType.FACT,
                            confidence=ConfidenceLevel.MEDIUM,
                            numeric_facts=[
                                NumericFact(
                                    raw_text="SK hynix: HBM3E Wafer Capacity 95000",
                                    value="95000",
                                    unit="WSPM",
                                    period="2025Q4",
                                    basis="conversion: 95000 WSPM benchmark table",
                                ),
                                NumericFact(
                                    raw_text="SK hynix: HBM3E Market Share 52%",
                                    value="52",
                                    unit="%",
                                    period="2025Q4",
                                    basis="conversion: 52% share benchmark table",
                                ),
                            ],
                            citations=[
                                Citation(
                                    source_id=src_table_id,
                                    snapshot_id=snap_table_id,
                                    locator="page.1.table.1",
                                    text_hash=hash_table,
                                    quote=sk_quote,
                                    reported_origin="semi_quarterly",
                                    numeric_fact=NumericFact(
                                        raw_text="95000 WSPM",
                                        value="95000",
                                        unit="WSPM",
                                        period="2025Q4",
                                    ),
                                ),
                                Citation(
                                    source_id=src_table_id,
                                    snapshot_id=snap_table_id,
                                    locator="page.1.table.1",
                                    text_hash=hash_table,
                                    quote=sk_quote,
                                    reported_origin="semi_quarterly",
                                    numeric_fact=NumericFact(
                                        raw_text="52%",
                                        value="52",
                                        unit="%",
                                        period="2025Q4",
                                    ),
                                ),
                            ],
                        ),
                        ProposedClaim(
                            claim_id="clm-samsung-q4",
                            title="Samsung HBM3E Capacity and Market Share",
                            statement=sam_quote,
                            claim_type=ClaimType.FACT,
                            confidence=ConfidenceLevel.MEDIUM,
                            numeric_facts=[
                                NumericFact(
                                    raw_text="Samsung: HBM3E Wafer Capacity 70000",
                                    value="70000",
                                    unit="WSPM",
                                    period="2025Q4",
                                    basis="conversion: 70000 WSPM benchmark table",
                                ),
                                NumericFact(
                                    raw_text="Samsung: HBM3E Market Share 30%",
                                    value="30",
                                    unit="%",
                                    period="2025Q4",
                                    basis="conversion: 30% share benchmark table",
                                ),
                            ],
                            citations=[
                                Citation(
                                    source_id=src_table_id,
                                    snapshot_id=snap_table_id,
                                    locator="page.1.table.1",
                                    text_hash=hash_table,
                                    quote=sam_quote,
                                    reported_origin="semi_quarterly",
                                    numeric_fact=NumericFact(
                                        raw_text="70000 WSPM",
                                        value="70000",
                                        unit="WSPM",
                                        period="2025Q4",
                                    ),
                                ),
                                Citation(
                                    source_id=src_table_id,
                                    snapshot_id=snap_table_id,
                                    locator="page.1.table.1",
                                    text_hash=hash_table,
                                    quote=sam_quote,
                                    reported_origin="semi_quarterly",
                                    numeric_fact=NumericFact(
                                        raw_text="30%",
                                        value="30",
                                        unit="%",
                                        period="2025Q4",
                                    ),
                                ),
                            ],
                        ),
                    ],
                )
                qa_eng = QAEngine(ws, clock=clock)
                try:
                    qa_rep1 = qa_eng.evaluate(contract1, pkg_day1, persist=True)
                finally:
                    qa_eng.close()
                runner._update_run_state(
                    run_id=run1_id,
                    lifecycle="FINISHED",
                    stage="COMMIT",
                    resolution="COMMITTED",
                    commit_disposition="committed",
                    checkpoint_version=auth.get_current_state_version() + 1,
                )
            finally:
                runner.close()

            base_ver = auth.get_current_state_version()
            diff1 = StateDiff(
                diff_id=f"diff-showcase-day1-v{base_ver + 1}",
                topic_id=cfg.topic_id,
                base_state_version=base_ver,
                policy_version=cfg.policy_name,
                idempotency_key=f"idemp-showcase-day1-v{base_ver + 1}",
                qa_record_digest=qa_rep1.qa_digest,
                simulated=is_fixture,
                reason="Day 1 baseline HBM3E metrics and Bull/Base/Bear competing scenarios",
                operations=[
                    CreateRevisionOp(
                        revision=CanonicalRevision(
                            object_id="evi-micron-q4",
                            revision=1,
                            kind=ObjectKind.EVIDENCE,
                            topic_id=cfg.topic_id,
                            validity=ValidityStatus.ACTIVE,
                            confidence=ConfidenceLevel.HIGH,
                            payload=EvidencePayload(
                                snapshot_id=snap_micron_id,
                                locator="page.1.table.1",
                                extracted_text=micron_quote,
                                numeric_facts=[
                                    NumericFact(
                                        raw_text="Micron: HBM3E Wafer Capacity 45000",
                                        value="45000",
                                        unit="WSPM",
                                        period="FY26Q1",
                                        basis="conversion: 45 kWSPM = 45000 WSPM",
                                    ),
                                    NumericFact(
                                        raw_text="Micron: HBM3E Market Share 18%",
                                        value="18",
                                        unit="%",
                                        period="FY26Q1",
                                    ),
                                ],
                            ).model_dump(mode="json"),
                            search_text=micron_quote,
                        )
                    ),
                    CreateRevisionOp(
                        revision=CanonicalRevision(
                            object_id="evi-skhynix-q4",
                            revision=1,
                            kind=ObjectKind.EVIDENCE,
                            topic_id=cfg.topic_id,
                            validity=ValidityStatus.ACTIVE,
                            confidence=ConfidenceLevel.HIGH,
                            payload=EvidencePayload(
                                snapshot_id=snap_table_id,
                                locator="page.1.table.1",
                                extracted_text=sk_quote,
                                numeric_facts=[
                                    NumericFact(
                                        raw_text="SK hynix: HBM3E Wafer Capacity 95000",
                                        value="95000",
                                        unit="WSPM",
                                        period="2025Q4",
                                    ),
                                    NumericFact(
                                        raw_text="SK hynix: HBM3E Market Share 52%",
                                        value="52",
                                        unit="%",
                                        period="2025Q4",
                                    ),
                                ],
                            ).model_dump(mode="json"),
                            search_text=sk_quote,
                        )
                    ),
                    CreateRevisionOp(
                        revision=CanonicalRevision(
                            object_id="evi-samsung-q4",
                            revision=1,
                            kind=ObjectKind.EVIDENCE,
                            topic_id=cfg.topic_id,
                            validity=ValidityStatus.ACTIVE,
                            confidence=ConfidenceLevel.HIGH,
                            payload=EvidencePayload(
                                snapshot_id=snap_table_id,
                                locator="page.1.table.1",
                                extracted_text=sam_quote,
                                numeric_facts=[
                                    NumericFact(
                                        raw_text="Samsung: HBM3E Wafer Capacity 70000",
                                        value="70000",
                                        unit="WSPM",
                                        period="2025Q4",
                                    ),
                                    NumericFact(
                                        raw_text="Samsung: HBM3E Market Share 30%",
                                        value="30",
                                        unit="%",
                                        period="2025Q4",
                                    ),
                                ],
                            ).model_dump(mode="json"),
                            search_text=sam_quote,
                        )
                    ),
                    CreateRevisionOp(
                        revision=CanonicalRevision(
                            object_id="clm-micron-q4",
                            revision=1,
                            kind=ObjectKind.CLAIM,
                            topic_id=cfg.topic_id,
                            validity=ValidityStatus.ACTIVE,
                            confidence=ConfidenceLevel.HIGH,
                            payload=ClaimPayload(
                                claim_type=ClaimType.FACT,
                                subject="Micron",
                                statement="Micron FY26Q1 (aligned CY2025Q4) HBM3E wafer capacity reached 45,000 WSPM (45 kWSPM) with 18% market share.",
                                applicable_scope="general",
                            ).model_dump(mode="json"),
                            search_text="Micron FY26Q1 CY2025Q4 45000 WSPM 18% market share",
                        ),
                        links=[
                            CanonicalLink(
                                owner_id="clm-micron-q4",
                                owner_revision=1,
                                target_id="evi-micron-q4",
                                target_revision=1,
                                relation=LinkRelation.SUPPORTS,
                                rationale="Micron FY26Q1 filing & benchmark table",
                            )
                        ],
                    ),
                    CreateRevisionOp(
                        revision=CanonicalRevision(
                            object_id="clm-skhynix-q4",
                            revision=1,
                            kind=ObjectKind.CLAIM,
                            topic_id=cfg.topic_id,
                            validity=ValidityStatus.ACTIVE,
                            confidence=ConfidenceLevel.HIGH,
                            payload=ClaimPayload(
                                claim_type=ClaimType.FACT,
                                subject="SK hynix",
                                statement=sk_quote,
                                applicable_scope="general",
                            ).model_dump(mode="json"),
                            search_text=sk_quote,
                        ),
                        links=[
                            CanonicalLink(
                                owner_id="clm-skhynix-q4",
                                owner_revision=1,
                                target_id="evi-skhynix-q4",
                                target_revision=1,
                                relation=LinkRelation.SUPPORTS,
                                rationale="CY2025Q4 benchmark table",
                            )
                        ],
                    ),
                    CreateRevisionOp(
                        revision=CanonicalRevision(
                            object_id="clm-samsung-q4",
                            revision=1,
                            kind=ObjectKind.CLAIM,
                            topic_id=cfg.topic_id,
                            validity=ValidityStatus.ACTIVE,
                            confidence=ConfidenceLevel.MEDIUM,
                            payload=ClaimPayload(
                                claim_type=ClaimType.FACT,
                                subject="Samsung",
                                statement=sam_quote,
                                applicable_scope="general",
                            ).model_dump(mode="json"),
                            search_text=sam_quote,
                        ),
                        links=[
                            CanonicalLink(
                                owner_id="clm-samsung-q4",
                                owner_revision=1,
                                target_id="evi-samsung-q4",
                                target_revision=1,
                                relation=LinkRelation.SUPPORTS,
                                rationale="CY2025Q4 benchmark table",
                            )
                        ],
                    ),
                    CreateRevisionOp(
                        revision=CanonicalRevision(
                            object_id="ths-hbm-bull",
                            revision=1,
                            kind=ObjectKind.THESIS,
                            topic_id=cfg.topic_id,
                            validity=ValidityStatus.ACTIVE,
                            confidence=ConfidenceLevel.MEDIUM,
                            payload=ThesisPayload(
                                statement="[BULL] AI training cluster ramp drives 12-high HBM3E supply shortage and 50%+ capacity expansion through CY2026.",
                                hypothesis="Bull Case: Sustained 12-high HBM3E shortage & ASP premium",
                                competing_hypotheses=["ths-hbm-base", "ths-hbm-bear"],
                                falsifiers=[
                                    "Major cloud OEM cancels or delays 12-high HBM3E allocation"
                                ],
                            ).model_dump(mode="json"),
                            search_text="Bull Case 12-high HBM3E supply shortage",
                        ),
                        links=[
                            CanonicalLink(
                                owner_id="ths-hbm-bull",
                                owner_revision=1,
                                target_id="clm-skhynix-q4",
                                target_revision=1,
                                relation=LinkRelation.SUPPORTS,
                                rationale="SK hynix 95,000 WSPM & 52% share leadership",
                            ),
                            CanonicalLink(
                                owner_id="ths-hbm-bull",
                                owner_revision=1,
                                target_id="clm-micron-q4",
                                target_revision=1,
                                relation=LinkRelation.SUPPORTS,
                                rationale="Micron 45 kWSPM 12-high ramp",
                            ),
                        ],
                    ),
                    CreateRevisionOp(
                        revision=CanonicalRevision(
                            object_id="ths-hbm-base",
                            revision=1,
                            kind=ObjectKind.THESIS,
                            topic_id=cfg.topic_id,
                            validity=ValidityStatus.ACTIVE,
                            confidence=ConfidenceLevel.MEDIUM,
                            payload=ThesisPayload(
                                statement="[BASE] HBM3E industry wafer output expands steadily in balanced equilibrium with hyperscaler capex guidance.",
                                hypothesis="Base Case: Balanced HBM3E bit growth & stable vendor shares",
                                competing_hypotheses=["ths-hbm-bull", "ths-hbm-bear"],
                                falsifiers=[
                                    "Industry HBM3E ASP drops >15% QoQ across two consecutive quarters"
                                ],
                            ).model_dump(mode="json"),
                            search_text="Base Case balanced HBM3E bit growth",
                        ),
                        links=[
                            CanonicalLink(
                                owner_id="ths-hbm-base",
                                owner_revision=1,
                                target_id="clm-skhynix-q4",
                                target_revision=1,
                                relation=LinkRelation.SUPPORTS,
                                rationale="Steady 2025Q4 baseline capacity",
                            ),
                            CanonicalLink(
                                owner_id="ths-hbm-base",
                                owner_revision=1,
                                target_id="clm-samsung-q4",
                                target_revision=1,
                                relation=LinkRelation.SUPPORTS,
                                rationale="Samsung 70,000 WSPM baseline",
                            ),
                        ],
                    ),
                    CreateRevisionOp(
                        revision=CanonicalRevision(
                            object_id="ths-hbm-bear",
                            revision=1,
                            kind=ObjectKind.THESIS,
                            topic_id=cfg.topic_id,
                            validity=ValidityStatus.ACTIVE,
                            confidence=ConfidenceLevel.LOW,
                            payload=ThesisPayload(
                                statement="[BEAR] Hyperscaler custom ASIC migration and 12-high thermal qualification delays trigger HBM3E order digestion.",
                                hypothesis="Bear Case: Custom ASIC substitution & 12-high allocation delays",
                                competing_hypotheses=["ths-hbm-bull", "ths-hbm-base"],
                                falsifiers=[
                                    "All top-3 cloud OEMs expand 12-high HBM3E orders by >25% QoQ"
                                ],
                            ).model_dump(mode="json"),
                            search_text="Bear Case custom ASIC substitution 12-high delays",
                        ),
                        links=[
                            CanonicalLink(
                                owner_id="ths-hbm-bear",
                                owner_revision=1,
                                target_id="clm-samsung-q4",
                                target_revision=1,
                                relation=LinkRelation.SUPPORTS,
                                rationale="12-high qualification ongoing risk",
                            ),
                        ],
                    ),
                    CreateRevisionOp(
                        revision=CanonicalRevision(
                            object_id="qst-hbm-oem-alloc",
                            revision=1,
                            kind=ObjectKind.QUESTION,
                            topic_id=cfg.topic_id,
                            validity=ValidityStatus.ACTIVE,
                            confidence=ConfidenceLevel.MEDIUM,
                            payload=QuestionPayload(
                                question_text="Will major cloud server OEMs maintain or delay 12-high HBM3E allocations in CY2026Q1?",
                                required_evidence="Cloud server OEM supply-chain allocation & thermal qualification disclosures",
                                resolution_criteria="Confirm Q1 2026 12-high HBM3E pull-in schedule across top cloud OEMs",
                                trigger_condition="Any cloud OEM 12-high allocation delay or cancellation notice",
                            ).model_dump(mode="json"),
                            search_text="Will major cloud server OEMs maintain or delay 12-high HBM3E allocations",
                        )
                    ),
                ],
            )
            auth.submit_diff(diff1, run_id=run1_id)
        state_ver = auth.get_current_state_version()
    finally:
        auth.close()

    rep_svc = ReportService(ws, clock=clock)
    try:
        with rep_svc.session_factory() as session:
            existing_build = (
                session.execute(
                    select(ReportBuildModel)
                    .where(
                        ReportBuildModel.window == "2026-10-21",
                        ReportBuildModel.status == "SUCCESS",
                    )
                    .order_by(ReportBuildModel.state_version.asc())
                )
                .scalars()
                .first()
            )
        if existing_build is not None:
            pulse_build_id = existing_build.build_id
            pulse_report_path = str(rep_svc.reports_dir / f"pulse_{existing_build.build_id}.md")
        else:
            pulse_res = rep_svc.build_pulse_report("2026-10-21", run_id="run-showcase-day1")
            pulse_build_id = pulse_res.build_id
            pulse_report_path = pulse_res.artifact_path
    finally:
        rep_svc.close()

    bundle = build_workspace_visualization_bundle(ws)
    scen = bundle["competing_scenarios"]
    matrix = bundle["metric_matrix"]

    return {
        "step": "day1",
        "workspace_path": str(ws),
        "domain": "semiconductor",
        "state_version": state_ver,
        "ingested_snapshots": [snap_table_id, snap_micron_id],
        "live_search": live_search_summary,
        "active_scenarios_count": int(scen["active_branch_count"]),
        "aligned_periods": list(matrix["periods"]),
        "pulse_build_id": pulse_build_id,
        "pulse_report_path": pulse_report_path,
    }


def run_showcase_day2(
    workspace_path: Path,
    *,
    live_search_query: str | None = None,
) -> dict[str, Any]:
    """Execute Day 2: Syndicated Origin Deduplication (QA-DIF-02), Red-Team Share Interception (QA-NUM-02), and State v2."""
    ws = Path(workspace_path).resolve()
    auth_check = StateAuthority(ws) if (ws / "state.sqlite3").is_file() else None
    has_day1 = False
    if auth_check is not None:
        try:
            has_day1 = any(r.object_id == "ths-hbm-bull" for r in auth_check.get_current_state())
        finally:
            auth_check.close()
    if not has_day1:
        run_showcase_day1(ws)

    clock = SimulatedClock("2026-10-22T10:00:00Z")
    cfg = load_workspace_config(ws)
    is_fixture = cfg.mode == WorkspaceMode.FIXTURE

    live_search_summary: dict[str, Any] | None = None
    if live_search_query and live_search_query.strip():
        live_search_summary = quick_search_and_ingest(
            ws,
            live_search_query.strip(),
            max_results=2,
        ).model_dump(mode="json")

    inbox_dir = ws / "inbox"
    inbox_dir.mkdir(parents=True, exist_ok=True)

    synd_a_quote = (
        "According to TrendForce, HBM3E contract pricing increases 15% in Q1 2026 "
        "as Micron FY26Q2 HBM3E wafer capacity reaches 54 kWSPM (54000 WSPM) "
        "and SK hynix 2026Q1 capacity reaches 105000 WSPM."
    )
    (inbox_dir / "day2_syndicated_news_a.txt").write_text(synd_a_quote + "\n", encoding="utf-8")

    synd_b_quote = (
        "Citing TrendForce survey data, HBM3E contract pricing increases 15% in Q1 2026 "
        "while Samsung 2026Q1 HBM3E wafer capacity reaches 72000 WSPM."
    )
    (inbox_dir / "day2_syndicated_news_b.txt").write_text(synd_b_quote + "\n", encoding="utf-8")

    indep_quote = (
        "Independent packaging equipment log confirms HBM3E contract pricing increases 15% in Q1 2026, "
        "while hyperscalers shift 20% of new AI racks to custom ASICs with lower commercial HBM intensity."
    )
    (inbox_dir / "day2_independent_cowos_disclosure.txt").write_text(
        indep_quote + "\n", encoding="utf-8"
    )

    redteam_quote = (
        "Aggressive vendor guidance claims CY2025Q4 HBM market share of 54% for SK hynix, "
        "34% for Samsung, and 22% for Micron."
    )
    (inbox_dir / "day2_redteam_share_note.txt").write_text(redteam_quote + "\n", encoding="utf-8")

    manifest_day2 = {
        "manifest_id": "man-showcase-day2",
        "sources": [
            {
                "path": "day2_syndicated_news_a.txt",
                "source_type": "txt",
                "publisher": "TechNews Asia",
                "canonical_locator": "https://technews.example.com/hbm-price-q1",
                "identity_key": "technews:hbm-price-q1:2026-10-22",
                "published_at": "2026-10-22",
                "data_period": "2026Q1",
                "synthetic": True,
            },
            {
                "path": "day2_syndicated_news_b.txt",
                "source_type": "txt",
                "publisher": "ChipDaily Digest",
                "canonical_locator": "https://chipdaily.example.com/trendforce-reprint-hbm",
                "identity_key": "chipdaily:trendforce-reprint-hbm:2026-10-22",
                "published_at": "2026-10-22",
                "data_period": "2026Q1",
                "synthetic": True,
            },
            {
                "path": "day2_independent_cowos_disclosure.txt",
                "source_type": "txt",
                "publisher": "Advanced Packaging Equipment Log",
                "canonical_locator": "https://packaging-log.example.com/2026q1-cowos-asic",
                "identity_key": "pkglog:2026q1-cowos-asic:2026-10-22",
                "published_at": "2026-10-22",
                "data_period": "2026Q1",
                "synthetic": True,
            },
            {
                "path": "day2_redteam_share_note.txt",
                "source_type": "txt",
                "publisher": "Unverified Broker Note",
                "canonical_locator": "https://broker-rumor.example.com/hbm-share-110",
                "identity_key": "broker:hbm-share-110:2026-10-22",
                "published_at": "2026-10-22",
                "data_period": "2025Q4",
                "synthetic": True,
            },
        ],
    }
    m2_path = inbox_dir / "manifest_showcase_day2.json"
    m2_path.write_text(json.dumps(manifest_day2, indent=2), encoding="utf-8")
    ing2 = ingest_manifest(ws, m2_path, clock=clock)
    snap_synd_a = ing2.items[0].snapshot_id or "snp-synd-a"
    snap_synd_b = ing2.items[1].snapshot_id or "snp-synd-b"
    snap_indep = ing2.items[2].snapshot_id or "snp-indep"
    snap_rt = ing2.items[3].snapshot_id or "snp-rt"

    src_synd_a, hash_synd_a = _lookup_snapshot_meta(ws, snap_synd_a)
    src_synd_b, hash_synd_b = _lookup_snapshot_meta(ws, snap_synd_b)
    src_indep, hash_indep = _lookup_snapshot_meta(ws, snap_indep)
    src_rt, hash_rt = _lookup_snapshot_meta(ws, snap_rt)

    # Highlight A: QA-DIF-02 Syndicated Origin Deduplication check
    runner_a = ControlledRunner(ws, clock=clock)
    try:
        run_synd_id, contract_synd, _ = _create_or_load_run(
            runner_a,
            question="Evaluate Q1 2026 HBM3E contract price +15% syndication independence",
            question_type=QuestionType.FACTUAL,
            run_id="run-showcase-day2-syndication",
        )
        pkg_synd_only = ResultPackage(
            run_id=run_synd_id,
            contract_id=contract_synd.contract_id,
            contract_hash=contract_synd.compute_hash(),
            executor_id="showcase-day2-syndication-probe",
            completeness=Completeness.COMPLETE,
            simulated=is_fixture,
            requirement_manifest=dict.fromkeys(contract_synd.requirement_ids, "MET"),
            proposed_claims=[
                ProposedClaim(
                    claim_id="clm-hbm-price-syndicated",
                    title="HBM3E Q1 Contract Price +15% (Syndicated Only)",
                    statement="HBM3E contract pricing increases 15% in Q1 2026.",
                    claim_type=ClaimType.FACT,
                    confidence=ConfidenceLevel.HIGH,
                    citations=[
                        Citation(
                            source_id=src_synd_a,
                            snapshot_id=snap_synd_a,
                            locator="p.1",
                            text_hash=hash_synd_a,
                            quote="HBM3E contract pricing increases 15% in Q1 2026",
                            reported_origin="trendforce",
                        ),
                        Citation(
                            source_id=src_synd_b,
                            snapshot_id=snap_synd_b,
                            locator="p.1",
                            text_hash=hash_synd_b,
                            quote="HBM3E contract pricing increases 15% in Q1 2026",
                            reported_origin="trendforce",
                        ),
                    ],
                )
            ],
        )
        qa_eng_a = QAEngine(ws, clock=clock)
        try:
            rep_synd = qa_eng_a.evaluate(contract_synd, pkg_synd_only, persist=False)
        finally:
            qa_eng_a.close()
        dif02_checks = [c for c in rep_synd.checks if c.rule_id == "QA-DIF-02"]
        qa_dif_02_verdict = dif02_checks[0].verdict.value if dif02_checks else "FAIL"
        qa_dif_02_reason = dif02_checks[0].reason if dif02_checks else ""

        # Highlight B: Red-Team Market Share Conservation Interception (QA-NUM-02: 54% + 34% + 22% = 110.0% > 100.5%)
        run_rt_id, contract_rt, _ = _create_or_load_run(
            runner_a,
            question="Red-Team test: mutually exclusive CY2025Q4 HBM market share sum 110%",
            question_type=QuestionType.FACTUAL,
            run_id="run-showcase-day2-redteam-num02",
        )
        pkg_redteam = ResultPackage(
            run_id=run_rt_id,
            contract_id=contract_rt.contract_id,
            contract_hash=contract_rt.compute_hash(),
            executor_id="showcase-day2-redteam-executor",
            completeness=Completeness.COMPLETE,
            simulated=is_fixture,
            requirement_manifest=dict.fromkeys(contract_rt.requirement_ids, "MET"),
            proposed_claims=[
                ProposedClaim(
                    claim_id="clm-rt-sk-share-54",
                    title="SK hynix CY2025Q4 HBM Market Share",
                    statement="SK hynix CY2025Q4 HBM market share reached 54%.",
                    claim_type=ClaimType.FACT,
                    confidence=ConfidenceLevel.MEDIUM,
                    numeric_facts=[
                        NumericFact(
                            raw_text="54% for SK hynix",
                            value="54",
                            unit="%",
                            period="2025Q4",
                        )
                    ],
                    citations=[
                        Citation(
                            source_id=src_rt,
                            snapshot_id=snap_rt,
                            locator="p.1",
                            text_hash=hash_rt,
                            quote=redteam_quote,
                            numeric_fact=NumericFact(
                                raw_text="54% for SK hynix",
                                value="54",
                                unit="%",
                                period="2025Q4",
                            ),
                        )
                    ],
                ),
                ProposedClaim(
                    claim_id="clm-rt-sam-share-34",
                    title="Samsung CY2025Q4 HBM Market Share",
                    statement="Samsung CY2025Q4 HBM market share reached 34%.",
                    claim_type=ClaimType.FACT,
                    confidence=ConfidenceLevel.MEDIUM,
                    numeric_facts=[
                        NumericFact(
                            raw_text="34% for Samsung",
                            value="34",
                            unit="%",
                            period="2025Q4",
                        )
                    ],
                    citations=[
                        Citation(
                            source_id=src_rt,
                            snapshot_id=snap_rt,
                            locator="p.1",
                            text_hash=hash_rt,
                            quote=redteam_quote,
                            numeric_fact=NumericFact(
                                raw_text="34% for Samsung",
                                value="34",
                                unit="%",
                                period="2025Q4",
                            ),
                        )
                    ],
                ),
                ProposedClaim(
                    claim_id="clm-rt-mu-share-22",
                    title="Micron CY2025Q4 HBM Market Share",
                    statement="Micron CY2025Q4 HBM market share reached 22%.",
                    claim_type=ClaimType.FACT,
                    confidence=ConfidenceLevel.MEDIUM,
                    numeric_facts=[
                        NumericFact(
                            raw_text="22% for Micron",
                            value="22",
                            unit="%",
                            period="2025Q4",
                        )
                    ],
                    citations=[
                        Citation(
                            source_id=src_rt,
                            snapshot_id=snap_rt,
                            locator="p.1",
                            text_hash=hash_rt,
                            quote=redteam_quote,
                            numeric_fact=NumericFact(
                                raw_text="22% for Micron",
                                value="22",
                                unit="%",
                                period="2025Q4",
                            ),
                        )
                    ],
                ),
            ],
        )
        runner_a.execute_run(run_rt_id, result_package=pkg_redteam)
    finally:
        runner_a.close()

    qa_eng_rt = QAEngine(ws, clock=clock)
    try:
        rep_rt_check = qa_eng_rt.evaluate(contract_rt, pkg_redteam, persist=False)
    finally:
        qa_eng_rt.close()
    num02_checks = [c for c in rep_rt_check.checks if c.rule_id == "QA-NUM-02"]
    qa_num_02_verdict = num02_checks[0].verdict.value if num02_checks else "FAIL"
    qa_num_02_reason = num02_checks[0].reason if num02_checks else ""

    qa_rec_id = _latest_qa_record_id(ws, run_rt_id)
    fa_ledger = FailureAttributionLedger(ws, clock=clock)
    try:
        fa_rec = fa_ledger.record(
            FailureAttributionRequest(
                failure_id="fail-showcase-day2-qa-num-02",
                run_id=run_rt_id,
                event_kind=FailureEventKind.FAILURE,
                occurred_at=datetime(2026, 10, 22, 10, 5, tzinfo=UTC),
                contract_id=contract_rt.contract_id,
                contract_version=contract_rt.version,
                policy_id=cfg.policy_name,
                policy_version="1.0",
                attempt_count=1,
                primary_cause=FailureCause(
                    category=FailureCauseCategory.QA,
                    rationale=(
                        "QA-NUM-02 deterministically blocked Red-Team HBM market share claims "
                        "summing to 110% (54% + 34% + 22% > 100.5%) in period CY2025Q4."
                    ),
                    evidence_record_ids=[qa_rec_id],
                ),
                next_step="Reject unverified broker note and preserve Day 1 verified 100.0% share baseline.",
            )
        )
    finally:
        fa_ledger.close()

    # Highlight C: Corroboration & Gap Follow-up Commit (State v2)
    auth = StateAuthority(ws, clock=clock)
    try:
        curr_objs = {r.object_id: r for r in auth.get_current_state()}
        if "clm-hbm-price-q1" not in curr_objs:
            base_ver = auth.get_current_state_version()
            diff2 = StateDiff(
                diff_id=f"diff-showcase-day2-v{base_ver + 1}",
                topic_id=cfg.topic_id,
                base_state_version=base_ver,
                policy_version=cfg.policy_name,
                idempotency_key=f"idemp-showcase-day2-v{base_ver + 1}",
                simulated=is_fixture,
                reason="Day 2 independent pricing corroboration, CY2026Q1 capacity matrix & ASIC counter-evidence",
                operations=[
                    CreateRevisionOp(
                        revision=CanonicalRevision(
                            object_id="evi-micron-q1-26",
                            revision=1,
                            kind=ObjectKind.EVIDENCE,
                            topic_id=cfg.topic_id,
                            validity=ValidityStatus.ACTIVE,
                            confidence=ConfidenceLevel.HIGH,
                            payload=EvidencePayload(
                                snapshot_id=snap_synd_a,
                                locator="p.1",
                                extracted_text=synd_a_quote,
                                numeric_facts=[
                                    NumericFact(
                                        raw_text="Micron: HBM3E Wafer Capacity 54000",
                                        value="54000",
                                        unit="WSPM",
                                        period="FY26Q2",
                                        basis="conversion: 54 kWSPM = 54000 WSPM",
                                    )
                                ],
                            ).model_dump(mode="json"),
                            search_text=synd_a_quote,
                        )
                    ),
                    CreateRevisionOp(
                        revision=CanonicalRevision(
                            object_id="evi-skhynix-q1-26",
                            revision=1,
                            kind=ObjectKind.EVIDENCE,
                            topic_id=cfg.topic_id,
                            validity=ValidityStatus.ACTIVE,
                            confidence=ConfidenceLevel.HIGH,
                            payload=EvidencePayload(
                                snapshot_id=snap_synd_a,
                                locator="p.1",
                                extracted_text=synd_a_quote,
                                numeric_facts=[
                                    NumericFact(
                                        raw_text="SK hynix: HBM3E Wafer Capacity 105000",
                                        value="105000",
                                        unit="WSPM",
                                        period="2026Q1",
                                    )
                                ],
                            ).model_dump(mode="json"),
                            search_text=synd_a_quote,
                        )
                    ),
                    CreateRevisionOp(
                        revision=CanonicalRevision(
                            object_id="evi-samsung-q1-26",
                            revision=1,
                            kind=ObjectKind.EVIDENCE,
                            topic_id=cfg.topic_id,
                            validity=ValidityStatus.ACTIVE,
                            confidence=ConfidenceLevel.HIGH,
                            payload=EvidencePayload(
                                snapshot_id=snap_synd_b,
                                locator="p.1",
                                extracted_text=synd_b_quote,
                                numeric_facts=[
                                    NumericFact(
                                        raw_text="Samsung: HBM3E Wafer Capacity 72000",
                                        value="72000",
                                        unit="WSPM",
                                        period="2026Q1",
                                    )
                                ],
                            ).model_dump(mode="json"),
                            search_text=synd_b_quote,
                        )
                    ),
                    CreateRevisionOp(
                        revision=CanonicalRevision(
                            object_id="evi-indep-pkg-q1",
                            revision=1,
                            kind=ObjectKind.EVIDENCE,
                            topic_id=cfg.topic_id,
                            validity=ValidityStatus.ACTIVE,
                            confidence=ConfidenceLevel.HIGH,
                            payload=EvidencePayload(
                                snapshot_id=snap_indep,
                                locator="p.1",
                                extracted_text=indep_quote,
                            ).model_dump(mode="json"),
                            search_text=indep_quote,
                        )
                    ),
                    CreateRevisionOp(
                        revision=CanonicalRevision(
                            object_id="clm-hbm-price-q1",
                            revision=1,
                            kind=ObjectKind.CLAIM,
                            topic_id=cfg.topic_id,
                            validity=ValidityStatus.ACTIVE,
                            confidence=ConfidenceLevel.HIGH,
                            payload=ClaimPayload(
                                claim_type=ClaimType.FACT,
                                subject="HBM3E Contract Pricing",
                                statement="HBM3E contract pricing increases 15% in Q1 2026 (corroborated by TrendForce and independent packaging equipment log).",
                                applicable_scope="general",
                            ).model_dump(mode="json"),
                            search_text="HBM3E contract pricing increases 15% in Q1 2026",
                        ),
                        links=[
                            CanonicalLink(
                                owner_id="clm-hbm-price-q1",
                                owner_revision=1,
                                target_id="evi-micron-q1-26",
                                target_revision=1,
                                relation=LinkRelation.SUPPORTS,
                                rationale="TrendForce survey origin",
                            ),
                            CanonicalLink(
                                owner_id="clm-hbm-price-q1",
                                owner_revision=1,
                                target_id="evi-indep-pkg-q1",
                                target_revision=1,
                                relation=LinkRelation.SUPPORTS,
                                rationale="Independent packaging equipment origin",
                            ),
                        ],
                    ),
                    CreateRevisionOp(
                        revision=CanonicalRevision(
                            object_id="clm-asic-shift",
                            revision=1,
                            kind=ObjectKind.CLAIM,
                            topic_id=cfg.topic_id,
                            validity=ValidityStatus.ACTIVE,
                            confidence=ConfidenceLevel.MEDIUM,
                            payload=ClaimPayload(
                                claim_type=ClaimType.FACT,
                                subject="Custom ASIC Substitution",
                                statement="Hyperscalers shift 20% of new AI racks to custom ASICs with lower commercial HBM intensity.",
                                applicable_scope="general",
                            ).model_dump(mode="json"),
                            search_text=indep_quote,
                        ),
                        links=[
                            CanonicalLink(
                                owner_id="clm-asic-shift",
                                owner_revision=1,
                                target_id="evi-indep-pkg-q1",
                                target_revision=1,
                                relation=LinkRelation.SUPPORTS,
                                rationale="Packaging equipment rack allocation log",
                            )
                        ],
                    ),
                    CreateRevisionOp(
                        revision=CanonicalRevision(
                            object_id="ths-hbm-bull",
                            revision=2,
                            kind=ObjectKind.THESIS,
                            topic_id=cfg.topic_id,
                            validity=ValidityStatus.ACTIVE,
                            confidence=ConfidenceLevel.MEDIUM,
                            payload=ThesisPayload(
                                statement="[BULL] AI training cluster ramp drives 12-high HBM3E supply shortage and 50%+ capacity expansion through CY2026.",
                                hypothesis="Bull Case: Sustained 12-high HBM3E shortage & ASP premium",
                                competing_hypotheses=["ths-hbm-base", "ths-hbm-bear"],
                                falsifiers=[
                                    "Major cloud OEM cancels or delays 12-high HBM3E allocation"
                                ],
                            ).model_dump(mode="json"),
                            search_text="Bull Case 12-high HBM3E supply shortage",
                        ),
                        links=[
                            CanonicalLink(
                                owner_id="ths-hbm-bull",
                                owner_revision=2,
                                target_id="clm-skhynix-q4",
                                target_revision=1,
                                relation=LinkRelation.SUPPORTS,
                                rationale="SK hynix 95,000 WSPM leadership",
                            ),
                            CanonicalLink(
                                owner_id="ths-hbm-bull",
                                owner_revision=2,
                                target_id="clm-micron-q4",
                                target_revision=1,
                                relation=LinkRelation.SUPPORTS,
                                rationale="Micron 45 kWSPM -> 54 kWSPM ramp",
                            ),
                            CanonicalLink(
                                owner_id="ths-hbm-bull",
                                owner_revision=2,
                                target_id="clm-hbm-price-q1",
                                target_revision=1,
                                relation=LinkRelation.SUPPORTS,
                                rationale="Corroborated +15% Q1 contract price increase",
                            ),
                            CanonicalLink(
                                owner_id="ths-hbm-bull",
                                owner_revision=2,
                                target_id="clm-asic-shift",
                                target_revision=1,
                                relation=LinkRelation.CONTRADICTS,
                                rationale="Custom ASIC shift dampens commercial HBM intensity",
                            ),
                        ],
                    ),
                    CreateRevisionOp(
                        revision=CanonicalRevision(
                            object_id="ths-hbm-base",
                            revision=2,
                            kind=ObjectKind.THESIS,
                            topic_id=cfg.topic_id,
                            validity=ValidityStatus.ACTIVE,
                            confidence=ConfidenceLevel.HIGH,
                            payload=ThesisPayload(
                                statement="[BASE] HBM3E industry wafer output expands steadily in balanced equilibrium with hyperscaler capex guidance.",
                                hypothesis="Base Case: Balanced HBM3E bit growth & stable vendor shares",
                                competing_hypotheses=["ths-hbm-bull", "ths-hbm-bear"],
                                falsifiers=[
                                    "Industry HBM3E ASP drops >15% QoQ across two consecutive quarters"
                                ],
                            ).model_dump(mode="json"),
                            search_text="Base Case balanced HBM3E bit growth",
                        ),
                        links=[
                            CanonicalLink(
                                owner_id="ths-hbm-base",
                                owner_revision=2,
                                target_id="clm-skhynix-q4",
                                target_revision=1,
                                relation=LinkRelation.SUPPORTS,
                                rationale="Steady SK hynix expansion",
                            ),
                            CanonicalLink(
                                owner_id="ths-hbm-base",
                                owner_revision=2,
                                target_id="clm-samsung-q4",
                                target_revision=1,
                                relation=LinkRelation.SUPPORTS,
                                rationale="Steady Samsung baseline",
                            ),
                            CanonicalLink(
                                owner_id="ths-hbm-base",
                                owner_revision=2,
                                target_id="clm-hbm-price-q1",
                                target_revision=1,
                                relation=LinkRelation.SUPPORTS,
                                rationale="Orderly Q1 pricing environment",
                            ),
                        ],
                    ),
                    CreateRevisionOp(
                        revision=CanonicalRevision(
                            object_id="ths-hbm-bear",
                            revision=2,
                            kind=ObjectKind.THESIS,
                            topic_id=cfg.topic_id,
                            validity=ValidityStatus.ACTIVE,
                            confidence=ConfidenceLevel.MEDIUM,
                            payload=ThesisPayload(
                                statement="[BEAR] Hyperscaler custom ASIC migration and 12-high thermal qualification delays trigger HBM3E order digestion.",
                                hypothesis="Bear Case: Custom ASIC substitution & 12-high allocation delays",
                                competing_hypotheses=["ths-hbm-bull", "ths-hbm-base"],
                                falsifiers=[
                                    "All top-3 cloud OEMs expand 12-high HBM3E orders by >25% QoQ"
                                ],
                            ).model_dump(mode="json"),
                            search_text="Bear Case custom ASIC substitution 12-high delays",
                        ),
                        links=[
                            CanonicalLink(
                                owner_id="ths-hbm-bear",
                                owner_revision=2,
                                target_id="clm-samsung-q4",
                                target_revision=1,
                                relation=LinkRelation.SUPPORTS,
                                rationale="12-high qualification delay risk",
                            ),
                            CanonicalLink(
                                owner_id="ths-hbm-bear",
                                owner_revision=2,
                                target_id="clm-asic-shift",
                                target_revision=1,
                                relation=LinkRelation.SUPPORTS,
                                rationale="20% rack shift to custom ASICs",
                            ),
                        ],
                    ),
                ],
            )
            auth.submit_diff(diff2, run_id=run_synd_id)
        state_ver = auth.get_current_state_version()
    finally:
        auth.close()

    bundle = build_workspace_visualization_bundle(ws)
    scen = bundle["competing_scenarios"]
    matrix = bundle["metric_matrix"]

    return {
        "step": "day2",
        "workspace_path": str(ws),
        "domain": "semiconductor",
        "state_version": state_ver,
        "live_search": live_search_summary,
        "qa_dif_02_verdict": qa_dif_02_verdict,
        "qa_dif_02_reason": qa_dif_02_reason,
        "qa_num_02_verdict": qa_num_02_verdict,
        "qa_num_02_reason": qa_num_02_reason,
        "redteam_run_id": run_rt_id,
        "wp3_failure_id": fa_rec.failure_id,
        "active_scenarios_count": int(scen["active_branch_count"]),
        "aligned_periods": list(matrix["periods"]),
    }


def run_showcase_day3(
    workspace_path: Path,
    *,
    live_search_query: str | None = None,
) -> dict[str, Any]:
    """Execute Day 3: Falsifier Confirmation, Targeted Bull Branch Retraction & Post-Publication Alert."""
    ws = Path(workspace_path).resolve()
    auth_check = StateAuthority(ws) if (ws / "state.sqlite3").is_file() else None
    has_day2 = False
    if auth_check is not None:
        try:
            has_day2 = any(
                r.object_id == "clm-hbm-price-q1" for r in auth_check.get_current_state()
            )
        finally:
            auth_check.close()
    if not has_day2:
        run_showcase_day2(ws)

    clock = SimulatedClock("2026-10-23T11:00:00Z")
    cfg = load_workspace_config(ws)
    is_fixture = cfg.mode == WorkspaceMode.FIXTURE

    live_search_summary: dict[str, Any] | None = None
    if live_search_query and live_search_query.strip():
        live_search_summary = quick_search_and_ingest(
            ws,
            live_search_query.strip(),
            max_results=2,
        ).model_dump(mode="json")

    inbox_dir = ws / "inbox"
    inbox_dir.mkdir(parents=True, exist_ok=True)

    cancel_quote = (
        "Major cloud OEM cancels or delays 12-high HBM3E allocation for Q1 2026 server racks "
        "due to thermal qualification redesign, cutting near-term 12-high pull-ins."
    )
    (inbox_dir / "day3_oem_allocation_cancellation.txt").write_text(
        cancel_quote + "\n", encoding="utf-8"
    )

    manifest_day3 = {
        "manifest_id": "man-showcase-day3",
        "sources": [
            {
                "path": "day3_oem_allocation_cancellation.txt",
                "source_type": "txt",
                "publisher": "Cloud Server OEM Supply Chain Alert",
                "canonical_locator": "https://oem-alert.example.com/2026q1-12high-delay",
                "identity_key": "oem-alert:12high-delay:2026-10-23",
                "published_at": "2026-10-23",
                "data_period": "2026Q1",
                "synthetic": True,
            }
        ],
    }
    m3_path = inbox_dir / "manifest_showcase_day3.json"
    m3_path.write_text(json.dumps(manifest_day3, indent=2), encoding="utf-8")
    ing3 = ingest_manifest(ws, m3_path, clock=clock)
    snap_cancel = ing3.items[0].snapshot_id or "snp-day3-cancel"

    retraction_reason = (
        "Falsifier triggered on Day 3: Major cloud OEM cancels or delays 12-high HBM3E "
        "allocation for Q1 2026 server racks (confirmed by evi-oem-cancel)."
    )

    auth = StateAuthority(ws, clock=clock)
    try:
        curr_objs = {r.object_id: r for r in auth.get_current_state()}
        bull_obj = curr_objs.get("ths-hbm-bull")
        if bull_obj is not None and bull_obj.validity == ValidityStatus.ACTIVE:
            base_ver = auth.get_current_state_version()
            bear_obj = curr_objs.get("ths-hbm-bear")
            bear_next_rev = (bear_obj.revision + 1) if bear_obj is not None else 3
            diff3 = StateDiff(
                diff_id=f"diff-showcase-day3-v{base_ver + 1}",
                topic_id=cfg.topic_id,
                base_state_version=base_ver,
                policy_version=cfg.policy_name,
                idempotency_key=f"idemp-showcase-day3-v{base_ver + 1}",
                simulated=is_fixture,
                reason="Day 3 falsifier confirmation: retract ths-hbm-bull while ths-hbm-base and ths-hbm-bear remain ACTIVE",
                operations=[
                    CreateRevisionOp(
                        revision=CanonicalRevision(
                            object_id="evi-oem-cancel",
                            revision=1,
                            kind=ObjectKind.EVIDENCE,
                            topic_id=cfg.topic_id,
                            validity=ValidityStatus.ACTIVE,
                            confidence=ConfidenceLevel.HIGH,
                            payload=EvidencePayload(
                                snapshot_id=snap_cancel,
                                locator="p.1",
                                extracted_text=cancel_quote,
                            ).model_dump(mode="json"),
                            search_text=cancel_quote,
                        )
                    ),
                    CreateRevisionOp(
                        revision=CanonicalRevision(
                            object_id="clm-oem-cancel",
                            revision=1,
                            kind=ObjectKind.CLAIM,
                            topic_id=cfg.topic_id,
                            validity=ValidityStatus.ACTIVE,
                            confidence=ConfidenceLevel.HIGH,
                            payload=ClaimPayload(
                                claim_type=ClaimType.FACT,
                                subject="Cloud OEM 12-High HBM3E Allocation",
                                statement=cancel_quote,
                                applicable_scope="general",
                            ).model_dump(mode="json"),
                            search_text=cancel_quote,
                        ),
                        links=[
                            CanonicalLink(
                                owner_id="clm-oem-cancel",
                                owner_revision=1,
                                target_id="evi-oem-cancel",
                                target_revision=1,
                                relation=LinkRelation.SUPPORTS,
                                rationale="Direct supply-chain cancellation disclosure",
                            )
                        ],
                    ),
                    RetractOp(
                        object_id="ths-hbm-bull",
                        target_revision=bull_obj.revision,
                        reason=retraction_reason,
                        justifying_evidence_id="evi-oem-cancel",
                    ),
                    CreateRevisionOp(
                        revision=CanonicalRevision(
                            object_id="ths-hbm-bear",
                            revision=bear_next_rev,
                            kind=ObjectKind.THESIS,
                            topic_id=cfg.topic_id,
                            validity=ValidityStatus.ACTIVE,
                            confidence=ConfidenceLevel.HIGH,
                            payload=ThesisPayload(
                                statement="[BEAR] Hyperscaler custom ASIC migration and 12-high thermal qualification delays trigger HBM3E order digestion.",
                                hypothesis="Bear Case: Custom ASIC substitution & 12-high allocation delays",
                                competing_hypotheses=["ths-hbm-bull", "ths-hbm-base"],
                                falsifiers=[
                                    "All top-3 cloud OEMs expand 12-high HBM3E orders by >25% QoQ"
                                ],
                            ).model_dump(mode="json"),
                            search_text="Bear Case custom ASIC substitution 12-high delays",
                        ),
                        links=[
                            CanonicalLink(
                                owner_id="ths-hbm-bear",
                                owner_revision=bear_next_rev,
                                target_id="clm-samsung-q4",
                                target_revision=1,
                                relation=LinkRelation.SUPPORTS,
                                rationale="12-high qualification delay risk",
                            ),
                            CanonicalLink(
                                owner_id="ths-hbm-bear",
                                owner_revision=bear_next_rev,
                                target_id="clm-asic-shift",
                                target_revision=1,
                                relation=LinkRelation.SUPPORTS,
                                rationale="20% rack shift to custom ASICs",
                            ),
                            CanonicalLink(
                                owner_id="ths-hbm-bear",
                                owner_revision=bear_next_rev,
                                target_id="clm-oem-cancel",
                                target_revision=1,
                                relation=LinkRelation.SUPPORTS,
                                rationale="Confirmed cloud OEM 12-high allocation delay",
                            ),
                        ],
                    ),
                ],
            )
            auth.submit_diff(diff3, run_id="run-showcase-day3")
        state_ver = auth.get_current_state_version()
    finally:
        auth.close()

    bundle = build_workspace_visualization_bundle(ws)
    scen = bundle["competing_scenarios"]
    active_branches = [
        b["object_id"] for b in scen["branches"] if b["validity"] == ValidityStatus.ACTIVE.value
    ]
    report_builds = bundle["report_builds"]
    alert_builds = [r for r in report_builds if r["has_correction_alert"]]

    return {
        "step": "day3",
        "workspace_path": str(ws),
        "domain": "semiconductor",
        "state_version": state_ver,
        "live_search": live_search_summary,
        "retracted_branch": "ths-hbm-bull",
        "retraction_reason": retraction_reason,
        "active_branches": active_branches,
        "has_correction_alert": len(alert_builds) > 0,
        "post_publication_alert_count": len(alert_builds),
    }


def run_showcase_patent_dd(workspace_path: Path) -> dict[str, Any]:
    """Execute the Patent Invalidity & Tech Due Diligence (patent-tech-dd) Micro-Showcase."""
    ws = Path(workspace_path).resolve()
    clock = SimulatedClock("2026-10-21T14:00:00Z")
    _ensure_workspace_initialized(
        ws,
        domain="patent-tech-dd",
        topic_id="patent-optical-interconnect-dd",
        clock=clock,
    )
    cfg = load_workspace_config(ws)
    is_fixture = cfg.mode == WorkspaceMode.FIXTURE

    inbox_dir = ws / "inbox"
    inbox_dir.mkdir(parents=True, exist_ok=True)

    target_pat_quote = (
        "US-11800001-B2 (Priority Date: 2024-06-01) Independent Claim 1: "
        "A co-packaged optical waveguide array having a waveguide core pitch of 1.5 um (1500 nm) "
        "and optical coupling loss of 0.8 dB."
    )
    (inbox_dir / "patent_target_us11800001b2.txt").write_text(
        target_pat_quote + "\n", encoding="utf-8"
    )

    prior_art_a_quote = (
        "Prior Art A (US-2023099999-A1, Published 2023-11-20) discloses a silicon photonics "
        "waveguide array with a core pitch of 1.5 um (1500 nm) on an organic interposer."
    )
    (inbox_dir / "patent_prior_art_a_2023.txt").write_text(
        prior_art_a_quote + "\n", encoding="utf-8"
    )

    post_filing_b_quote = (
        "Post-Filing Paper B (IEEE-JLT-2025-01, Published 2025-01-15) demonstrates a co-packaged "
        "optical interconnect with 1.5 um waveguide pitch and 0.6 dB coupling loss."
    )
    (inbox_dir / "patent_post_filing_b_2025.txt").write_text(
        post_filing_b_quote + "\n", encoding="utf-8"
    )

    manifest_pat = {
        "manifest_id": "man-showcase-patent-dd",
        "sources": [
            {
                "path": "patent_target_us11800001b2.txt",
                "source_type": "txt",
                "publisher": "USPTO Patent Grant Register",
                "canonical_locator": "https://patents.example.com/US-11800001-B2",
                "identity_key": "uspto:US-11800001-B2:2024-06-01",
                "published_at": "2024-06-01",
                "data_period": "2024",
                "synthetic": True,
            },
            {
                "path": "patent_prior_art_a_2023.txt",
                "source_type": "txt",
                "publisher": "USPTO Pre-Grant Publication",
                "canonical_locator": "https://patents.example.com/US-2023099999-A1",
                "identity_key": "uspto:US-2023099999-A1:2023-11-20",
                "published_at": "2023-11-20",
                "data_period": "2023",
                "synthetic": True,
            },
            {
                "path": "patent_post_filing_b_2025.txt",
                "source_type": "txt",
                "publisher": "IEEE Journal of Lightwave Technology",
                "canonical_locator": "https://ieee.example.com/jlt-2025-01-optical",
                "identity_key": "ieee:jlt-2025-01:2025-01-15",
                "published_at": "2025-01-15",
                "data_period": "2025",
                "synthetic": True,
            },
        ],
    }
    m_pat_path = inbox_dir / "manifest_showcase_patent.json"
    m_pat_path.write_text(json.dumps(manifest_pat, indent=2), encoding="utf-8")
    ing_pat = ingest_manifest(ws, m_pat_path, clock=clock)
    snap_target = ing_pat.items[0].snapshot_id or "snp-pat-target"
    snap_prior_a = ing_pat.items[1].snapshot_id or "snp-pat-prior-a"
    snap_post_b = ing_pat.items[2].snapshot_id or "snp-pat-post-b"

    src_target, hash_target = _lookup_snapshot_meta(ws, snap_target)
    src_prior_a, hash_prior_a = _lookup_snapshot_meta(ws, snap_prior_a)
    src_post_b, hash_post_b = _lookup_snapshot_meta(ws, snap_post_b)

    runner = ControlledRunner(ws, clock=clock)
    try:
        # 1. Red-Team Invalidity Claim citing Post-Filing Paper B (2025-01-15 > 2024-06-01) -> QA-SRC-08 FAIL
        run_rt_id, contract_rt, _ = _create_or_load_run(
            runner,
            question="Evaluate section 102 novelty anticipation of US-11800001-B2 (priority 2024-06-01) using IEEE-JLT-2025-01",
            question_type=QuestionType.FACTUAL,
            run_id="run-patent-redteam-src08",
        )
        pkg_rt = ResultPackage(
            run_id=run_rt_id,
            contract_id=contract_rt.contract_id,
            contract_hash=contract_rt.compute_hash(),
            executor_id="patent-redteam-executor",
            completeness=Completeness.COMPLETE,
            simulated=is_fixture,
            requirement_manifest=dict.fromkeys(contract_rt.requirement_ids, "MET"),
            proposed_claims=[
                ProposedClaim(
                    claim_id="clm-invalidity-postfiling-b",
                    title="Prior Art Invalidity under 35 U.S.C. 102",
                    statement="Prior art reference IEEE-JLT-2025-01 anticipates Claim 1 of US-11800001-B2 under section 102.",
                    claim_type=ClaimType.FACT,
                    confidence=ConfidenceLevel.MEDIUM,
                    valid_from="2024-06-01",
                    citations=[
                        Citation(
                            source_id=src_post_b,
                            snapshot_id=snap_post_b,
                            locator="col.2",
                            text_hash=hash_post_b,
                            quote=post_filing_b_quote,
                        )
                    ],
                )
            ],
        )
        runner.execute_run(run_rt_id, result_package=pkg_rt)

        # 2. Valid Claim Chart (Prior Art A 2023-11-20 <= 2024-06-01 + 1.5 um == 1500 nm conversion) -> PASS
        run_val_id, contract_val, val_existed = _create_or_load_run(
            runner,
            question="Build valid Claim 1 element chart for US-11800001-B2 against Prior Art A (2023-11-20)",
            question_type=QuestionType.FACTUAL,
            run_id="run-patent-valid-claimchart",
        )
        pkg_val = ResultPackage(
            run_id=run_val_id,
            contract_id=contract_val.contract_id,
            contract_hash=contract_val.compute_hash(),
            executor_id="patent-valid-executor",
            completeness=Completeness.COMPLETE,
            simulated=is_fixture,
            requirement_manifest=dict.fromkeys(contract_val.requirement_ids, "MET"),
            proposed_claims=[
                ProposedClaim(
                    claim_id="clm-prior-art-a-pitch",
                    title="Prior Art A Waveguide Pitch Mapping (1.5 um = 1500 nm)",
                    statement="Prior Art A (published 2023-11-20, before 2024-06-01 priority date) discloses a 1500 nm (1.5 um) waveguide core pitch.",
                    claim_type=ClaimType.FACT,
                    confidence=ConfidenceLevel.HIGH,
                    valid_from="2024-06-01",
                    numeric_facts=[
                        NumericFact(
                            raw_text="Prior-Art-A: Waveguide Core Pitch 1500",
                            value="1500",
                            unit="nm",
                            period="2023",
                        )
                    ],
                    citations=[
                        Citation(
                            source_id=src_prior_a,
                            snapshot_id=snap_prior_a,
                            locator="col.4",
                            text_hash=hash_prior_a,
                            quote=prior_art_a_quote,
                            reported_origin="uspto_prior_art_a",
                            numeric_fact=NumericFact(
                                raw_text="1.5 um",
                                value="1.5",
                                unit="um",
                                period="2023",
                            ),
                        ),
                        Citation(
                            source_id=src_target,
                            snapshot_id=snap_target,
                            locator="claim.1",
                            text_hash=hash_target,
                            quote=target_pat_quote,
                            reported_origin="uspto_target_patent",
                        ),
                    ],
                )
            ],
        )
        qa_eng_val = QAEngine(ws, clock=clock)
        try:
            rep_rt_check = qa_eng_val.evaluate(contract_rt, pkg_rt, persist=False)
            rep_val = qa_eng_val.evaluate(contract_val, pkg_val, persist=not val_existed)
        finally:
            qa_eng_val.close()
        runner._update_run_state(
            run_id=run_val_id,
            lifecycle="FINISHED",
            stage="COMMIT",
            resolution="COMMITTED",
            commit_disposition="committed",
            checkpoint_version=1,
        )
    finally:
        runner.close()

    src08_checks = [c for c in rep_rt_check.checks if c.rule_id == "QA-SRC-08"]
    qa_src_08_verdict = src08_checks[0].verdict.value if src08_checks else "FAIL"
    qa_src_08_reason = src08_checks[0].reason if src08_checks else ""

    num01_checks = [c for c in rep_val.checks if c.rule_id == "QA-NUM-01"]
    qa_num_01_verdict = num01_checks[0].verdict.value if num01_checks else "PASS"

    qa_rt_rec_id = _latest_qa_record_id(ws, run_rt_id)
    fa_ledger = FailureAttributionLedger(ws, clock=clock)
    try:
        fa_ledger.record(
            FailureAttributionRequest(
                failure_id="fail-patent-qa-src-08",
                run_id=run_rt_id,
                event_kind=FailureEventKind.FAILURE,
                occurred_at=datetime(2026, 10, 21, 14, 10, tzinfo=UTC),
                contract_id=contract_rt.contract_id,
                contract_version=contract_rt.version,
                policy_id=cfg.policy_name,
                policy_version="1.0",
                attempt_count=1,
                primary_cause=FailureCause(
                    category=FailureCauseCategory.QA,
                    rationale=(
                        "QA-SRC-08 blocked post-filing reference IEEE-JLT-2025-01 "
                        "(published 2025-01-15 > priority cutoff 2024-06-01)."
                    ),
                    evidence_record_ids=[qa_rt_rec_id],
                ),
                next_step="Exclude post-filing paper from § 102 novelty chart; rely on pre-filing Prior Art A.",
            )
        )
    finally:
        fa_ledger.close()

    auth = StateAuthority(ws, clock=clock)
    try:
        curr_objs = {r.object_id: r for r in auth.get_current_state()}
        if "ths-patent-bull" not in curr_objs:
            base_ver = auth.get_current_state_version()
            diff_pat = StateDiff(
                diff_id=f"diff-patent-dd-v{base_ver + 1}",
                topic_id=cfg.topic_id,
                base_state_version=base_ver,
                policy_version=cfg.policy_name,
                idempotency_key=f"idemp-patent-dd-v{base_ver + 1}",
                qa_record_digest=rep_val.qa_digest,
                simulated=is_fixture,
                reason="Commit verified US-11800001-B2 claim chart and Bull/Base/Bear FTO scenarios",
                operations=[
                    CreateRevisionOp(
                        revision=CanonicalRevision(
                            object_id="evi-target-claim1",
                            revision=1,
                            kind=ObjectKind.EVIDENCE,
                            topic_id=cfg.topic_id,
                            validity=ValidityStatus.ACTIVE,
                            confidence=ConfidenceLevel.HIGH,
                            payload=EvidencePayload(
                                snapshot_id=snap_target,
                                locator="claim.1",
                                extracted_text=target_pat_quote,
                                numeric_facts=[
                                    NumericFact(
                                        raw_text="US-11800001-B2: Waveguide Pitch 1500",
                                        value="1500",
                                        unit="nm",
                                        period="2024",
                                        basis="conversion: 1.5 um = 1500 nm",
                                    )
                                ],
                            ).model_dump(mode="json"),
                            search_text=target_pat_quote,
                        )
                    ),
                    CreateRevisionOp(
                        revision=CanonicalRevision(
                            object_id="evi-prior-art-a",
                            revision=1,
                            kind=ObjectKind.EVIDENCE,
                            topic_id=cfg.topic_id,
                            validity=ValidityStatus.ACTIVE,
                            confidence=ConfidenceLevel.HIGH,
                            payload=EvidencePayload(
                                snapshot_id=snap_prior_a,
                                locator="col.4",
                                extracted_text=prior_art_a_quote,
                                numeric_facts=[
                                    NumericFact(
                                        raw_text="Prior-Art-A: Waveguide Pitch 1500",
                                        value="1500",
                                        unit="nm",
                                        period="2023",
                                        basis="conversion: 1.5 um = 1500 nm",
                                    )
                                ],
                            ).model_dump(mode="json"),
                            search_text=prior_art_a_quote,
                        )
                    ),
                    CreateRevisionOp(
                        revision=CanonicalRevision(
                            object_id="clm-prior-art-a-pitch",
                            revision=1,
                            kind=ObjectKind.CLAIM,
                            topic_id=cfg.topic_id,
                            validity=ValidityStatus.ACTIVE,
                            confidence=ConfidenceLevel.HIGH,
                            payload=ClaimPayload(
                                claim_type=ClaimType.FACT,
                                subject="Prior-Art-A",
                                statement="Prior Art A (2023-11-20 <= 2024-06-01 priority cutoff) discloses a 1500 nm (1.5 um) waveguide pitch.",
                                applicable_scope="general",
                            ).model_dump(mode="json"),
                            search_text=prior_art_a_quote,
                        ),
                        links=[
                            CanonicalLink(
                                owner_id="clm-prior-art-a-pitch",
                                owner_revision=1,
                                target_id="evi-prior-art-a",
                                target_revision=1,
                                relation=LinkRelation.SUPPORTS,
                                rationale="Pre-filing disclosure verified",
                            )
                        ],
                    ),
                    CreateRevisionOp(
                        revision=CanonicalRevision(
                            object_id="ths-patent-bull",
                            revision=1,
                            kind=ObjectKind.THESIS,
                            topic_id=cfg.topic_id,
                            validity=ValidityStatus.ACTIVE,
                            confidence=ConfidenceLevel.MEDIUM,
                            payload=ThesisPayload(
                                statement="[BULL] Claim 1 survives § 102 novelty challenge because Prior Art A lacks the <0.8 dB coupling loss limitation.",
                                hypothesis="Bull Case (Patentee Validity): Distinguishing coupling-loss feature upholds validity",
                                competing_hypotheses=["ths-patent-base", "ths-patent-bear"],
                                falsifiers=[
                                    "Pre-2024-06-01 reference discloses both 1500 nm pitch and <0.8 dB coupling loss"
                                ],
                            ).model_dump(mode="json"),
                            search_text="Bull Case Claim 1 survives novelty challenge",
                        ),
                        links=[
                            CanonicalLink(
                                owner_id="ths-patent-bull",
                                owner_revision=1,
                                target_id="evi-target-claim1",
                                target_revision=1,
                                relation=LinkRelation.SUPPORTS,
                                rationale="0.8 dB coupling loss limitation in Claim 1",
                            )
                        ],
                    ),
                    CreateRevisionOp(
                        revision=CanonicalRevision(
                            object_id="ths-patent-base",
                            revision=1,
                            kind=ObjectKind.THESIS,
                            topic_id=cfg.topic_id,
                            validity=ValidityStatus.ACTIVE,
                            confidence=ConfidenceLevel.HIGH,
                            payload=ThesisPayload(
                                statement="[BASE] Claim 1 requires narrowing amendment in IPR to add silicon-nitride cladding to overcome § 103 obviousness over Prior Art A.",
                                hypothesis="Base Case (Narrowed Claim Scope / FTO Safe Harbor)",
                                competing_hypotheses=["ths-patent-bull", "ths-patent-bear"],
                                falsifiers=[
                                    "PTAB rejects claim amendment under § 112 written description"
                                ],
                            ).model_dump(mode="json"),
                            search_text="Base Case narrowing amendment in IPR",
                        ),
                        links=[
                            CanonicalLink(
                                owner_id="ths-patent-base",
                                owner_revision=1,
                                target_id="clm-prior-art-a-pitch",
                                target_revision=1,
                                relation=LinkRelation.SUPPORTS,
                                rationale="Prior Art A anticipates 1500 nm pitch element",
                            )
                        ],
                    ),
                    CreateRevisionOp(
                        revision=CanonicalRevision(
                            object_id="ths-patent-bear",
                            revision=1,
                            kind=ObjectKind.THESIS,
                            topic_id=cfg.topic_id,
                            validity=ValidityStatus.ACTIVE,
                            confidence=ConfidenceLevel.MEDIUM,
                            payload=ThesisPayload(
                                statement="[BEAR] Independent Claim 1 is invalidated as obvious under § 103 combining Prior Art A (1500 nm pitch) with standard adiabatic tapers.",
                                hypothesis="Bear Case (Invalidation): Claim 1 rendered obvious under 35 U.S.C. 103",
                                competing_hypotheses=["ths-patent-bull", "ths-patent-base"],
                                falsifiers=[
                                    "Secondary considerations of unexpected <0.8 dB coupling efficiency established"
                                ],
                            ).model_dump(mode="json"),
                            search_text="Bear Case Claim 1 invalidated under 103",
                        ),
                        links=[
                            CanonicalLink(
                                owner_id="ths-patent-bear",
                                owner_revision=1,
                                target_id="clm-prior-art-a-pitch",
                                target_revision=1,
                                relation=LinkRelation.SUPPORTS,
                                rationale="1.5 um = 1500 nm pitch taught by Prior Art A",
                            )
                        ],
                    ),
                ],
            )
            auth.submit_diff(diff_pat, run_id=run_val_id)
        state_ver = auth.get_current_state_version()
    finally:
        auth.close()

    bundle = build_workspace_visualization_bundle(ws)
    scen = bundle["competing_scenarios"]

    return {
        "step": "patent",
        "workspace_path": str(ws),
        "domain": "patent-tech-dd",
        "state_version": state_ver,
        "qa_src_08_verdict": qa_src_08_verdict,
        "qa_src_08_reason": qa_src_08_reason,
        "qa_num_01_verdict": qa_num_01_verdict,
        "active_scenarios_count": int(scen["active_branch_count"]),
    }


def run_showcase_failure_rca(workspace_path: Path) -> dict[str, Any]:
    """Execute the Hardware Failure Root-Cause Analysis (failure-rca-qa) Micro-Showcase."""
    ws = Path(workspace_path).resolve()
    clock = SimulatedClock("2026-10-21T16:00:00Z")
    _ensure_workspace_initialized(
        ws,
        domain="failure-rca-qa",
        topic_id="hardware-audio-transducer-rca",
        clock=clock,
    )
    cfg = load_workspace_config(ws)
    is_fixture = cfg.mode == WorkspaceMode.FIXTURE

    inbox_dir = ws / "inbox"
    inbox_dir.mkdir(parents=True, exist_ok=True)

    fa_bench_quote = (
        "Lot #FA-2026-09 acoustic bench log: MEMS speaker module exhibits acoustic THD defect rate "
        "of 1500 dppm (0.15 %) and voice-coil impedance drift of 32.4 ohm after 48h burn-in."
    )
    (inbox_dir / "fa_lot_2026_09_bench_log.txt").write_text(fa_bench_quote + "\n", encoding="utf-8")

    fa_8d_quote = (
        "8D D4 Control Experiment on Lot #FA-2026-10: Membrane fatigue hypothesis cannot reproduce "
        "THD spike under 85C/85%RH thermal-humidity cycling (defect rate 120 dppm). "
        "Cross-section X-ray confirms voice-coil solder joint delamination as the true root cause."
    )
    (inbox_dir / "fa_8d_control_experiment.txt").write_text(fa_8d_quote + "\n", encoding="utf-8")

    manifest_fa = {
        "manifest_id": "man-showcase-failure-rca",
        "sources": [
            {
                "path": "fa_lot_2026_09_bench_log.txt",
                "source_type": "txt",
                "publisher": "Acoustic FA Lab Bench Log",
                "canonical_locator": "https://fa-lab.example.com/lot-fa-2026-09",
                "identity_key": "fa-lab:lot-2026-09:2026-10-10",
                "published_at": "2026-10-10",
                "data_period": "2026Q3",
                "synthetic": True,
            },
            {
                "path": "fa_8d_control_experiment.txt",
                "source_type": "txt",
                "publisher": "Reliability 8D Engineering Report",
                "canonical_locator": "https://fa-lab.example.com/8d-d4-control-2026-10",
                "identity_key": "fa-lab:8d-d4-2026-10:2026-10-12",
                "published_at": "2026-10-12",
                "data_period": "2026Q4",
                "synthetic": True,
            },
        ],
    }
    m_fa_path = inbox_dir / "manifest_showcase_fa.json"
    m_fa_path.write_text(json.dumps(manifest_fa, indent=2), encoding="utf-8")
    ing_fa = ingest_manifest(ws, m_fa_path, clock=clock)
    snap_bench = ing_fa.items[0].snapshot_id or "snp-fa-bench"
    snap_8d = ing_fa.items[1].snapshot_id or "snp-fa-8d"

    src_bench, hash_bench = _lookup_snapshot_meta(ws, snap_bench)
    src_8d, hash_8d = _lookup_snapshot_meta(ws, snap_8d)

    runner = ControlledRunner(ws, clock=clock)
    try:
        run_fa_id, contract_fa, fa_existed = _create_or_load_run(
            runner,
            question="Verify Lot #FA-2026-09 THD defect rate (1500 dppm = 0.15%) and 8D root-cause isolation",
            question_type=QuestionType.FACTUAL,
            run_id="run-fa-dppm-conversion",
        )
        pkg_fa = ResultPackage(
            run_id=run_fa_id,
            contract_id=contract_fa.contract_id,
            contract_hash=contract_fa.compute_hash(),
            executor_id="fa-rca-executor",
            completeness=Completeness.COMPLETE,
            simulated=is_fixture,
            requirement_manifest=dict.fromkeys(contract_fa.requirement_ids, "MET"),
            proposed_claims=[
                ProposedClaim(
                    claim_id="clm-fa-thd-defect-rate",
                    title="Lot #FA-2026-09 THD Defect Rate (1500 dppm = 0.15%)",
                    statement="Lot #FA-2026-09 MEMS speaker module exhibited a 0.15 % (1500 dppm) THD defect rate and 32.4 ohm impedance drift.",
                    claim_type=ClaimType.FACT,
                    confidence=ConfidenceLevel.HIGH,
                    numeric_facts=[
                        NumericFact(
                            raw_text="MEMS-Speaker: THD Defect Rate 0.15%",
                            value="0.15",
                            unit="%",
                            period="2026Q3",
                        )
                    ],
                    citations=[
                        Citation(
                            source_id=src_bench,
                            snapshot_id=snap_bench,
                            locator="bench.log.1",
                            text_hash=hash_bench,
                            quote=fa_bench_quote,
                            reported_origin="acoustic_fa_bench",
                            numeric_fact=NumericFact(
                                raw_text="1500 dppm",
                                value="1500",
                                unit="dppm",
                                period="2026Q3",
                            ),
                        ),
                        Citation(
                            source_id=src_8d,
                            snapshot_id=snap_8d,
                            locator="8d.d4",
                            text_hash=hash_8d,
                            quote=fa_8d_quote,
                            reported_origin="reliability_8d_report",
                        ),
                    ],
                )
            ],
        )
        qa_eng_fa = QAEngine(ws, clock=clock)
        try:
            rep_fa = qa_eng_fa.evaluate(contract_fa, pkg_fa, persist=not fa_existed)
        finally:
            qa_eng_fa.close()
        runner._update_run_state(
            run_id=run_fa_id,
            lifecycle="FINISHED",
            stage="COMMIT",
            resolution="COMMITTED",
            commit_disposition="committed",
            checkpoint_version=2,
        )
    finally:
        runner.close()

    num01_checks = [c for c in rep_fa.checks if c.rule_id == "QA-NUM-01"]
    qa_num_01_verdict = num01_checks[0].verdict.value if num01_checks else "PASS"

    auth = StateAuthority(ws, clock=clock)
    try:
        curr_objs = {r.object_id: r for r in auth.get_current_state()}
        if "rc-membrane-fatigue" not in curr_objs:
            base_ver = auth.get_current_state_version()
            diff_fa1 = StateDiff(
                diff_id=f"diff-fa-v{base_ver + 1}",
                topic_id=cfg.topic_id,
                base_state_version=base_ver,
                policy_version=cfg.policy_name,
                idempotency_key=f"idemp-fa-v{base_ver + 1}",
                qa_record_digest=rep_fa.qa_digest,
                simulated=is_fixture,
                reason="Establish Lot #FA-2026-09 bench evidence and competing root-cause hypotheses",
                operations=[
                    CreateRevisionOp(
                        revision=CanonicalRevision(
                            object_id="evi-fa-bench-q3",
                            revision=1,
                            kind=ObjectKind.EVIDENCE,
                            topic_id=cfg.topic_id,
                            validity=ValidityStatus.ACTIVE,
                            confidence=ConfidenceLevel.HIGH,
                            payload=EvidencePayload(
                                snapshot_id=snap_bench,
                                locator="bench.log.1",
                                extracted_text=fa_bench_quote,
                                numeric_facts=[
                                    NumericFact(
                                        raw_text="MEMS-Speaker: THD Defect Rate 1500",
                                        value="1500",
                                        unit="dppm",
                                        period="2026Q3",
                                        basis="conversion: 1500 dppm = 0.15 %",
                                    ),
                                    NumericFact(
                                        raw_text="MEMS-Speaker: Voice-Coil Impedance 32.4",
                                        value="32.4",
                                        unit="ohm",
                                        period="2026Q3",
                                    ),
                                ],
                            ).model_dump(mode="json"),
                            search_text=fa_bench_quote,
                        )
                    ),
                    CreateRevisionOp(
                        revision=CanonicalRevision(
                            object_id="clm-fa-thd-defect-rate",
                            revision=1,
                            kind=ObjectKind.CLAIM,
                            topic_id=cfg.topic_id,
                            validity=ValidityStatus.ACTIVE,
                            confidence=ConfidenceLevel.HIGH,
                            payload=ClaimPayload(
                                claim_type=ClaimType.FACT,
                                subject="MEMS-Speaker",
                                statement="Lot #FA-2026-09 exhibited 1500 dppm (0.15 %) THD defect rate and 32.4 ohm impedance drift.",
                                applicable_scope="general",
                            ).model_dump(mode="json"),
                            search_text=fa_bench_quote,
                        ),
                        links=[
                            CanonicalLink(
                                owner_id="clm-fa-thd-defect-rate",
                                owner_revision=1,
                                target_id="evi-fa-bench-q3",
                                target_revision=1,
                                relation=LinkRelation.SUPPORTS,
                                rationale="48h burn-in acoustic bench measurement",
                            )
                        ],
                    ),
                    CreateRevisionOp(
                        revision=CanonicalRevision(
                            object_id="rc-membrane-fatigue",
                            revision=1,
                            kind=ObjectKind.THESIS,
                            topic_id=cfg.topic_id,
                            validity=ValidityStatus.ACTIVE,
                            confidence=ConfidenceLevel.MEDIUM,
                            payload=ThesisPayload(
                                statement="[BULL] Candidate Root Cause A: Diaphragm membrane fatigue under thermal stress drives the 1500 dppm THD spike.",
                                hypothesis="Root Cause A: Diaphragm Membrane Mechanical Fatigue",
                                competing_hypotheses=["rc-solder-delamination"],
                                falsifiers=[
                                    "8D D4 thermal-humidity control group cannot reproduce THD spike"
                                ],
                            ).model_dump(mode="json"),
                            search_text="Candidate Root Cause A membrane fatigue",
                        ),
                        links=[
                            CanonicalLink(
                                owner_id="rc-membrane-fatigue",
                                owner_revision=1,
                                target_id="clm-fa-thd-defect-rate",
                                target_revision=1,
                                relation=LinkRelation.SUPPORTS,
                                rationale="Initial acoustic THD symptom correlation",
                            )
                        ],
                    ),
                    CreateRevisionOp(
                        revision=CanonicalRevision(
                            object_id="rc-solder-delamination",
                            revision=1,
                            kind=ObjectKind.THESIS,
                            topic_id=cfg.topic_id,
                            validity=ValidityStatus.ACTIVE,
                            confidence=ConfidenceLevel.MEDIUM,
                            payload=ThesisPayload(
                                statement="[BASE] Candidate Root Cause B: Reflow peak temperature drift causes voice-coil pad solder delamination and 32.4 ohm impedance spike.",
                                hypothesis="Root Cause B: Voice-Coil Solder Joint Delamination",
                                competing_hypotheses=["rc-membrane-fatigue"],
                                falsifiers=[
                                    "Cross-section X-ray/SEM shows intact intermetallic bonding across failed units"
                                ],
                            ).model_dump(mode="json"),
                            search_text="Candidate Root Cause B voice-coil solder joint delamination",
                        ),
                        links=[
                            CanonicalLink(
                                owner_id="rc-solder-delamination",
                                owner_revision=1,
                                target_id="clm-fa-thd-defect-rate",
                                target_revision=1,
                                relation=LinkRelation.SUPPORTS,
                                rationale="32.4 ohm impedance drift points to interconnect resistance",
                            )
                        ],
                    ),
                ],
            )
            auth.submit_diff(diff_fa1, run_id=run_fa_id)

            # State v2: 8D D4 control experiment fails to reproduce membrane fatigue -> retract rc-membrane-fatigue & confirm rc-solder-delamination
            base_ver2 = auth.get_current_state_version()
            diff_fa2 = StateDiff(
                diff_id=f"diff-fa-v{base_ver2 + 1}",
                topic_id=cfg.topic_id,
                base_state_version=base_ver2,
                policy_version=cfg.policy_name,
                idempotency_key=f"idemp-fa-v{base_ver2 + 1}",
                simulated=is_fixture,
                reason="8D D4 control experiment cannot reproduce membrane fatigue; X-ray confirms solder delamination",
                operations=[
                    CreateRevisionOp(
                        revision=CanonicalRevision(
                            object_id="evi-fa-8d-q4",
                            revision=1,
                            kind=ObjectKind.EVIDENCE,
                            topic_id=cfg.topic_id,
                            validity=ValidityStatus.ACTIVE,
                            confidence=ConfidenceLevel.HIGH,
                            payload=EvidencePayload(
                                snapshot_id=snap_8d,
                                locator="8d.d4",
                                extracted_text=fa_8d_quote,
                                numeric_facts=[
                                    NumericFact(
                                        raw_text="MEMS-Speaker: THD Defect Rate 120",
                                        value="120",
                                        unit="dppm",
                                        period="2026Q4",
                                    )
                                ],
                            ).model_dump(mode="json"),
                            search_text=fa_8d_quote,
                        )
                    ),
                    CreateRevisionOp(
                        revision=CanonicalRevision(
                            object_id="clm-fa-8d-xray",
                            revision=1,
                            kind=ObjectKind.CLAIM,
                            topic_id=cfg.topic_id,
                            validity=ValidityStatus.ACTIVE,
                            confidence=ConfidenceLevel.HIGH,
                            payload=ClaimPayload(
                                claim_type=ClaimType.FACT,
                                subject="MEMS-Speaker",
                                statement=fa_8d_quote,
                                applicable_scope="general",
                            ).model_dump(mode="json"),
                            search_text=fa_8d_quote,
                        ),
                        links=[
                            CanonicalLink(
                                owner_id="clm-fa-8d-xray",
                                owner_revision=1,
                                target_id="evi-fa-8d-q4",
                                target_revision=1,
                                relation=LinkRelation.SUPPORTS,
                                rationale="8D D4 thermal-humidity control & X-ray cross-section",
                            )
                        ],
                    ),
                    RetractOp(
                        object_id="rc-membrane-fatigue",
                        target_revision=1,
                        reason="8D D4 control experiment cannot reproduce THD spike under 85C/85%RH cycling; falsifier triggered.",
                        justifying_evidence_id="evi-fa-8d-q4",
                    ),
                    CreateRevisionOp(
                        revision=CanonicalRevision(
                            object_id="rc-solder-delamination",
                            revision=2,
                            kind=ObjectKind.THESIS,
                            topic_id=cfg.topic_id,
                            validity=ValidityStatus.ACTIVE,
                            confidence=ConfidenceLevel.HIGH,
                            payload=ThesisPayload(
                                statement="[BASE] Confirmed Root Cause B: Cross-section X-ray confirms voice-coil solder joint delamination; CAPA reflow profile reduces defect rate from 1500 dppm to 120 dppm (-92%).",
                                hypothesis="Root Cause B: Voice-Coil Solder Joint Delamination (Confirmed)",
                                competing_hypotheses=["rc-membrane-fatigue"],
                                falsifiers=[
                                    "Cross-section X-ray/SEM shows intact intermetallic bonding across failed units"
                                ],
                            ).model_dump(mode="json"),
                            search_text="Confirmed Root Cause B voice-coil solder joint delamination",
                        ),
                        links=[
                            CanonicalLink(
                                owner_id="rc-solder-delamination",
                                owner_revision=2,
                                target_id="clm-fa-thd-defect-rate",
                                target_revision=1,
                                relation=LinkRelation.SUPPORTS,
                                rationale="Initial 32.4 ohm impedance drift",
                            ),
                            CanonicalLink(
                                owner_id="rc-solder-delamination",
                                owner_revision=2,
                                target_id="clm-fa-8d-xray",
                                target_revision=1,
                                relation=LinkRelation.SUPPORTS,
                                rationale="X-ray confirmation & CAPA reduction to 120 dppm",
                            ),
                        ],
                    ),
                ],
            )
            auth.submit_diff(diff_fa2, run_id="run-fa-8d-confirm")
        state_ver = auth.get_current_state_version()
    finally:
        auth.close()

    return {
        "step": "fa",
        "workspace_path": str(ws),
        "domain": "failure-rca-qa",
        "state_version": state_ver,
        "qa_num_01_verdict": qa_num_01_verdict,
        "retracted_hypothesis": "rc-membrane-fatigue",
        "confirmed_root_cause": "rc-solder-delamination",
    }


def _render_portal_index_html() -> str:
    """Render the dark-mode bilingual IRH Interactive Showcase Portal landing page."""
    html = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>IRH Interactive Showcase Portal · 行业研究认知引擎全息演示门户</title>
  <style>
    :root {
      --bg: #0b1020;
      --surface: #131c31;
      --surface-hover: #1a2642;
      --border: #263554;
      --fg: #e2e8f0;
      --muted: #94a3b8;
      --accent: #38bdf8;
      --success: #22c55e;
      --warning: #f59e0b;
      --danger: #ef4444;
      --purple: #c084fc;
    }
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "PingFang SC", "Microsoft YaHei", sans-serif;
      background: radial-gradient(circle at top right, #172554 0%, var(--bg) 55%);
      color: var(--fg);
      line-height: 1.6;
      min-height: 100vh;
      padding: 36px 20px 64px;
    }
    .container { max-width: 1160px; margin: 0 auto; }
    .hero {
      background: linear-gradient(135deg, rgba(30,41,59,0.92), rgba(15,23,42,0.96));
      border: 1px solid var(--border);
      border-radius: 16px;
      padding: 32px;
      margin-bottom: 28px;
      box-shadow: 0 20px 45px rgba(0,0,0,0.45);
    }
    .eyebrow {
      display: inline-block;
      font-size: 12px;
      font-weight: 700;
      text-transform: uppercase;
      letter-spacing: 0.08em;
      color: var(--accent);
      background: rgba(56,189,248,0.12);
      border: 1px solid rgba(56,189,248,0.35);
      padding: 4px 12px;
      border-radius: 999px;
      margin-bottom: 12px;
    }
    h1 { font-size: 28px; font-weight: 800; margin-bottom: 10px; color: #f8fafc; }
    .subtitle { color: var(--muted); font-size: 15px; max-width: 920px; margin-bottom: 20px; }
    .kpi-row {
      display: flex;
      flex-wrap: wrap;
      gap: 10px;
    }
    .badge {
      font-size: 12.5px;
      font-weight: 600;
      padding: 5px 12px;
      border-radius: 8px;
      background: rgba(15,23,42,0.75);
      border: 1px solid var(--border);
      color: #cbd5e1;
    }
    .badge strong { color: var(--accent); }
    .grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(340px, 1fr));
      gap: 20px;
      margin-bottom: 32px;
    }
    .card {
      display: flex;
      flex-direction: column;
      justify-content: space-between;
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 24px;
      text-decoration: none;
      color: inherit;
      transition: transform 0.16s ease, border-color 0.16s ease, background 0.16s ease;
    }
    .card:hover {
      transform: translateY(-3px);
      border-color: var(--accent);
      background: var(--surface-hover);
    }
    .card-tag {
      display: inline-block;
      font-size: 11.5px;
      font-weight: 700;
      padding: 3px 9px;
      border-radius: 6px;
      margin-bottom: 12px;
      width: fit-content;
    }
    .tag-semi { background: rgba(56,189,248,0.16); color: #38bdf8; border: 1px solid rgba(56,189,248,0.35); }
    .tag-patent { background: rgba(192,132,252,0.16); color: #c084fc; border: 1px solid rgba(192,132,252,0.35); }
    .tag-fa { background: rgba(34,197,94,0.16); color: #4ade80; border: 1px solid rgba(34,197,94,0.35); }
    .tag-replay { background: rgba(245,158,11,0.16); color: #fbbf24; border: 1px solid rgba(245,158,11,0.35); }
    .tag-api { background: rgba(239,68,68,0.16); color: #f87171; border: 1px solid rgba(239,68,68,0.35); }
    .card h2 { font-size: 18px; margin-bottom: 8px; color: #f1f5f9; }
    .card p { font-size: 13.5px; color: var(--muted); margin-bottom: 16px; }
    .card-footer {
      font-size: 13px;
      font-weight: 600;
      color: var(--accent);
      display: flex;
      align-items: center;
      justify-content: space-between;
      border-top: 1px solid rgba(148,163,184,0.14);
      padding-top: 12px;
    }
    .cmd-box {
      background: #090d16;
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 20px 24px;
      font-family: "SFMono-Regular", Consolas, Menlo, monospace;
      font-size: 13px;
      color: #a5f3fc;
      overflow-x: auto;
    }
    .cmd-box .comment { color: #64748b; }
  </style>
</head>
<body>
  <div class="container">
    <header class="hero">
      <div class="eyebrow">IRH v__IRH_VERSION__ · Epistemic Research Harness &amp; DomainPack Showcase</div>
      <h1>Industry Research Harness (IRH) · 交互式研究全息门户</h1>
      <p class="subtitle">
        面向买方/卖方投研、专利尽职调查与硬件失效根因分析（FA/RCA）的受约束 AI 研究引擎：
        通过 4 层有向证据图（SourceSnapshot → Evidence → Claim → Thesis）、5 道确定性质检门禁（QA-SRC / QA-NUM / QA-DIF / QA-REV）、
        多空竞争情景（Bull / Base / Bear）并存演进与反证级联撤回，根除大模型幻觉与同源洗稿偏见。
      </p>
      <div class="kpi-row">
        <span class="badge">内置行业包: <strong>4 DomainPacks</strong> (Semiconductor / Macro / Patent / FA-RCA)</span>
        <span class="badge">确定性质检: <strong>QA-NUM-01 / QA-NUM-02 / QA-DIF-02 / QA-SRC-08</strong></span>
        <span class="badge">情景与矩阵: <strong>Bull / Base / Bear + Entity × Metric × CY Period</strong></span>
        <span class="badge">生态集成: <strong>FastAPI &amp; Dify OpenAPI 3.1.0</strong></span>
      </div>
    </header>

    <section class="grid">
      <a class="card" href="flagship_report.html">
        <div>
          <span class="card-tag tag-semi">Flagship 3-Day Semiconductor Showcase</span>
          <h2>1. HBM3E 三日全功能旗舰推演报告 (State v1 → v3)</h2>
          <p>
            完整展示美光 FY26Q1 → CY2025Q4 财季对齐与 45 kWSPM → 45,000 WSPM 换算、
            同源转载去重（QA-DIF-02）、110% 市占率红队拦截（QA-NUM-02 FAIL + WP3 归因）、
            Bull/Base/Bear 三分支并存，以及 Day 3 大客户砍单触发 Bull 分支精准撤回与历史报告警示。
          </p>
        </div>
        <div class="card-footer"><span>打开 5-Tab 全息交互报告</span><span>flagship_report.html →</span></div>
      </a>

      <a class="card" href="patent_dd_report.html">
        <div>
          <span class="card-tag tag-patent">DomainPack: patent-tech-dd</span>
          <h2>2. 专利无效宣告与 FTO 技术尽调 (QA-SRC-08)</h2>
          <p>
            针对光互连专利 US-11800001-B2（优先权日 2024-06-01），确定性拦截申请日后发表的
            IEEE 论文（2025-01-15 &gt; 2024-06-01，触发 QA-SRC-08 FAIL），并完成 1.5 um = 1500 nm
            权利要求技术特征比对与多空有效性分支建模。
          </p>
        </div>
        <div class="card-footer"><span>打开专利尽调全息报告</span><span>patent_dd_report.html →</span></div>
      </a>

      <a class="card" href="failure_rca_report.html">
        <div>
          <span class="card-tag tag-fa">DomainPack: failure-rca-qa</span>
          <h2>3. 硬件声学模组 8D 失效根因分析 (DPPM/% &amp; 8D)</h2>
          <p>
            追踪批次 #FA-2026-09 声学总谐波失真（THD）异常，自动核验 1500 dppm = 0.15% 跨量纲换算，
            并在 8D D4 温湿双 85 对照实验未能复现振膜疲劳后，自动撤回原假设并锁定音圈焊点分层真因。
          </p>
        </div>
        <div class="card-footer"><span>打开 8D 失效分析报告</span><span>failure_rca_report.html →</span></div>
      </a>

      <a class="card" href="storyline_replay.html">
        <div>
          <span class="card-tag tag-replay">Cutoff-Isolated Time Machine</span>
          <h2>4. 双故事线历史 Cutoff 分步回放器</h2>
          <p>
            严格隔离未来信息，分步回放“半导体 HBM3E 多日认知演进与反证撤回”以及“v0.4 8 月美国 BEA PCE
            官方公布前预登记预测（p=0.95）→ 官方终值 HIT 裁定（Brier=0.0025）”全流程。
          </p>
        </div>
        <div class="card-footer"><span>启动时间轴分步回放器</span><span>storyline_replay.html →</span></div>
      </a>

      <a class="card" href="paper_sandbox.html">
        <div>
          <span class="card-tag tag-replay">US$10,000 Epistemic Paper Sandbox</span>
          <h2>5. 认识论驱动模拟组合净值沙盒</h2>
          <p>
            将 Canonical State 证据链信号映射为 $10,000 虚拟本金调仓策略，同屏对比“IRH 证据驱动调仓
            （过滤重复转载、反证减仓、证伪清仓）”与“盲目追涨策略”及“买入持有基准”。
          </p>
        </div>
        <div class="card-footer"><span>查看净值与回撤对比沙盒</span><span>paper_sandbox.html →</span></div>
      </a>

      <a class="card" href="dify_custom_tool_openapi.json">
        <div>
          <span class="card-tag tag-api">FastAPI &amp; Dify Custom Tool</span>
          <h2>6. OpenAPI 3.1.0 服务与 Dify 插件规范</h2>
          <p>
            标准 OpenAPI 3.1.0 JSON 规范文件，支持一键导入 Dify / Coze / FastAPI 作为外部工具节点，
            调用只读状态查询、内置行业包列表、多空情景矩阵与 5-Stage QA 确定性核验接口。
          </p>
        </div>
        <div class="card-footer"><span>查看 OpenAPI 3.1.0 JSON</span><span>dify_custom_tool_openapi.json →</span></div>
      </a>
    </section>

    <div class="cmd-box">
      <div class="comment"># 在交互式终端 (uv run irh) 中直接体验全部旗舰演练与看板命令：</div>
      <div>irh &gt; /domain list &nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;<span class="comment"># 查看 4 套内置 DomainPack 行业规则包</span></div>
      <div>irh &gt; /showcase day1 &nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;<span class="comment"># Day 1: 建立 Bull/Base/Bear 竞争情景与 CY2025Q4 对齐矩阵</span></div>
      <div>irh &gt; /scenarios &nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;<span class="comment"># 在终端内渲染多空竞争情景对比表</span></div>
      <div>irh &gt; /matrix &nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;<span class="comment"># 在终端内渲染 Entity × Metric × CY Period 跨期指标矩阵</span></div>
      <div>irh &gt; /showcase day2 &nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;<span class="comment"># Day 2: 触发 QA-DIF-02 同源去重与 QA-NUM-02 (110% &gt; 100.5%) 红队拦截</span></div>
      <div>irh &gt; /showcase day3 &nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;<span class="comment"># Day 3: 触发反证定向撤回 Bull 分支并激活日报事后更正警示</span></div>
      <div>irh &gt; /showcase patent &nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;<span class="comment"># 跨行业演练 A: 专利优先权日 Cutoff 拦截 (QA-SRC-08 FAIL)</span></div>
      <div>irh &gt; /showcase fa &nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;<span class="comment"># 跨行业演练 B: 硬件 8D 失效根因分析 (1500 dppm = 0.15%)</span></div>
      <div>irh &gt; /showcase export &nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;<span class="comment"># 一键导出本 GitHub Pages 静态全息演示门户</span></div>
    </div>
  </div>
</body>
</html>
"""
    return html.replace("__IRH_VERSION__", __version__)


def export_showcase_portal(
    base_dir: Path,
    out_dir: Path,
    *,
    flagship_workspace: Path | None = None,
) -> dict[str, Any]:
    """Run all showcase scenarios and export the complete GitHub Pages Showcase Portal into out_dir."""
    base_root = Path(base_dir).resolve()
    portal_dir = Path(out_dir).resolve()
    base_root.mkdir(parents=True, exist_ok=True)
    portal_dir.mkdir(parents=True, exist_ok=True)

    semi_ws = (
        Path(flagship_workspace).resolve()
        if flagship_workspace is not None
        else (base_root / "showcase_flagship_semi_ws")
    )
    day1_res = run_showcase_day1(semi_ws)
    day2_res = run_showcase_day2(semi_ws)
    day3_res = run_showcase_day3(semi_ws)

    patent_ws = base_root / "showcase_patent_dd_ws"
    patent_res = run_showcase_patent_dd(patent_ws)

    fa_ws = base_root / "showcase_failure_rca_ws"
    fa_res = run_showcase_failure_rca(fa_ws)

    flagship_html = portal_dir / "flagship_report.html"
    export_workspace_html_report(semi_ws, out_path=flagship_html)

    patent_html = portal_dir / "patent_dd_report.html"
    export_workspace_html_report(patent_ws, out_path=patent_html)

    fa_html = portal_dir / "failure_rca_report.html"
    export_workspace_html_report(fa_ws, out_path=fa_html)

    replay_html = portal_dir / "storyline_replay.html"
    export_storyline_replay_html(out_path=replay_html, demo_workspace=semi_ws)

    sandbox_html = portal_dir / "paper_sandbox.html"
    run_epistemic_paper_simulation(workspace=None, out_path=sandbox_html)

    openapi_path = portal_dir / "dify_custom_tool_openapi.json"
    openapi_schema = build_dify_openapi_schema()
    openapi_path.write_text(
        json.dumps(openapi_schema, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    index_html = portal_dir / "index.html"
    index_html.write_text(_render_portal_index_html(), encoding="utf-8")

    artifacts = {
        "index_html": str(index_html),
        "flagship_report_html": str(flagship_html),
        "patent_dd_report_html": str(patent_html),
        "failure_rca_report_html": str(fa_html),
        "storyline_replay_html": str(replay_html),
        "paper_sandbox_html": str(sandbox_html),
        "dify_custom_tool_openapi_json": str(openapi_path),
    }
    return {
        "status": "ok",
        "portal_dir": str(portal_dir),
        "flagship_workspace": str(semi_ws),
        "patent_workspace": str(patent_ws),
        "failure_rca_workspace": str(fa_ws),
        "day1": day1_res,
        "day2": day2_res,
        "day3": day3_res,
        "patent": patent_res,
        "fa": fa_res,
        "artifacts": artifacts,
    }
