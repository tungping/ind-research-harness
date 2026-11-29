"""Integration tests for ControlledRunner state machine and lifecycle progression."""

import json
from pathlib import Path

from irh.application.ingest import ingest_manifest
from irh.application.runner import ControlledRunner
from irh.application.workspace import init_workspace
from irh.contracts.research import QuestionType
from irh.domain.common import WorkspaceMode
from irh.infrastructure.executors.fixture import FixtureExecutor
from irh.infrastructure.persistence.database import create_sqlite_engine, get_session_factory
from irh.infrastructure.persistence.models import CanonicalRevisionModel, WorkspaceMetaModel


def test_runner_full_lifecycle_committed_fixture(temp_dir: Path) -> None:
    ws_path = temp_dir / "runner_ws"
    # Fixture mode allows simulated result commits
    init_workspace(ws_path, mode=WorkspaceMode.FIXTURE)

    # Ingest document
    data_dir = temp_dir / "data"
    data_dir.mkdir()
    (data_dir / "doc.txt").write_text(
        "HBM3e memory bandwidth reaches 1.2 TB/s per stack.", encoding="utf-8"
    )
    manifest = {
        "manifest_id": "m-runner",
        "sources": [
            {
                "path": "doc.txt",
                "source_type": "txt",
                "publisher": "MemoryCo-B",
                "canonical_locator": "https://example.com/hbm3e",
                "identity_key": "mem:hbm3e:bandwidth",
                "published_at": "2026-08-01",
            }
        ],
    }
    (data_dir / "source-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    ingest_res = ingest_manifest(ws_path, data_dir / "source-manifest.json")
    item = ingest_res.items[0]

    runner = ControlledRunner(ws_path)
    run_id, contract = runner.create_run(
        question="What is the bandwidth of HBM3e?",
        question_type=QuestionType.FACTUAL,
    )

    # 1. First execution without executor enters WAITING (HUMAN_RELAY)
    waiting_run = runner.execute_run(run_id=run_id)
    assert waiting_run.lifecycle == "WAITING"
    assert waiting_run.wait_reason == "HUMAN_RELAY"

    # 2. Provide recorded fixture result
    recorded_result = {
        "contract_id": contract.contract_id,
        "contract_hash": contract.compute_hash(),
        "run_id": run_id,
        "executor_id": "fixture-hbm-exec",
        "completeness": "COMPLETE",
        "requirement_manifest": dict.fromkeys(contract.requirement_ids, "MET"),
        "failed_searches": [],
        "unmet_requirements": [],
        "proposed_theses": [],
        "proposed_claims": [
            {
                "claim_id": "clm-hbm3e-bw",
                "title": "HBM3e Bandwidth",
                "statement": "HBM3e memory bandwidth reaches 1.2 TB/s per stack",
                "confidence": "medium",
                "citations": [
                    {
                        "source_id": item.source_id,
                        "snapshot_id": item.snapshot_id,
                        "locator": "p.1",
                        "text_hash": "dummy",
                        "quote": "HBM3e memory bandwidth reaches 1.2 TB/s per stack",
                    }
                ],
                "numeric_facts": [],
            }
        ],
        "proposed_evidence": [],
        "proposed_links": [],
        "falsifiers_identified": [],
        "questions_raised": [],
        "identified_gaps": [],
        "cited_sources": [],
        "usage": {"tokens_used": 100, "cost_usd": "0", "external_calls": 0},
        "simulated": True,
    }

    executor = FixtureExecutor(raw_data=recorded_result)
    finished_run = runner.execute_run(run_id=run_id, executor=executor)
    runner.close()

    assert finished_run.lifecycle == "FINISHED"
    assert finished_run.resolution == "COMMITTED"
    assert finished_run.commit_disposition == "committed"
    assert finished_run.checkpoint_version == 1

    # Verify state version advanced and revision committed
    engine = create_sqlite_engine(ws_path / "state.sqlite3")
    session_factory = get_session_factory(engine)
    with session_factory() as session:
        meta = session.query(WorkspaceMetaModel).first()
        assert meta is not None
        assert meta.state_version == 1

        rev = session.query(CanonicalRevisionModel).filter_by(object_id="clm-hbm3e-bw").first()
        assert rev is not None
        payload = json.loads(rev.payload_json)
        assert payload["statement"] == "HBM3e memory bandwidth reaches 1.2 TB/s per stack"
    engine.dispose()


def test_runner_rejects_simulated_in_offline_workspace(temp_dir: Path) -> None:
    ws_path = temp_dir / "runner_ws_offline"
    init_workspace(ws_path, mode=WorkspaceMode.OFFLINE)  # Non-fixture workspace

    runner = ControlledRunner(ws_path)
    run_id, contract = runner.create_run(question="Q?", question_type=QuestionType.FACTUAL)

    recorded_result = {
        "contract_id": contract.contract_id,
        "contract_hash": contract.compute_hash(),
        "run_id": run_id,
        "executor_id": "fixture-exec",
        "completeness": "COMPLETE",
        "requirement_manifest": dict.fromkeys(contract.requirement_ids, "MET"),
        "failed_searches": [],
        "unmet_requirements": [],
        "proposed_theses": [],
        "proposed_claims": [],
        "proposed_evidence": [],
        "proposed_links": [],
        "falsifiers_identified": [],
        "questions_raised": [],
        "identified_gaps": [],
        "cited_sources": [],
        "usage": {"tokens_used": 10, "cost_usd": "0", "external_calls": 0},
        "simulated": True,  # Simulated in offline workspace
    }

    executor = FixtureExecutor(raw_data=recorded_result)
    run = runner.execute_run(run_id=run_id, executor=executor)
    runner.close()

    assert run.lifecycle == "FINISHED"
    assert run.resolution == "REJECTED"
    assert run.commit_disposition == "REJECTED"
