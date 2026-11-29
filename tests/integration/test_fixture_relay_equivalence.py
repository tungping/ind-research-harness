"""Integration test verifying full-fidelity behavioral equivalence between FixtureExecutor and FileRelay, plus negative tamper detection."""

from __future__ import annotations

import copy
import hashlib
import json
import shutil
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from irh.application.ingest import ingest_manifest
from irh.application.relay import RelayError, export_research_relay, import_research_relay
from irh.application.runner import ControlledRunner
from irh.application.state_authority import StateAuthority
from irh.application.workspace import init_workspace
from irh.contracts.canonical import (
    CanonicalLink,
    CanonicalRevision,
    ClaimPayload,
    ClaimType,
    ConfidenceLevel,
    LinkRelation,
    ObjectKind,
    ThesisPayload,
    ValidityStatus,
)
from irh.contracts.diff import CreateRevisionOp, RetractOp, StateDiff, SupersedeOp
from irh.contracts.research import QuestionType
from irh.contracts.result import ResultPackage
from irh.domain.common import WorkspaceMode
from irh.infrastructure.executors.fixture import FixtureExecutor
from irh.infrastructure.persistence.database import create_sqlite_engine, get_session_factory
from irh.infrastructure.persistence.models import (
    ArtifactModel,
    CanonicalLinkModel,
    CanonicalRevisionModel,
    CommitOutcomeModel,
    ProposalModel,
    RunRecordModel,
    SourceSnapshotModel,
)


def _normalize_package_for_comparison(pkg: ResultPackage) -> dict[str, Any]:
    """Strip run-specific IDs (run_id, contract_id, contract_hash, source/snapshot IDs) for semantic equivalence comparison."""
    data = pkg.model_dump(mode="json")
    data["contract_id"] = "__NORM_CONTRACT__"
    data["contract_hash"] = "__NORM_HASH__"
    data["run_id"] = "__NORM_RUN__"
    data["executor_id"] = "__NORM_EXECUTOR__"

    for clm in data.get("proposed_claims", []):
        for cit in clm.get("citations", []):
            cit["source_id"] = "__NORM_SRC__"
            cit["snapshot_id"] = "__NORM_SNAP__"

    return data


def assert_state_diff_equivalence(diff_a: StateDiff, diff_b: StateDiff) -> None:
    """Compare two StateDiff instances across base version, policy version, topic, and operations."""
    assert diff_a.base_state_version == diff_b.base_state_version
    assert diff_a.policy_version == diff_b.policy_version
    assert diff_a.topic_id == diff_b.topic_id
    assert len(diff_a.operations) == len(diff_b.operations)
    for idx, (op_a, op_b) in enumerate(zip(diff_a.operations, diff_b.operations, strict=True)):
        assert op_a.op == op_b.op
        d_a = op_a.model_dump(mode="json")
        d_b = op_b.model_dump(mode="json")
        # If links present in operation (CreateRevisionOp), sort links deterministically
        if "links" in d_a and isinstance(d_a["links"], list):
            d_a["links"] = sorted(
                d_a["links"],
                key=lambda x: (
                    str(x.get("owner_id")),
                    int(x.get("owner_revision", 0)),
                    str(x.get("target_id")),
                    int(x.get("target_revision", 0)),
                    str(x.get("relation")),
                ),
            )
        if "links" in d_b and isinstance(d_b["links"], list):
            d_b["links"] = sorted(
                d_b["links"],
                key=lambda x: (
                    str(x.get("owner_id")),
                    int(x.get("owner_revision", 0)),
                    str(x.get("target_id")),
                    int(x.get("target_revision", 0)),
                    str(x.get("relation")),
                ),
            )
        assert d_a == d_b, f"Operation {idx} mismatch:\nA: {d_a}\nB: {d_b}"


def assert_qa_equivalence(qa_data_a: dict[str, Any], qa_data_b: dict[str, Any]) -> None:
    """Compare two QA reports across overall verdict, failed target IDs, and complete checks multiset."""
    assert qa_data_a["overall_verdict"] == qa_data_b["overall_verdict"]
    cid_a, rid_a = qa_data_a.get("contract_id"), qa_data_a.get("run_id")
    cid_b, rid_b = qa_data_b.get("contract_id"), qa_data_b.get("run_id")

    def _norm_target(target: str | None, cid: str | None, rid: str | None) -> str | None:
        if target is None:
            return None
        if cid and target == cid:
            return "__NORM_CONTRACT_ID__"
        if rid and target == rid:
            return "__NORM_RUN_ID__"
        return target

    failed_a = {
        _norm_target(c.get("target_id"), cid_a, rid_a)
        for c in qa_data_a.get("checks", [])
        if c.get("verdict") == "FAIL"
    }
    failed_b = {
        _norm_target(c.get("target_id"), cid_b, rid_b)
        for c in qa_data_b.get("checks", [])
        if c.get("verdict") == "FAIL"
    }
    assert failed_a == failed_b

    def _norm_check(c: dict[str, Any], cid: str | None, rid: str | None) -> dict[str, Any]:
        return {
            "rule_id": c.get("rule_id"),
            "stage": c.get("stage"),
            "target_id": _norm_target(c.get("target_id"), cid, rid),
            "verdict": c.get("verdict"),
            "reason": c.get("reason"),
            "citations": sorted(str(cit) for cit in c.get("citations", []))
            if c.get("citations")
            else [],
        }

    checks_a = sorted(
        [_norm_check(c, cid_a, rid_a) for c in qa_data_a.get("checks", [])],
        key=lambda x: (
            str(x["stage"]),
            str(x["rule_id"]),
            str(x["target_id"]),
            str(x["verdict"]),
            str(x["reason"]),
        ),
    )
    checks_b = sorted(
        [_norm_check(c, cid_b, rid_b) for c in qa_data_b.get("checks", [])],
        key=lambda x: (
            str(x["stage"]),
            str(x["rule_id"]),
            str(x["target_id"]),
            str(x["verdict"]),
            str(x["reason"]),
        ),
    )
    assert checks_a == checks_b


def assert_canonical_revisions_equivalence(ws_a: Path, ws_b: Path) -> None:
    """Compare all fields of CanonicalRevisionModel across two workspaces, preserving all historical revisions."""
    eng_a = create_sqlite_engine(ws_a / "state.sqlite3")
    sf_a = get_session_factory(eng_a)
    with sf_a() as s:
        revs_a = {
            (r.object_id, r.revision): {
                "kind": r.kind,
                "topic_id": r.topic_id,
                "validity": r.validity,
                "assessment_status": r.assessment_status,
                "confidence": r.confidence,
                "superseded_by": r.superseded_by,
                "retraction_reason": r.retraction_reason,
                "payload_json": r.payload_json,
                "search_text": r.search_text,
            }
            for r in s.query(CanonicalRevisionModel).all()
        }
    eng_a.dispose()

    eng_b = create_sqlite_engine(ws_b / "state.sqlite3")
    sf_b = get_session_factory(eng_b)
    with sf_b() as s:
        revs_b = {
            (r.object_id, r.revision): {
                "kind": r.kind,
                "topic_id": r.topic_id,
                "validity": r.validity,
                "assessment_status": r.assessment_status,
                "confidence": r.confidence,
                "superseded_by": r.superseded_by,
                "retraction_reason": r.retraction_reason,
                "payload_json": r.payload_json,
                "search_text": r.search_text,
            }
            for r in s.query(CanonicalRevisionModel).all()
        }
    eng_b.dispose()

    assert revs_a == revs_b


def assert_canonical_links_equivalence(ws_a: Path, ws_b: Path) -> None:
    """Compare all fields of CanonicalLinkModel across two workspaces."""
    eng_a = create_sqlite_engine(ws_a / "state.sqlite3")
    sf_a = get_session_factory(eng_a)
    with sf_a() as s:
        links_a = {
            (lnk.owner_id, lnk.owner_revision, lnk.target_id, lnk.target_revision, lnk.relation): {
                "rationale": lnk.rationale,
                "qa_record_id": lnk.qa_record_id,
            }
            for lnk in s.query(CanonicalLinkModel).all()
        }
    eng_a.dispose()

    eng_b = create_sqlite_engine(ws_b / "state.sqlite3")
    sf_b = get_session_factory(eng_b)
    with sf_b() as s:
        links_b = {
            (lnk.owner_id, lnk.owner_revision, lnk.target_id, lnk.target_revision, lnk.relation): {
                "rationale": lnk.rationale,
                "qa_record_id": lnk.qa_record_id,
            }
            for lnk in s.query(CanonicalLinkModel).all()
        }
    eng_b.dispose()

    assert links_a == links_b


def assert_citations_equivalence(pkg_a: ResultPackage, pkg_b: ResultPackage) -> None:
    """Compare normalized citations across result packages."""
    cits_a = [
        (c.locator, c.text_hash, c.quote, c.numeric_fact)
        for clm in pkg_a.proposed_claims
        for c in clm.citations
    ]
    cits_b = [
        (c.locator, c.text_hash, c.quote, c.numeric_fact)
        for clm in pkg_b.proposed_claims
        for c in clm.citations
    ]
    assert cits_a == cits_b


def assert_artifacts_equivalence(ws_a: Path, ws_b: Path) -> None:
    """Compare artifacts table rows across two workspaces."""
    eng_a = create_sqlite_engine(ws_a / "state.sqlite3")
    sf_a = get_session_factory(eng_a)
    with sf_a() as s:
        arts_a = {
            a.sha256: (a.byte_size, a.media_type, a.synthetic) for a in s.query(ArtifactModel).all()
        }
    eng_a.dispose()

    eng_b = create_sqlite_engine(ws_b / "state.sqlite3")
    sf_b = get_session_factory(eng_b)
    with sf_b() as s:
        arts_b = {
            a.sha256: (a.byte_size, a.media_type, a.synthetic) for a in s.query(ArtifactModel).all()
        }
    eng_b.dispose()

    assert len(arts_a) >= 1
    assert arts_a == arts_b


def test_fixture_and_relay_equivalence(tmp_path: Path) -> None:
    """A research task package executed via FixtureExecutor vs FileRelay yields equivalent ResultPackage, QA, Diff, Outcome, and State transitions."""
    ws_fixture = tmp_path / "ws_fixture"
    ws_relay = tmp_path / "ws_relay"
    init_workspace(ws_fixture, mode=WorkspaceMode.FIXTURE)
    init_workspace(ws_relay, mode=WorkspaceMode.FIXTURE)

    # 1. Ingest identical source into both workspaces
    src_text = "HBM4 tape-out milestone reached with 2048-bit interface specification."
    data_dir = tmp_path / "input_data"
    data_dir.mkdir(parents=True, exist_ok=True)
    src_file = data_dir / "hbm4_spec.txt"
    src_file.write_text(src_text, encoding="utf-8")
    manifest_data = {
        "manifest_id": "man-equiv-01",
        "sources": [
            {
                "path": "hbm4_spec.txt",
                "source_type": "txt",
                "publisher": "JEDEC-Memory-Group",
                "canonical_locator": "https://example.com/hbm4-spec",
                "identity_key": "spec:hbm4:2026",
                "published_at": "2026-09-01",
                "synthetic": True,
            }
        ],
    }
    manifest_file = data_dir / "source-manifest.json"
    manifest_file.write_text(json.dumps(manifest_data, indent=2), encoding="utf-8")

    ingest_manifest(ws_fixture, manifest_file)
    ingest_manifest(ws_relay, manifest_file)

    # Fetch snapshot details
    engine_fix = create_sqlite_engine(ws_fixture / "state.sqlite3")
    sf_fix = get_session_factory(engine_fix)
    with sf_fix() as session:
        snap_fix = session.query(SourceSnapshotModel).first()
        assert snap_fix is not None
        fix_snap_id = snap_fix.snapshot_id
        fix_source_id = snap_fix.source_id
    engine_fix.dispose()

    engine_rel = create_sqlite_engine(ws_relay / "state.sqlite3")
    sf_rel = get_session_factory(engine_rel)
    with sf_rel() as session:
        snap_rel = session.query(SourceSnapshotModel).first()
        assert snap_rel is not None
        rel_snap_id = snap_rel.snapshot_id
        rel_source_id = snap_rel.source_id
    engine_rel.dispose()

    # 2. Create runs in both workspaces
    question = "What is the HBM4 interface specification?"
    runner_fix = ControlledRunner(ws_fixture)
    run_id_fix, contract_fix = runner_fix.create_run(
        question=question, question_type=QuestionType.FACTUAL
    )

    runner_rel = ControlledRunner(ws_relay)
    run_id_rel, contract_rel = runner_rel.create_run(
        question=question, question_type=QuestionType.FACTUAL
    )

    # 3. Path A: Execute via FixtureExecutor
    q_hash = hashlib.sha256(src_text.encode("utf-8")).hexdigest()
    fix_payload = {
        "contract_id": contract_fix.contract_id,
        "contract_hash": contract_fix.compute_hash(),
        "run_id": run_id_fix,
        "executor_id": "equiv-executor",
        "completeness": "COMPLETE",
        "requirement_manifest": dict.fromkeys(contract_fix.requirement_ids, "addressed"),
        "failed_searches": [],
        "unmet_requirements": [],
        "proposed_claims": [
            {
                "claim_id": "clm-equiv-01",
                "title": "HBM4 2048-bit Interface",
                "statement": src_text,
                "confidence": "medium",
                "citations": [
                    {
                        "source_id": fix_source_id,
                        "snapshot_id": fix_snap_id,
                        "locator": "p.1",
                        "text_hash": q_hash,
                        "quote": src_text,
                    }
                ],
                "numeric_facts": [],
            }
        ],
        "proposed_theses": [
            {
                "thesis_id": "ths-equiv-01",
                "title": "HBM4 Bus Width",
                "statement": f"Thesis: {src_text}",
                "confidence": "medium",
                "falsifiers": [],
            }
        ],
        "proposed_links": [
            {
                "source_id": "ths-equiv-01",
                "target_id": "clm-equiv-01",
                "relation": "supports",
                "weight": "1.0",
            }
        ],
        "proposed_evidence": [],
        "falsifiers_identified": [],
        "questions_raised": [],
        "identified_gaps": [],
        "cited_sources": [],
        "usage": {"tokens_used": 15, "cost_usd": "0", "external_calls": 0},
        "simulated": True,
        "notes": "Equivalence fixture payload",
    }
    fixture_executor = FixtureExecutor(raw_data=fix_payload)
    run_res_fix = runner_fix.execute_run(run_id=run_id_fix, executor=fixture_executor)
    runner_fix.close()

    assert run_res_fix.lifecycle == "FINISHED"
    assert run_res_fix.resolution == "COMMITTED"
    assert run_res_fix.checkpoint_version == 1

    # 4. Path B: Export to FileRelay, fill result, import and execute
    export_dir = tmp_path / "relay_exchange"
    export_research_relay(
        workspace_path=ws_relay,
        contract_id=contract_rel.contract_id,
        export_dir=export_dir,
    )

    rel_payload = copy.deepcopy(fix_payload)
    rel_payload["contract_id"] = contract_rel.contract_id
    rel_payload["contract_hash"] = contract_rel.compute_hash()
    rel_payload["run_id"] = run_id_rel
    claims_list: list[dict[str, Any]] = rel_payload["proposed_claims"]  # type: ignore[assignment]
    citations_list: list[dict[str, Any]] = claims_list[0]["citations"]
    citations_list[0]["source_id"] = rel_source_id
    citations_list[0]["snapshot_id"] = rel_snap_id

    (export_dir / "result.json").write_text(json.dumps(rel_payload, indent=2), encoding="utf-8")
    imported_package = import_research_relay(workspace_path=ws_relay, import_dir=export_dir)

    run_res_rel = runner_rel.execute_run(run_id=run_id_rel, result_package=imported_package)
    runner_rel.close()

    assert run_res_rel.lifecycle == "FINISHED"
    assert run_res_rel.resolution == "COMMITTED"
    assert run_res_rel.checkpoint_version == 1

    # 5. Full-Fidelity Comparison (R4)
    # A. Compare normalized ResultPackage
    pkg_fix = ResultPackage.model_validate(fix_payload)
    assert _normalize_package_for_comparison(pkg_fix) == _normalize_package_for_comparison(
        imported_package
    )

    # B. Compare QA Reports (overall verdict, all rules, and verdicts)
    engine_fix = create_sqlite_engine(ws_fixture / "state.sqlite3")
    sf_fix = get_session_factory(engine_fix)
    with sf_fix() as session:
        qa_rec_fix = (
            session.execute(
                select(RunRecordModel).where(
                    RunRecordModel.run_id == run_id_fix,
                    RunRecordModel.record_kind == "qa_report",
                )
            )
            .scalars()
            .first()
        )
        assert qa_rec_fix is not None
        qa_data_fix = json.loads(qa_rec_fix.payload_json)
    engine_fix.dispose()

    engine_rel = create_sqlite_engine(ws_relay / "state.sqlite3")
    sf_rel = get_session_factory(engine_rel)
    with sf_rel() as session:
        qa_rec_rel = (
            session.execute(
                select(RunRecordModel).where(
                    RunRecordModel.run_id == run_id_rel,
                    RunRecordModel.record_kind == "qa_report",
                )
            )
            .scalars()
            .first()
        )
        assert qa_rec_rel is not None
        qa_data_rel = json.loads(qa_rec_rel.payload_json)
    engine_rel.dispose()

    assert_qa_equivalence(qa_data_fix, qa_data_rel)

    # C. Compare StateDiff before commit (from runner.last_built_diff and persisted ProposalModel)
    diff_fix = runner_fix.last_built_diff
    diff_rel = runner_rel.last_built_diff
    assert diff_fix is not None
    assert diff_rel is not None
    assert_state_diff_equivalence(diff_fix, diff_rel)

    with sf_fix() as session:
        prop_fix = session.query(ProposalModel).first()
        assert prop_fix is not None
        prop_diff_fix = StateDiff.model_validate_json(prop_fix.payload_json)
    with sf_rel() as session:
        prop_rel = session.query(ProposalModel).first()
        assert prop_rel is not None
        prop_diff_rel = StateDiff.model_validate_json(prop_rel.payload_json)

    assert_state_diff_equivalence(prop_diff_fix, prop_diff_rel)

    # D. Compare CommitOutcome semantics
    with sf_fix() as session:
        out_fix = session.query(CommitOutcomeModel).first()
        assert out_fix is not None
        assert out_fix.disposition == "committed"
        assert out_fix.resulting_state_version == 1

    with sf_rel() as session:
        out_rel = session.query(CommitOutcomeModel).first()
        assert out_rel is not None
        assert out_rel.disposition == "committed"
        assert out_rel.resulting_state_version == 1

    # E. Compare all fields of CanonicalRevisionModel and CanonicalLinkModel
    assert_canonical_revisions_equivalence(ws_fixture, ws_relay)
    assert_canonical_links_equivalence(ws_fixture, ws_relay)

    # F. Compare Citations and ArtifactModel hashes across workspaces
    assert_citations_equivalence(pkg_fix, imported_package)
    assert_artifacts_equivalence(ws_fixture, ws_relay)


def test_relay_tamper_detection(tmp_path: Path) -> None:
    """Negative tests: tampering with exchange files, hashes, or contract IDs fails import or execution."""
    ws = tmp_path / "ws_tamper"
    init_workspace(ws, mode=WorkspaceMode.FIXTURE)

    # Ingest document
    src_text = "Standard LPDDR5X specifications."
    data_dir = tmp_path / "tamper_input"
    data_dir.mkdir(parents=True, exist_ok=True)
    src_file = data_dir / "lpddr.txt"
    src_file.write_text(src_text, encoding="utf-8")
    manifest_data = {
        "manifest_id": "man-tamper-01",
        "sources": [
            {
                "path": "lpddr.txt",
                "source_type": "txt",
                "publisher": "JEDEC",
                "canonical_locator": "https://example.com/lpddr",
                "identity_key": "spec:lpddr:2026",
                "published_at": "2026-09-01",
                "synthetic": True,
            }
        ],
    }
    manifest_file = data_dir / "manifest.json"
    manifest_file.write_text(json.dumps(manifest_data, indent=2), encoding="utf-8")
    ingest_manifest(ws, manifest_file)

    runner = ControlledRunner(ws)
    run_id, contract = runner.create_run(
        question="LPDDR specs?", question_type=QuestionType.FACTUAL
    )

    export_dir = tmp_path / "tamper_exchange"
    export_research_relay(
        workspace_path=ws, contract_id=contract.contract_id, export_dir=export_dir
    )

    # Negative Case 1: Tamper with declared file hash in exchange-manifest.json
    manifest_path = export_dir / "exchange-manifest.json"
    man_json = json.loads(manifest_path.read_text(encoding="utf-8"))
    man_json["files"][0]["sha256"] = "0" * 64
    manifest_path.write_text(json.dumps(man_json, indent=2), encoding="utf-8")

    # Importing should immediately fail with hash mismatch
    with pytest.raises(RelayError, match="[Hh]ash mismatch"):
        import_research_relay(workspace_path=ws, import_dir=export_dir)

    # Restore correct hash
    correct_hash = hashlib.sha256(
        (export_dir / man_json["files"][0]["path"]).read_bytes()
    ).hexdigest()
    man_json["files"][0]["sha256"] = correct_hash
    manifest_path.write_text(json.dumps(man_json, indent=2), encoding="utf-8")

    # Negative Case 2: Tamper with contract_id in result.json
    bad_payload = {
        "contract_id": "tampered-wrong-contract-id",
        "contract_hash": contract.compute_hash(),
        "run_id": run_id,
        "executor_id": "tamper-executor",
        "completeness": "COMPLETE",
        "requirement_manifest": {},
        "failed_searches": [],
        "unmet_requirements": [],
        "proposed_claims": [],
        "proposed_theses": [],
        "proposed_links": [],
        "proposed_evidence": [],
        "falsifiers_identified": [],
        "questions_raised": [],
        "identified_gaps": [],
        "cited_sources": [],
        "usage": {"tokens_used": 0, "cost_usd": "0", "external_calls": 0},
        "simulated": True,
        "notes": "Tampered payload",
    }
    (export_dir / "result.json").write_text(json.dumps(bad_payload, indent=2), encoding="utf-8")

    with pytest.raises(RelayError, match="Contract ID mismatch"):
        import_research_relay(workspace_path=ws, import_dir=export_dir)

    # Negative Case 3: Tamper content of an exchange file on disk
    contract_path = export_dir / "contract.json"
    original_contract_bytes = contract_path.read_bytes()
    contract_path.write_bytes(original_contract_bytes + b" [tampered_bytes]")
    with pytest.raises(RelayError, match="[Hh]ash mismatch"):
        import_research_relay(workspace_path=ws, import_dir=export_dir)
    contract_path.write_bytes(original_contract_bytes)

    # Negative Case 4: Tamper contract_hash in result.json -> Runner fails QA-PKG-01 and rejects
    bad_hash_payload = {
        "contract_id": contract.contract_id,
        "contract_hash": "0" * 64,  # tampered contract hash
        "run_id": run_id,
        "executor_id": "tamper-executor",
        "completeness": "COMPLETE",
        "requirement_manifest": dict.fromkeys(contract.requirement_ids, "MET"),
        "failed_searches": [],
        "unmet_requirements": [],
        "proposed_claims": [],
        "proposed_theses": [],
        "proposed_links": [],
        "proposed_evidence": [],
        "falsifiers_identified": [],
        "questions_raised": [],
        "identified_gaps": [],
        "cited_sources": [],
        "usage": {"tokens_used": 0, "cost_usd": "0", "external_calls": 0},
        "simulated": True,
        "notes": "Tampered hash payload",
    }
    (export_dir / "result.json").write_text(
        json.dumps(bad_hash_payload, indent=2), encoding="utf-8"
    )
    imported_bad_hash = import_research_relay(workspace_path=ws, import_dir=export_dir)
    res_bad_hash = runner.execute_run(run_id=run_id, result_package=imported_bad_hash)
    assert res_bad_hash.resolution == "REJECTED"
    assert res_bad_hash.commit_disposition == "REJECTED"

    # Negative Case 5: Tamper citation with non-existent snapshot -> QA fails QA-SRC-02 / QA-SRC-03
    run_id2, contract2 = runner.create_run(
        question="Second tamper run?", question_type=QuestionType.FACTUAL
    )
    export_dir2 = tmp_path / "tamper_exchange_2"
    export_research_relay(
        workspace_path=ws, contract_id=contract2.contract_id, export_dir=export_dir2
    )
    bad_cit_payload = {
        "contract_id": contract2.contract_id,
        "contract_hash": contract2.compute_hash(),
        "run_id": run_id2,
        "executor_id": "tamper-executor",
        "completeness": "COMPLETE",
        "requirement_manifest": dict.fromkeys(contract2.requirement_ids, "MET"),
        "failed_searches": [],
        "unmet_requirements": [],
        "proposed_claims": [
            {
                "claim_id": "clm-tamper-bad-cit",
                "title": "Bad Citation Claim",
                "statement": "Claim with fake citation",
                "confidence": "low",
                "citations": [
                    {
                        "source_id": "src-fake",
                        "snapshot_id": "snap-nonexistent-tampered",
                        "locator": "p.1",
                        "text_hash": "0" * 64,
                        "quote": "Fake quote",
                    }
                ],
                "numeric_facts": [],
            }
        ],
        "proposed_theses": [],
        "proposed_links": [],
        "proposed_evidence": [],
        "falsifiers_identified": [],
        "questions_raised": [],
        "identified_gaps": [],
        "cited_sources": [],
        "usage": {"tokens_used": 0, "cost_usd": "0", "external_calls": 0},
        "simulated": True,
        "notes": "Tampered citation payload",
    }
    (export_dir2 / "result.json").write_text(
        json.dumps(bad_cit_payload, indent=2), encoding="utf-8"
    )
    imported_bad_cit = import_research_relay(workspace_path=ws, import_dir=export_dir2)
    res_bad_cit = runner.execute_run(run_id=run_id2, result_package=imported_bad_cit)
    assert res_bad_cit.resolution == "REJECTED"
    assert res_bad_cit.commit_disposition == "REJECTED"

    runner.close()


def test_negative_mutation_diff_operation() -> None:
    """Mutating a StateDiff operation causes state diff equivalence check to fail."""
    op = CreateRevisionOp(
        revision=CanonicalRevision(
            object_id="clm-mut-01",
            revision=1,
            kind=ObjectKind.CLAIM,
            topic_id="test-topic",
            validity=ValidityStatus.ACTIVE,
            confidence=ConfidenceLevel.HIGH,
            payload=ClaimPayload(
                claim_type=ClaimType.FACT,
                subject="Mutation Subject",
                statement="Valid statement",
            ).model_dump(),
            search_text="Valid statement",
        ),
        links=[],
    )
    diff_a = StateDiff(
        diff_id="diff-1",
        topic_id="test-topic",
        base_state_version=0,
        policy_version="v1",
        idempotency_key="key-1",
        operations=[op],
    )
    diff_b = diff_a.model_copy(deep=True)
    assert isinstance(diff_b.operations[0], CreateRevisionOp)
    diff_b.operations[0].revision.confidence = ConfidenceLevel.LOW

    with pytest.raises(AssertionError):
        assert_state_diff_equivalence(diff_a, diff_b)


def test_negative_mutation_qa_failed_target() -> None:
    """Mutating a QA report check verdict or failed target causes QA equivalence check to fail."""
    qa_data_a: dict[str, Any] = {
        "overall_verdict": "PASS",
        "checks": [
            {
                "rule_id": "QA-SRC-01",
                "stage": "SOURCE",
                "verdict": "PASS",
                "target_id": None,
                "reason": "ok",
            },
            {
                "rule_id": "QA-REV-01",
                "stage": "REVIEW",
                "verdict": "PASS",
                "target_id": None,
                "reason": "ok",
            },
        ],
    }
    qa_data_b: dict[str, Any] = copy.deepcopy(qa_data_a)
    qa_data_b["checks"][0]["target_id"] = "bad-target"
    qa_data_b["checks"][0]["verdict"] = "FAIL"

    with pytest.raises(AssertionError):
        assert_qa_equivalence(qa_data_a, qa_data_b)


def test_negative_mutation_canonical_link(tmp_path: Path) -> None:
    """Mutating a canonical link relation causes canonical link equivalence check to fail."""
    ws_a = tmp_path / "ws_link_a"
    ws_b = tmp_path / "ws_link_b"
    init_workspace(ws_a, mode=WorkspaceMode.FIXTURE)

    # Submit diff with link directly via StateAuthority
    auth = StateAuthority(ws_a)
    diff = StateDiff(
        diff_id="diff-lnk",
        topic_id="default",
        base_state_version=0,
        policy_version="v1",
        idempotency_key="idem-lnk",
        operations=[
            CreateRevisionOp(
                revision=CanonicalRevision(
                    object_id="clm-1",
                    revision=1,
                    kind=ObjectKind.CLAIM,
                    topic_id="default",
                    validity=ValidityStatus.ACTIVE,
                    confidence=ConfidenceLevel.HIGH,
                    payload=ClaimPayload(
                        claim_type=ClaimType.FACT,
                        subject="Claim 1 Subject",
                        statement="Claim 1",
                    ).model_dump(),
                    search_text="Claim 1",
                ),
                links=[],
            ),
            CreateRevisionOp(
                revision=CanonicalRevision(
                    object_id="ths-1",
                    revision=1,
                    kind=ObjectKind.THESIS,
                    topic_id="default",
                    validity=ValidityStatus.ACTIVE,
                    confidence=ConfidenceLevel.HIGH,
                    payload=ThesisPayload(
                        statement="Thesis 1",
                        hypothesis="Hypothesis 1",
                    ).model_dump(),
                    search_text="Thesis 1",
                ),
                links=[
                    CanonicalLink(
                        owner_id="ths-1",
                        owner_revision=1,
                        target_id="clm-1",
                        target_revision=1,
                        relation=LinkRelation.SUPPORTS,
                        rationale="Supporting link",
                    )
                ],
            ),
        ],
    )
    auth.submit_diff(diff)
    auth.close()

    # Duplicate ws_a to ws_b and mutate link relation
    shutil.copytree(ws_a, ws_b)
    eng_b = create_sqlite_engine(ws_b / "state.sqlite3")
    sf_b = get_session_factory(eng_b)
    with sf_b() as session:
        lnk = session.query(CanonicalLinkModel).first()
        assert lnk is not None
        lnk.relation = "contradicts"
        session.commit()
    eng_b.dispose()

    with pytest.raises(AssertionError):
        assert_canonical_links_equivalence(ws_a, ws_b)


def test_negative_mutation_artifact_hash(tmp_path: Path) -> None:
    """Mutating an artifact hash causes artifact equivalence check to fail."""
    ws_a = tmp_path / "ws_art_a"
    ws_b = tmp_path / "ws_art_b"
    init_workspace(ws_a, mode=WorkspaceMode.FIXTURE)

    # Ingest document into ws_a
    src_file = tmp_path / "art_source.txt"
    src_file.write_text("Artifact test content.", encoding="utf-8")
    man_file = tmp_path / "art_manifest.json"
    man_file.write_text(
        json.dumps(
            {
                "manifest_id": "man-art",
                "sources": [
                    {
                        "path": "art_source.txt",
                        "source_type": "txt",
                        "publisher": "TestPublisher",
                        "canonical_locator": "https://example.com/art",
                        "identity_key": "art_test",
                        "published_at": "2026-09-01T10:00:00Z",
                        "synthetic": True,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    ingest_manifest(ws_a, man_file)

    # Duplicate ws_a to ws_b and mutate artifact hash
    shutil.copytree(ws_a, ws_b)
    with sqlite3.connect(ws_b / "state.sqlite3") as conn:
        conn.execute("PRAGMA foreign_keys = OFF;")
        conn.execute("UPDATE artifacts SET sha256 = ? WHERE rowid = 1", ("0" * 64,))
        conn.commit()

    with pytest.raises(AssertionError):
        assert_artifacts_equivalence(ws_a, ws_b)


def test_negative_mutation_retract_target() -> None:
    """Mutating RetractOp target object ID causes StateDiff equivalence check to fail."""
    op_a = RetractOp(
        object_id="object-A",
        target_revision=1,
        reason="debunked",
        justifying_evidence_id="evi-1",
    )
    diff_a = StateDiff(
        diff_id="diff-retract-1",
        topic_id="test-topic",
        base_state_version=1,
        policy_version="v1",
        idempotency_key="key-retract-1",
        operations=[op_a],
    )
    diff_b = diff_a.model_copy(deep=True)
    assert isinstance(diff_b.operations[0], RetractOp)
    diff_b.operations[0].object_id = "object-B"

    with pytest.raises(AssertionError):
        assert_state_diff_equivalence(diff_a, diff_b)


def test_negative_mutation_retract_target_revision() -> None:
    """Mutating RetractOp target revision causes StateDiff equivalence check to fail."""
    op_a = RetractOp(
        object_id="object-A",
        target_revision=1,
        reason="debunked",
    )
    diff_a = StateDiff(
        diff_id="diff-retract-2",
        topic_id="test-topic",
        base_state_version=1,
        policy_version="v1",
        idempotency_key="key-retract-2",
        operations=[op_a],
    )
    diff_b = diff_a.model_copy(deep=True)
    assert isinstance(diff_b.operations[0], RetractOp)
    diff_b.operations[0].target_revision = 9

    with pytest.raises(AssertionError):
        assert_state_diff_equivalence(diff_a, diff_b)


def test_negative_mutation_create_revision_object_id() -> None:
    """Mutating CreateRevisionOp revision object ID causes StateDiff equivalence check to fail."""
    op = CreateRevisionOp(
        revision=CanonicalRevision(
            object_id="clm-orig",
            revision=1,
            kind=ObjectKind.CLAIM,
            topic_id="test-topic",
            validity=ValidityStatus.ACTIVE,
            confidence=ConfidenceLevel.MEDIUM,
            payload=ClaimPayload(
                claim_type=ClaimType.FACT,
                subject="Test Subject",
                statement="Test statement",
            ).model_dump(),
            search_text="Test statement",
        ),
        links=[],
    )
    diff_a = StateDiff(
        diff_id="diff-crev",
        topic_id="test-topic",
        base_state_version=0,
        policy_version="v1",
        idempotency_key="key-crev",
        operations=[op],
    )
    diff_b = diff_a.model_copy(deep=True)
    assert isinstance(diff_b.operations[0], CreateRevisionOp)
    diff_b.operations[0].revision.object_id = "clm-mutated"

    with pytest.raises(AssertionError):
        assert_state_diff_equivalence(diff_a, diff_b)


def test_negative_mutation_supersede_new_object() -> None:
    """Mutating SupersedeOp new_object_id causes StateDiff equivalence check to fail."""
    op = SupersedeOp(
        object_id="clm-old",
        old_revision=1,
        new_object_id="clm-new",
        reason="Replaced with newer evidence",
    )
    diff_a = StateDiff(
        diff_id="diff-sup",
        topic_id="test-topic",
        base_state_version=1,
        policy_version="v1",
        idempotency_key="key-sup",
        operations=[op],
    )
    diff_b = diff_a.model_copy(deep=True)
    assert isinstance(diff_b.operations[0], SupersedeOp)
    diff_b.operations[0].new_object_id = "clm-mutated"

    with pytest.raises(AssertionError):
        assert_state_diff_equivalence(diff_a, diff_b)


def test_negative_mutation_qa_duplicate_rule() -> None:
    """Duplicate checks for the same rule_id with different target/verdict are preserved and fail when mutated."""
    qa_data_a: dict[str, Any] = {
        "overall_verdict": "FAIL",
        "checks": [
            {
                "rule_id": "QA-SRC-01",
                "stage": "SOURCE",
                "verdict": "PASS",
                "target_id": "clm-1",
                "reason": "Passed citation check",
            },
            {
                "rule_id": "QA-SRC-01",
                "stage": "SOURCE",
                "verdict": "FAIL",
                "target_id": "clm-2",
                "reason": "Missing citation",
            },
        ],
    }
    qa_data_b: dict[str, Any] = copy.deepcopy(qa_data_a)
    # Mutate the second check to also PASS
    qa_data_b["checks"][1]["verdict"] = "PASS"
    qa_data_b["checks"][1]["reason"] = "Passed citation check"

    with pytest.raises(AssertionError):
        assert_qa_equivalence(qa_data_a, qa_data_b)


def test_negative_mutation_historical_revision(tmp_path: Path) -> None:
    """Mutating an older historical revision (e.g. revision 1 when revision 2 exists) causes equivalence check to fail."""
    ws_a = tmp_path / "ws_hist_a"
    ws_b = tmp_path / "ws_hist_b"
    init_workspace(ws_a, mode=WorkspaceMode.FIXTURE)

    auth = StateAuthority(ws_a)
    # Submit revision 1
    diff1 = StateDiff(
        diff_id="diff-hist-1",
        topic_id="default",
        base_state_version=0,
        policy_version="v1",
        idempotency_key="key-hist-1",
        operations=[
            CreateRevisionOp(
                revision=CanonicalRevision(
                    object_id="clm-hist-1",
                    revision=1,
                    kind=ObjectKind.CLAIM,
                    topic_id="default",
                    validity=ValidityStatus.ACTIVE,
                    confidence=ConfidenceLevel.LOW,
                    payload=ClaimPayload(
                        claim_type=ClaimType.FACT,
                        subject="Hist Subject v1",
                        statement="Initial statement v1",
                    ).model_dump(),
                    search_text="Initial statement v1",
                ),
                links=[],
            )
        ],
    )
    auth.submit_diff(diff1)

    # Submit revision 2
    diff2 = StateDiff(
        diff_id="diff-hist-2",
        topic_id="default",
        base_state_version=1,
        policy_version="v1",
        idempotency_key="key-hist-2",
        operations=[
            CreateRevisionOp(
                revision=CanonicalRevision(
                    object_id="clm-hist-1",
                    revision=2,
                    kind=ObjectKind.CLAIM,
                    topic_id="default",
                    validity=ValidityStatus.ACTIVE,
                    confidence=ConfidenceLevel.HIGH,
                    payload=ClaimPayload(
                        claim_type=ClaimType.FACT,
                        subject="Hist Subject v2",
                        statement="Refined statement v2",
                    ).model_dump(),
                    search_text="Refined statement v2",
                ),
                links=[],
            )
        ],
    )
    auth.submit_diff(diff2)
    auth.close()

    # Duplicate ws_a to ws_b and mutate HISTORICAL revision 1 (leaving current revision 2 intact)
    shutil.copytree(ws_a, ws_b)
    eng_b = create_sqlite_engine(ws_b / "state.sqlite3")
    sf_b = get_session_factory(eng_b)
    with sf_b() as session:
        r1 = (
            session.query(CanonicalRevisionModel)
            .filter(
                CanonicalRevisionModel.object_id == "clm-hist-1",
                CanonicalRevisionModel.revision == 1,
            )
            .first()
        )
        assert r1 is not None
        r1.confidence = ConfidenceLevel.HIGH.value
        session.commit()
    eng_b.dispose()

    with pytest.raises(AssertionError):
        assert_canonical_revisions_equivalence(ws_a, ws_b)
