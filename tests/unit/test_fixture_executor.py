"""Unit tests for FixtureExecutor."""

import json
from pathlib import Path
from typing import Any

import pytest

from irh.contracts.context import ContextSlice
from irh.contracts.research import QuestionType, ResearchContract
from irh.infrastructure.executors.fixture import FixtureExecutor, FixtureExecutorError


def test_fixture_executor_binding_and_simulated_enforcement(temp_dir: Path) -> None:
    recorded = {
        "contract_id": "original-template-contract",
        "contract_hash": "dummy-hash",
        "run_id": "dummy-run",
        "executor_id": "fixture-model-v1",
        "completeness": "COMPLETE",
        "requirement_manifest": {"REQ-1": "MET"},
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
        "usage": {"tokens_used": 50, "cost_usd": "0", "external_calls": 0},
        "simulated": False,  # Should be forcefully overridden to True
    }

    fixture_file = temp_dir / "executor-result.json"
    fixture_file.write_text(json.dumps(recorded), encoding="utf-8")

    executor = FixtureExecutor(fixture_path=fixture_file)

    contract = ResearchContract(
        contract_id="contract-target-999",
        version=1,
        run_id="run-target-999",
        topic_id="test-topic",
        base_state_version=0,
        policy_id="pol-1",
        question="Is HBM supply constrained?",
        question_type=QuestionType.FACTUAL,
        purpose="Check HBM",
        context=ContextSlice(topic_id="test-topic", base_state_version=0),
        requirement_ids=["REQ-1"],
        knowledge_cutoff="2026-09-01T00:00:00Z",
    )

    result = executor.execute(contract)

    assert result.contract_id == "contract-target-999"
    assert result.run_id == "run-target-999"
    assert result.contract_hash == contract.compute_hash()
    assert result.simulated is True  # Immutable guardrail


def test_fixture_executor_invalid_payload(temp_dir: Path) -> None:
    bad_file = temp_dir / "bad.json"
    bad_file.write_text(json.dumps({"invalid": "payload"}), encoding="utf-8")

    executor = FixtureExecutor(fixture_path=bad_file)
    contract = ResearchContract(
        contract_id="c1",
        version=1,
        run_id="r1",
        topic_id="t1",
        base_state_version=0,
        policy_id="p1",
        question="q?",
        question_type=QuestionType.FACTUAL,
        purpose="test",
        context=ContextSlice(topic_id="t1", base_state_version=0),
        requirement_ids=["REQ-1"],
        knowledge_cutoff="2026-09-01T00:00:00Z",
    )

    with pytest.raises(FixtureExecutorError):
        executor.execute(contract)


@pytest.mark.parametrize(
    "mutation",
    [
        "none",
        "manifest_identity",
        "context",
        "undeclared_contract",
        "undeclared_source",
        "permitted_hash",
        "ambiguous_source",
        "wrong_quote",
        "wrong_snapshot",
        "duplicate_path",
    ],
)
def test_fixture_executor_execute_relay_bundle_success(temp_dir: Path, mutation: str) -> None:
    import hashlib

    from irh.contracts.canonical import (
        CanonicalRevision,
        EvidencePayload,
        ObjectKind,
        ValidityStatus,
    )
    from irh.contracts.exchange import ExchangeFile, ExchangeKind, ExchangeManifest

    bundle_dir = temp_dir / "bundle"
    bundle_dir.mkdir(parents=True)
    sources_dir = bundle_dir / "sources"
    sources_dir.mkdir()

    source_text = "Verified historical memory specification published in August 2026."
    source_bytes = source_text.encode("utf-8")
    src_hash = hashlib.sha256(source_bytes).hexdigest()
    (sources_dir / f"{src_hash}.bin").write_bytes(source_bytes)

    snap_id = "snap-test-past-01"
    ev_rev = CanonicalRevision(
        object_id="ev-test-1",
        revision=1,
        kind=ObjectKind.EVIDENCE,
        topic_id="t1",
        validity=ValidityStatus.ACTIVE,
        payload=EvidencePayload(
            snapshot_id=snap_id,
            locator="p.1",
            extracted_text=source_text,
        ).model_dump(),
        search_text=source_text,
    )
    context = ContextSlice(topic_id="t1", base_state_version=1, evidence=[ev_rev])
    (bundle_dir / "context.json").write_text(
        json.dumps(context.model_dump(mode="json"), indent=2), encoding="utf-8"
    )

    contract = ResearchContract(
        contract_id="contract-bundle-01",
        version=1,
        run_id="run-bundle-01",
        topic_id="t1",
        base_state_version=1,
        policy_id="p1",
        question="What is the memory standard?",
        question_type=QuestionType.FACTUAL,
        purpose="Testing relay bundle execution",
        context=context,
        requirement_ids=["REQ-MEM"],
        knowledge_cutoff="2026-09-01T00:00:00Z",
        permitted_artifact_hashes=[src_hash],
        permitted_source_ids=["src-test-01"],
    )
    (bundle_dir / "contract.json").write_text(contract.canonical_json(), encoding="utf-8")

    files = [
        ExchangeFile(
            path="contract.json",
            byte_size=len((bundle_dir / "contract.json").read_bytes()),
            sha256=hashlib.sha256((bundle_dir / "contract.json").read_bytes()).hexdigest(),
            media_type="application/json",
        ),
        ExchangeFile(
            path="context.json",
            byte_size=len((bundle_dir / "context.json").read_bytes()),
            sha256=hashlib.sha256((bundle_dir / "context.json").read_bytes()).hexdigest(),
            media_type="application/json",
        ),
        ExchangeFile(
            path=f"sources/{src_hash}.bin",
            byte_size=len(source_bytes),
            sha256=src_hash,
            media_type="application/octet-stream",
        ),
    ]
    manifest = ExchangeManifest(
        manifest_id="ex-man-01",
        exchange_kind=ExchangeKind.RESEARCH_EXPORT,
        protocol_version="1.0",
        run_id="run-bundle-01",
        contract_id="contract-bundle-01",
        files=files,
        permitted_artifacts=[src_hash],
        created_at="2026-09-01T00:00:00Z",
    )
    (bundle_dir / "exchange-manifest.json").write_text(manifest.canonical_json(), encoding="utf-8")

    recorded_response: dict[str, Any] = {
        "executor_id": "fixture-model",
        "completeness": "COMPLETE",
        "requirement_manifest": {},
        "failed_searches": [],
        "unmet_requirements": [],
        "proposed_claims": [
            {
                "claim_id": "clm-1",
                "title": "Claim 1",
                "statement": "Memory specification is verified.",
                "confidence": "high",
                "citations": [
                    {
                        "quote": "Verified historical memory specification",
                        "locator": "p.1",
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
        "usage": {"tokens_used": 10, "cost_usd": "0", "external_calls": 0},
    }

    if mutation == "manifest_identity":
        manifest.run_id = "another-run"
    elif mutation == "context":
        context.summary = "different context"
        data = context.model_dump_json().encode()
        (bundle_dir / "context.json").write_bytes(data)
        manifest.files[1].sha256 = hashlib.sha256(data).hexdigest()
        manifest.files[1].byte_size = len(data)
    elif mutation == "undeclared_contract":
        manifest.files = [f for f in manifest.files if f.path != "contract.json"]
    elif mutation == "undeclared_source":
        manifest.files = [f for f in manifest.files if not f.path.startswith("sources/")]
    elif mutation == "permitted_hash":
        data = source_bytes + b" extra"
        (sources_dir / f"{src_hash}.bin").write_bytes(data)
        manifest.files[2].sha256 = hashlib.sha256(data).hexdigest()
        manifest.files[2].byte_size = len(data)
    elif mutation == "ambiguous_source":
        contract.permitted_source_ids.append("src-other")
        data = contract.canonical_json().encode()
        (bundle_dir / "contract.json").write_bytes(data)
        manifest.files[0].sha256 = hashlib.sha256(data).hexdigest()
        manifest.files[0].byte_size = len(data)
    elif mutation == "duplicate_path":
        manifest.files.append(manifest.files[0])
    elif mutation in {"wrong_quote", "wrong_snapshot"}:
        # Source still matches, but the context snapshot must independently match too.
        if mutation == "wrong_quote":
            source_text = "VERIFIED HISTORICAL MEMORY SPECIFICATION"
        else:
            source_text = "published in August 2026."
        recorded_response["proposed_claims"][0]["citations"][0]["quote"] = source_text
        if mutation == "wrong_snapshot":
            context.evidence[0].payload["extracted_text"] = "unrelated evidence"
            contract.context = context
            for name, data in [
                ("context.json", context.model_dump_json().encode()),
                ("contract.json", contract.canonical_json().encode()),
            ]:
                (bundle_dir / name).write_bytes(data)
                entry = next(f for f in manifest.files if f.path == name)
                entry.sha256 = hashlib.sha256(data).hexdigest()
                entry.byte_size = len(data)
    (bundle_dir / "exchange-manifest.json").write_text(manifest.canonical_json())
    executor = FixtureExecutor(raw_data=recorded_response)
    if mutation != "none":
        with pytest.raises(
            FixtureExecutorError,
            match={
                "manifest_identity": "identity or permissions mismatch",
                "context": "does not match contract context",
                "undeclared_contract": "must declare contract.json",
                "undeclared_source": "zero source files",
                "permitted_hash": "does not match permitted hash",
                "ambiguous_source": "exactly one permitted source",
                "wrong_quote": "not found in any permitted source",
                "wrong_snapshot": "exactly one context snapshot",
                "duplicate_path": "Duplicate file paths",
            }[mutation],
        ):
            executor.execute_relay_bundle(bundle_dir)
        return
    pkg, evidence = executor.execute_relay_bundle(bundle_dir)

    assert pkg.contract_id == "contract-bundle-01"
    assert pkg.run_id == "run-bundle-01"
    assert pkg.simulated is True
    assert pkg.proposed_claims[0].citations[0].source_id == "src-test-01"
    assert pkg.proposed_claims[0].citations[0].snapshot_id == snap_id
    assert pkg.proposed_claims[0].citations[0].text_hash is not None
    assert evidence["bundle_manifest_hash"] is not None
    assert len(evidence["sources_verified"]) == 1
    assert evidence["sources_verified"][0]["sha256"] == src_hash


def test_fixture_executor_execute_relay_bundle_missing_source_fails(temp_dir: Path) -> None:
    import hashlib

    from irh.contracts.canonical import (
        CanonicalRevision,
        EvidencePayload,
        ObjectKind,
        ValidityStatus,
    )
    from irh.contracts.exchange import ExchangeFile, ExchangeKind, ExchangeManifest

    bundle_dir = temp_dir / "bundle_missing"
    bundle_dir.mkdir(parents=True)
    sources_dir = bundle_dir / "sources"
    sources_dir.mkdir()

    source_text = "Verified historical memory specification published in August 2026."
    source_bytes = source_text.encode("utf-8")
    src_hash = hashlib.sha256(source_bytes).hexdigest()

    ev_rev = CanonicalRevision(
        object_id="ev-test-1",
        revision=1,
        kind=ObjectKind.EVIDENCE,
        topic_id="t1",
        validity=ValidityStatus.ACTIVE,
        payload=EvidencePayload(
            snapshot_id="snap-1",
            locator="p.1",
            extracted_text=source_text,
        ).model_dump(),
        search_text=source_text,
    )
    context = ContextSlice(topic_id="t1", base_state_version=1, evidence=[ev_rev])
    (bundle_dir / "context.json").write_text(
        json.dumps(context.model_dump(mode="json"), indent=2), encoding="utf-8"
    )

    contract = ResearchContract(
        contract_id="contract-bundle-02",
        version=1,
        run_id="run-bundle-02",
        topic_id="t1",
        base_state_version=1,
        policy_id="p1",
        question="What is the memory standard?",
        question_type=QuestionType.FACTUAL,
        purpose="Testing relay bundle execution",
        context=context,
        requirement_ids=["REQ-MEM"],
        knowledge_cutoff="2026-09-01T00:00:00Z",
        permitted_artifact_hashes=[src_hash],
        permitted_source_ids=["src-test-01"],
    )
    (bundle_dir / "contract.json").write_text(contract.canonical_json(), encoding="utf-8")

    files = [
        ExchangeFile(
            path="contract.json",
            byte_size=len((bundle_dir / "contract.json").read_bytes()),
            sha256=hashlib.sha256((bundle_dir / "contract.json").read_bytes()).hexdigest(),
            media_type="application/json",
        ),
        ExchangeFile(
            path="context.json",
            byte_size=len((bundle_dir / "context.json").read_bytes()),
            sha256=hashlib.sha256((bundle_dir / "context.json").read_bytes()).hexdigest(),
            media_type="application/json",
        ),
        ExchangeFile(
            path=f"sources/{src_hash}.bin",
            byte_size=len(source_bytes),
            sha256=src_hash,
            media_type="application/octet-stream",
        ),
    ]
    manifest = ExchangeManifest(
        manifest_id="ex-man-02",
        exchange_kind=ExchangeKind.RESEARCH_EXPORT,
        protocol_version="1.0",
        run_id="run-bundle-02",
        contract_id="contract-bundle-02",
        files=files,
        permitted_artifacts=[src_hash],
        created_at="2026-09-01T00:00:00Z",
    )
    (bundle_dir / "exchange-manifest.json").write_text(manifest.canonical_json(), encoding="utf-8")

    # Do NOT write sources/{src_hash}.bin -> simulate missing exported source
    executor = FixtureExecutor(raw_data={"proposed_claims": []})
    with pytest.raises(FixtureExecutorError, match="does not exist on disk"):
        executor.execute_relay_bundle(bundle_dir)


def test_fixture_executor_execute_relay_bundle_tampered_source_fails(temp_dir: Path) -> None:
    import hashlib

    from irh.contracts.canonical import (
        CanonicalRevision,
        EvidencePayload,
        ObjectKind,
        ValidityStatus,
    )
    from irh.contracts.exchange import ExchangeFile, ExchangeKind, ExchangeManifest

    bundle_dir = temp_dir / "bundle_tampered"
    bundle_dir.mkdir(parents=True)
    sources_dir = bundle_dir / "sources"
    sources_dir.mkdir()

    source_text = "Verified historical memory specification published in August 2026."
    source_bytes = source_text.encode("utf-8")
    src_hash = hashlib.sha256(source_bytes).hexdigest()
    # Tamper the written source content so hash doesn't match manifest
    (sources_dir / f"{src_hash}.bin").write_bytes(source_bytes + b"_tampered")

    ev_rev = CanonicalRevision(
        object_id="ev-test-1",
        revision=1,
        kind=ObjectKind.EVIDENCE,
        topic_id="t1",
        validity=ValidityStatus.ACTIVE,
        payload=EvidencePayload(
            snapshot_id="snap-1",
            locator="p.1",
            extracted_text=source_text,
        ).model_dump(),
        search_text=source_text,
    )
    context = ContextSlice(topic_id="t1", base_state_version=1, evidence=[ev_rev])
    (bundle_dir / "context.json").write_text(
        json.dumps(context.model_dump(mode="json"), indent=2), encoding="utf-8"
    )

    contract = ResearchContract(
        contract_id="contract-bundle-03",
        version=1,
        run_id="run-bundle-03",
        topic_id="t1",
        base_state_version=1,
        policy_id="p1",
        question="What is the memory standard?",
        question_type=QuestionType.FACTUAL,
        purpose="Testing relay bundle execution",
        context=context,
        requirement_ids=["REQ-MEM"],
        knowledge_cutoff="2026-09-01T00:00:00Z",
        permitted_artifact_hashes=[src_hash],
        permitted_source_ids=["src-test-01"],
    )
    (bundle_dir / "contract.json").write_text(contract.canonical_json(), encoding="utf-8")

    files = [
        ExchangeFile(
            path="contract.json",
            byte_size=len((bundle_dir / "contract.json").read_bytes()),
            sha256=hashlib.sha256((bundle_dir / "contract.json").read_bytes()).hexdigest(),
            media_type="application/json",
        ),
        ExchangeFile(
            path="context.json",
            byte_size=len((bundle_dir / "context.json").read_bytes()),
            sha256=hashlib.sha256((bundle_dir / "context.json").read_bytes()).hexdigest(),
            media_type="application/json",
        ),
        ExchangeFile(
            path=f"sources/{src_hash}.bin",
            byte_size=len(source_bytes),
            sha256=src_hash,
            media_type="application/octet-stream",
        ),
    ]
    manifest = ExchangeManifest(
        manifest_id="ex-man-03",
        exchange_kind=ExchangeKind.RESEARCH_EXPORT,
        protocol_version="1.0",
        run_id="run-bundle-03",
        contract_id="contract-bundle-03",
        files=files,
        permitted_artifacts=[src_hash],
        created_at="2026-09-01T00:00:00Z",
    )
    (bundle_dir / "exchange-manifest.json").write_text(manifest.canonical_json(), encoding="utf-8")

    executor = FixtureExecutor(raw_data={"proposed_claims": []})
    with pytest.raises(FixtureExecutorError, match="mismatch for exchange file"):
        executor.execute_relay_bundle(bundle_dir)
