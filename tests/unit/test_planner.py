"""Unit tests for ContractPlanner."""

import json
from pathlib import Path

from irh.application.ingest import ingest_manifest
from irh.application.planner import ContractPlanner
from irh.application.workspace import init_workspace
from irh.contracts.research import QuestionType, ResearchDepth
from irh.domain.common import WorkspaceMode
from irh.infrastructure.persistence.database import create_sqlite_engine, get_session_factory
from irh.infrastructure.persistence.models import ContractModel, RunModel, RunRecordModel


def test_plan_research_contract(temp_dir: Path) -> None:
    ws_path = temp_dir / "planner_ws"
    init_workspace(ws_path, mode=WorkspaceMode.OFFLINE)

    # Ingest a source to create snapshots
    data_dir = temp_dir / "data"
    data_dir.mkdir()
    (data_dir / "sample.txt").write_text(
        "ComputeCo-A releases next-gen chiplet with 2.5D packaging.", encoding="utf-8"
    )
    manifest = {
        "manifest_id": "m1",
        "sources": [
            {
                "path": "sample.txt",
                "source_type": "txt",
                "publisher": "ComputeCo-A",
                "canonical_locator": "https://example.com/chiplet",
                "identity_key": "comp:chiplet:1",
                "published_at": "2026-08-01",
            }
        ],
    }
    (data_dir / "source-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    ingest_manifest(ws_path, data_dir / "source-manifest.json")

    planner = ContractPlanner(ws_path)
    contract = planner.plan_contract(
        question="What packaging technology is used by ComputeCo-A?",
        question_type=QuestionType.FACTUAL,
        purpose="Verify chiplet packaging",
        depth=ResearchDepth.STANDARD,
    )

    assert contract.contract_id is not None
    assert contract.topic_id == "semiconductors-chips-memory"
    assert contract.base_state_version == 0
    assert len(contract.requirement_ids) >= 2
    assert len(contract.permitted_source_ids) == 1
    assert len(contract.permitted_artifact_hashes) >= 1
    assert contract.capabilities_required.simulated is False

    # Check persistence in database
    engine = create_sqlite_engine(ws_path / "state.sqlite3")
    session_factory = get_session_factory(engine)
    with session_factory() as session:
        c_row = session.get(ContractModel, (contract.contract_id, contract.version))
        assert c_row is not None
        assert c_row.payload_hash == contract.compute_hash()

        run = session.get(RunModel, contract.run_id)
        assert run is not None
        assert run.lifecycle == "READY"

        run_rec = session.query(RunRecordModel).filter_by(run_id=contract.run_id).first()
        assert run_rec is not None
        assert run_rec.record_kind == "research_contract"

    engine.dispose()
