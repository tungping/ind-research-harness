"""Fixed offline inputs: attributed interpretation is not an open-world fact."""

import json
from pathlib import Path

import pytest

from irh.application.ingest import ingest_manifest
from irh.application.planner import ContractPlanner
from irh.application.qa import QAEngine, QAVerdict
from irh.application.workspace import init_workspace
from irh.contracts.canonical import ClaimType, ConfidenceLevel
from irh.contracts.result import Citation, Completeness, ProposedClaim, ResultPackage
from irh.domain.common import WorkspaceMode


@pytest.mark.parametrize(
    ("claim_type", "quote", "bad_hash", "failure"),
    [
        (ClaimType.INTERPRETATION, "公司表示库存用于备货。", False, None),
        (ClaimType.SOURCE_STATEMENT, "公司表示库存用于备货。", False, None),
        (ClaimType.FACT, "公司表示库存用于备货。", False, "QA-SRC-07"),
        (ClaimType.INTERPRETATION, "不存在的引文", False, "QA-SRC-05"),
        (ClaimType.INTERPRETATION, "公司表示库存用于备货。", True, "QA-SRC-04"),
    ],
)
def test_attribution_preserves_quote_and_hash_gates(
    tmp_path: Path, claim_type: ClaimType, quote: str, bad_hash: bool, failure: str | None
) -> None:
    workspace = tmp_path / "workspace"
    init_workspace(workspace, mode=WorkspaceMode.OFFLINE)
    (tmp_path / "source.txt").write_text("公司表示库存用于备货。成因尚未确认。", encoding="utf-8")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "manifest_id": "src07-fixture",
                "sources": [
                    {
                        "path": "source.txt",
                        "source_type": "txt",
                        "publisher": "Fixture",
                        "canonical_locator": "https://example.invalid/fixture",
                        "identity_key": "src07",
                        "published_at": "2026-08-01",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    item = ingest_manifest(workspace, manifest).items[0]
    assert item.source_id and item.snapshot_id
    contract = ContractPlanner(workspace).plan_contract(question="库存成因是否已确认？")
    qa = QAEngine(workspace)
    try:
        from irh.infrastructure.persistence.models import SourceSnapshotModel

        with qa.session_factory() as session:
            snapshot = session.get(SourceSnapshotModel, item.snapshot_id)
            assert snapshot is not None
            text_hash = snapshot.normalized_hash
        result = ResultPackage(
            contract_id=contract.contract_id,
            contract_hash=contract.compute_hash(),
            run_id=contract.run_id,
            executor_id="offline-fixture",
            completeness=Completeness.COMPLETE,
            requirement_manifest=dict.fromkeys(contract.requirement_ids, "MET"),
            proposed_claims=[
                ProposedClaim(
                    claim_id="inventory-cause",
                    title="Interpretation",
                    claim_type=claim_type,
                    statement="公司表示库存用于备货，但该观点不能确认成因。",
                    confidence=ConfidenceLevel.MEDIUM,
                    citations=[
                        Citation(
                            source_id=item.source_id,
                            snapshot_id=item.snapshot_id,
                            locator="p.1",
                            text_hash="0" * 64 if bad_hash else text_hash,
                            quote=quote,
                        )
                    ],
                )
            ],
        )
        checks = []
        qa._stage2_source_verification(contract, result, checks, strict_artifact_binding=True)
        failures = {check.rule_id for check in checks if check.verdict == QAVerdict.FAIL}
        assert failures == ({failure} if failure else set())
        if failure is None:
            assert any(check.rule_id == "QA-SRC-00" for check in checks)
    finally:
        qa.close()
