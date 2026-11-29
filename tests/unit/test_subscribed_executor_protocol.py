"""Protocol and negative mutation tests for SubscribedAgentExecutor (P2)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from irh.contracts.canonical import (
    CanonicalRevision,
    ConfidenceLevel,
    ObjectKind,
    ValidityStatus,
)
from irh.contracts.context import ContextSlice
from irh.contracts.exchange import ExchangeFile, ExchangeKind, ExchangeManifest
from irh.contracts.research import BudgetRequirements, QuestionType, ResearchContract
from irh.infrastructure.executors.subscribed import (
    RESEARCH_RESULT_FIELDS,
    SubscribedAgentExecutor,
    SubscribedExecutorError,
)


def test_invoke_text_once_forces_exactly_one_subprocess_attempt() -> None:
    executor = SubscribedAgentExecutor(provider="codex")
    with patch.object(executor, "_invoke_cli", return_value=("raw response", 17)) as invoke:
        assert executor.invoke_text_once("frozen prompt", run_id="wp0-run-1") == "raw response"

    invoke.assert_called_once_with("frozen prompt", run_id="wp0-run-1", max_attempts=1)


def test_invoke_cli_binds_ledger_to_executor_workspace_before_spawn(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    ledger = MagicMock()
    ledger.acquire_call_slot.side_effect = SubscribedExecutorError("offline ledger guard")
    executor = SubscribedAgentExecutor(provider="codex", workspace_path=workspace)

    with patch(
        "irh.infrastructure.executors.subscribed.get_real_call_ledger",
        return_value=ledger,
    ) as get_ledger:
        with pytest.raises(SubscribedExecutorError, match="offline ledger guard"):
            executor._invoke_cli(
                "offline prompt",
                isolated_dir=tmp_path / "scratch",
                max_attempts=1,
                require_empty_cwd=True,
            )

    get_ledger.assert_called_once_with(workspace_path=workspace)


def test_record_text_parse_status_binds_ledger_to_executor_workspace(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    ledger = MagicMock()
    executor = SubscribedAgentExecutor(provider="codex", workspace_path=workspace)
    executor.last_invocation = {"call_id": "call-pce-1"}

    with patch(
        "irh.infrastructure.executors.subscribed.get_real_call_ledger",
        return_value=ledger,
    ) as get_ledger:
        executor.record_text_parse_status("INVALID_JSON", "strict parse failed")

    get_ledger.assert_called_once_with(workspace_path=workspace)
    ledger.record_parse_result.assert_called_once_with(
        "call-pce-1", "INVALID_JSON", "strict parse failed"
    )


def test_record_text_parse_status_uses_the_existing_attempt_ledger() -> None:
    executor = SubscribedAgentExecutor(provider="codex")
    with patch.object(executor, "_record_parse_status") as record:
        executor.record_text_parse_status("INVALID_JSON", "strict JSON parse failed")

    record.assert_called_once_with("INVALID_JSON", "strict JSON parse failed")


@pytest.fixture
def relay_bundle(tmp_path: Path) -> Path:
    bundle = tmp_path / "test_bundle"
    bundle.mkdir(parents=True, exist_ok=True)
    sources_dir = bundle / "sources"
    sources_dir.mkdir(parents=True, exist_ok=True)

    # 1. Source file
    source_text = "Samsung Foundry begins 2nm GAA volume ramp in 2026."
    source_bytes = source_text.encode("utf-8")
    source_hash = hashlib.sha256(source_bytes).hexdigest()
    (sources_dir / f"{source_hash}.bin").write_bytes(source_bytes)

    # 2. Context slice
    ctx = ContextSlice(
        topic_id="chips",
        base_state_version=1,
        evidence=[
            CanonicalRevision(
                object_id="ev-samsung-2nm",
                revision=1,
                kind=ObjectKind.EVIDENCE,
                topic_id="chips",
                validity=ValidityStatus.ACTIVE,
                confidence=ConfidenceLevel.HIGH,
                payload={
                    "snapshot_id": "snap-samsung-2nm",
                    "extracted_text": source_text,
                    "locator": "p.1",
                },
                search_text=source_text,
            )
        ],
    )
    (bundle / "context.json").write_text(ctx.model_dump_json(), encoding="utf-8")

    # 3. Contract
    contract = ResearchContract(
        contract_id="contract-test-p2",
        version=1,
        run_id="run-test-p2",
        topic_id="chips",
        base_state_version=1,
        policy_id="pol-default",
        question="What is Samsung GAA timeline?",
        question_type=QuestionType.FACTUAL,
        purpose="Verify Samsung roadmap",
        context=ctx,
        requirement_ids=["REQ-1"],
        budget=BudgetRequirements(max_external_calls=1),
        knowledge_cutoff="2026-09-01T00:00:00Z",
        permitted_source_ids=["src-samsung"],
        permitted_artifact_hashes=[source_hash],
    )
    (bundle / "contract.json").write_text(contract.model_dump_json(), encoding="utf-8")

    # Explicit source -> snapshot -> artifact binding.  Production relay
    # execution must not reconstruct this relationship from response text.
    binding = {
        "bindings": [
            {
                "source_id": "src-samsung",
                "snapshot_id": "snap-samsung-2nm",
                "raw_hash": source_hash,
                "normalized_hash": source_hash,
            }
        ]
    }
    binding_bytes = json.dumps(binding, sort_keys=True).encode("utf-8")
    (bundle / "source-bindings.json").write_bytes(binding_bytes)

    # 4. Manifest
    c_bytes = (bundle / "contract.json").read_bytes()
    ctx_bytes = (bundle / "context.json").read_bytes()
    manifest = ExchangeManifest(
        manifest_id="man-test-p2",
        exchange_kind=ExchangeKind.RESEARCH_EXPORT,
        contract_id=contract.contract_id,
        run_id=contract.run_id,
        files=[
            ExchangeFile(
                path="contract.json",
                sha256=hashlib.sha256(c_bytes).hexdigest(),
                byte_size=len(c_bytes),
                media_type="application/json",
            ),
            ExchangeFile(
                path="context.json",
                sha256=hashlib.sha256(ctx_bytes).hexdigest(),
                byte_size=len(ctx_bytes),
                media_type="application/json",
            ),
            ExchangeFile(
                path="source-bindings.json",
                sha256=hashlib.sha256(binding_bytes).hexdigest(),
                byte_size=len(binding_bytes),
                media_type="application/json",
            ),
            ExchangeFile(
                path=f"sources/{source_hash}.bin",
                sha256=source_hash,
                byte_size=len(source_bytes),
                media_type="application/octet-stream",
            ),
        ],
        permitted_artifacts=[source_hash],
        created_at="2026-09-01T00:00:00Z",
    )
    (bundle / "exchange-manifest.json").write_text(manifest.model_dump_json(), encoding="utf-8")

    return bundle


def _set_contract_attempt_budget(bundle: Path, attempts: int) -> None:
    contract_path = bundle / "contract.json"
    contract_data = json.loads(contract_path.read_text(encoding="utf-8"))
    contract_data["budget"]["max_external_calls"] = attempts
    contract_bytes = json.dumps(contract_data, separators=(",", ":")).encode("utf-8")
    contract_path.write_bytes(contract_bytes)

    manifest_path = bundle / "exchange-manifest.json"
    manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
    contract_file = next(
        entry for entry in manifest_data["files"] if entry["path"] == "contract.json"
    )
    contract_file["sha256"] = hashlib.sha256(contract_bytes).hexdigest()
    contract_file["byte_size"] = len(contract_bytes)
    manifest_path.write_text(json.dumps(manifest_data), encoding="utf-8")


def test_subscribed_executor_tampered_source_rejected(relay_bundle: Path) -> None:
    executor = SubscribedAgentExecutor(provider="codex")

    # Tamper with source file content
    source_files = list((relay_bundle / "sources").glob("*.bin"))
    assert len(source_files) == 1
    source_files[0].write_text("TAMPERED DATA", encoding="utf-8")

    with pytest.raises(SubscribedExecutorError, match="Byte size mismatch|SHA-256 mismatch"):
        executor.execute_relay_bundle(relay_bundle)


def test_subscribed_executor_missing_file_rejected(relay_bundle: Path) -> None:
    executor = SubscribedAgentExecutor(provider="codex")

    # Delete contract.json
    (relay_bundle / "contract.json").unlink()

    with pytest.raises(SubscribedExecutorError, match="Declared file does not exist on disk"):
        executor.execute_relay_bundle(relay_bundle)


def test_subscribed_executor_path_traversal_rejected(relay_bundle: Path) -> None:
    executor = SubscribedAgentExecutor(provider="codex")

    # Inject path traversal in manifest
    manifest_file = relay_bundle / "exchange-manifest.json"
    manifest_data = json.loads(manifest_file.read_text(encoding="utf-8"))
    manifest_data["files"].append(
        {
            "path": "../../../etc/passwd",
            "sha256": "0000000000000000000000000000000000000000000000000000000000000000",
            "byte_size": 100,
            "media_type": "text/plain",
        }
    )
    manifest_file.write_text(json.dumps(manifest_data), encoding="utf-8")

    with pytest.raises(
        SubscribedExecutorError, match="forbidden parent traversal|Invalid exchange-manifest"
    ):
        executor.execute_relay_bundle(relay_bundle)


def test_subscribed_executor_prompt_contains_inline_result_contract(relay_bundle: Path) -> None:
    """Headless providers receive the result schema without needing filesystem access."""
    executor = SubscribedAgentExecutor(provider="codex")
    prompts: list[str] = []

    def capture(
        prompt: str,
        run_id: str | None = None,
        isolated_dir: Path | None = None,
        max_attempts: int = 2,
    ) -> tuple[str, int | None]:
        prompts.append(prompt)
        raise SubscribedExecutorError("captured before provider invocation")

    executor._invoke_cli = capture  # type: ignore[method-assign]
    with pytest.raises(SubscribedExecutorError, match="captured before provider invocation"):
        executor.execute_relay_bundle(relay_bundle)

    assert len(prompts) == 1
    contract = ResearchContract.model_validate_json(
        (relay_bundle / "contract.json").read_text(encoding="utf-8")
    )
    assert '"contract_hash":' in prompts[0]
    assert '"proposed_claims":' in prompts[0]
    assert "The keys `claims` and `citation` are not valid" in prompts[0]
    assert "repeat every nested citation once" in prompts[0]
    assert "supported by that single source MUST use confidence" in prompts[0]
    assert "PERMITTED SOURCE BINDINGS" not in prompts[0]
    assert 'use "high" merely because a quote is verbatim' in prompts[0]
    assert f'"claim_id": "claim-{contract.run_id}-1"' in prompts[0]
    assert "unique across the" in prompts[0]
    assert "never reuse a generic `claim-1` across runs" in prompts[0]
    assert "Do not invoke tools, read files, or access the filesystem" in prompts[0]
    assert "Before writing the JSON, decompose the question" in prompts[0]
    assert "silent two-pass coverage check" in prompts[0]
    assert "separate answer units" in prompts[0]
    assert "not an answer outline or a cap on the number of claims" in prompts[0]
    assert "scope applies to the complete answer-bearing passage" in prompts[0]
    assert "For questions about a progression, evolution, product family" in prompts[0]
    assert "source-established" in prompts[0]
    assert "context needed to describe" in prompts[0]
    assert "preliminary\nstatus" in prompts[0]
    assert "Do not turn neighboring disclosures" in prompts[0]
    assert "one narrow claim per requested" in prompts[0]
    assert "scopes of branches that are part of the requested" in prompts[0]
    assert "answer unit and one citation per claim" in prompts[0]
    assert "every citation independently entails the complete statement" in prompts[0]
    assert "Do not HTML-decode" in prompts[0]
    assert "sibling\nbranches" in prompts[0]
    assert "claim-to-citation entailment audit" in prompts[0]
    assert "Leave the template's `usage.external_calls` value at 1" in prompts[0]
    assert "Do not add a contrast or" in prompts[0]
    assert "scoped additive" in prompts[0]
    assert "no preamble, analysis, markdown fences" in prompts[0]
    assert "raw internal double quote" in prompts[0]
    assert "complete object as JSON before returning it" in prompts[0]


def test_subscribed_executor_multi_source_prompt_lists_each_binding(relay_bundle: Path) -> None:
    """A dual-source contract must not claim that only one source is permitted."""
    extra_text = "SK hynix expands HBM4 capacity in 2026."
    extra_hash = hashlib.sha256(extra_text.encode("utf-8")).hexdigest()
    (relay_bundle / "sources" / f"{extra_hash}.bin").write_text(extra_text, encoding="utf-8")

    contract_path = relay_bundle / "contract.json"
    contract_data = json.loads(contract_path.read_text(encoding="utf-8"))
    samsung_hash = contract_data["permitted_artifact_hashes"][0]
    contract_data["permitted_source_ids"] = ["src-samsung", "src-hynix"]
    contract_data["permitted_artifact_hashes"] = [samsung_hash, extra_hash]
    contract_bytes = json.dumps(contract_data, separators=(",", ":")).encode("utf-8")
    contract_path.write_bytes(contract_bytes)

    bindings = {
        "bindings": [
            {
                "source_id": "src-samsung",
                "snapshot_id": "snap-samsung-2nm",
                "raw_hash": samsung_hash,
                "normalized_hash": samsung_hash,
            },
            {
                "source_id": "src-hynix",
                "snapshot_id": "snap-hynix-hbm4",
                "raw_hash": extra_hash,
                "normalized_hash": extra_hash,
            },
        ]
    }
    bindings_bytes = json.dumps(bindings, sort_keys=True).encode("utf-8")
    (relay_bundle / "source-bindings.json").write_bytes(bindings_bytes)

    manifest_path = relay_bundle / "exchange-manifest.json"
    manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
    for entry in manifest_data["files"]:
        if entry["path"] == "contract.json":
            entry["sha256"] = hashlib.sha256(contract_bytes).hexdigest()
            entry["byte_size"] = len(contract_bytes)
        elif entry["path"] == "source-bindings.json":
            entry["sha256"] = hashlib.sha256(bindings_bytes).hexdigest()
            entry["byte_size"] = len(bindings_bytes)
    manifest_data["files"].append(
        {
            "path": f"sources/{extra_hash}.bin",
            "sha256": extra_hash,
            "byte_size": len(extra_text.encode("utf-8")),
            "media_type": "application/octet-stream",
        }
    )
    manifest_data["permitted_artifacts"] = [samsung_hash, extra_hash]
    manifest_path.write_text(json.dumps(manifest_data), encoding="utf-8")

    executor = SubscribedAgentExecutor(provider="codex")
    prompts: list[str] = []

    def capture(
        prompt: str,
        run_id: str | None = None,
        isolated_dir: Path | None = None,
        max_attempts: int = 2,
    ) -> tuple[str, int | None]:
        prompts.append(prompt)
        raise SubscribedExecutorError("captured before provider invocation")

    executor._invoke_cli = capture  # type: ignore[method-assign]
    with pytest.raises(SubscribedExecutorError, match="captured before provider invocation"):
        executor.execute_relay_bundle(relay_bundle)

    assert len(prompts) == 1
    prompt = prompts[0]
    assert "PERMITTED SOURCE BINDINGS" in prompt
    assert (
        f"- source_id: src-samsung | snapshot_id: snap-samsung-2nm | text_hash: {samsung_hash}"
        in prompt
    )
    assert (
        f"- source_id: src-hynix | snapshot_id: snap-hynix-hbm4 | text_hash: {extra_hash}" in prompt
    )
    assert "provides 2 permitted sources" in prompt
    assert "provides one" not in prompt
    assert "SOURCE DOCUMENTS (one section per permitted source)" in prompt
    assert (
        f"SOURCE DOCUMENT [src-samsung] (snapshot_id: snap-samsung-2nm, artifact hash: {samsung_hash})"
        in prompt
    )
    assert (
        f"SOURCE DOCUMENT [src-hynix] (snapshot_id: snap-hynix-hbm4, artifact hash: {extra_hash})"
        in prompt
    )
    assert "never reuse another source's text_hash" in prompt
    assert "one\npermitted source" not in prompt
    assert "OPTIONAL CONTEXT SNAPSHOTS (context only; not a permitted citation source)" in prompt
    assert "OPTIONAL CONTEXT SNAPSHOT [snap-samsung-2nm]" not in prompt


def test_zero_external_call_contract_blocks_before_cli_invocation(relay_bundle: Path) -> None:
    _set_contract_attempt_budget(relay_bundle, 0)
    executor = SubscribedAgentExecutor(provider="codex")

    with patch.object(executor, "_invoke_cli") as invoke:
        with pytest.raises(SubscribedExecutorError, match="permits zero external calls"):
            executor.execute_relay_bundle(relay_bundle)

    invoke.assert_not_called()


def test_subscribed_executor_selects_later_complete_envelope_without_repair() -> None:
    executor = SubscribedAgentExecutor(provider="codex")
    envelope = {
        key: value
        for key, value in {
            "contract_id": "contract",
            "contract_hash": "hash",
            "run_id": "run",
            "executor_id": "codex-gpt-5.6-sol",
            "completeness": "COMPLETE",
            "requirement_manifest": {},
            "proposed_claims": [],
            "cited_sources": [],
            "usage": {},
            "simulated": False,
        }.items()
        if key in RESEARCH_RESULT_FIELDS
    }
    output = '{"claim_id":"partial-fragment"}\nProvider commentary\n' + json.dumps(envelope)

    assert executor._extract_json_payload(output, required_keys=RESEARCH_RESULT_FIELDS) == envelope


def test_subscribed_executor_does_not_repair_unescaped_inner_quote() -> None:
    executor = SubscribedAgentExecutor(provider="codex")

    with pytest.raises(SubscribedExecutorError, match="valid JSON"):
        executor._extract_json_payload('{"quote":"A raw "inner" quote"}', required_keys={"quote"})


def test_subscribed_executor_fabricated_quote_rejected(relay_bundle: Path) -> None:
    executor = SubscribedAgentExecutor(provider="codex")

    contract_obj = ResearchContract.model_validate_json(
        (relay_bundle / "contract.json").read_text(encoding="utf-8")
    )
    fake_model_output = json.dumps(
        {
            "contract_id": "contract-test-p2",
            "contract_hash": contract_obj.compute_hash(),
            "run_id": "run-test-p2",
            "executor_id": "codex-gpt-5.6-sol",
            "completeness": "COMPLETE",
            "requirement_manifest": {"REQ-1": "MET"},
            "failed_searches": [],
            "unmet_requirements": [],
            "proposed_theses": [],
            "proposed_claims": [
                {
                    "claim_id": "clm-1",
                    "title": "Fabricated Claim",
                    "statement": "Samsung cancels GAA completely.",
                    "claim_type": "fact",
                    "confidence": "high",
                    "citations": [
                        {
                            "source_id": "src-samsung",
                            "snapshot_id": "snap-samsung-2nm",
                            "locator": "doc",
                            "text_hash": "abc",
                            "quote": "This quote is entirely made up and not in source.",
                        }
                    ],
                }
            ],
            "proposed_evidence": [],
            "proposed_links": [],
            "falsifiers_identified": [],
            "questions_raised": [],
            "identified_gaps": [],
            "cited_sources": [],
            "usage": {"tokens_used": 100, "cost_usd": "0", "external_calls": 1},
            "simulated": False,
        }
    )

    with patch.object(executor, "_invoke_cli", return_value=(fake_model_output, 100)):
        with pytest.raises(
            SubscribedExecutorError, match="Model citation quote not found in permitted sources"
        ):
            executor.execute_relay_bundle(relay_bundle)


def _compliant_payload(relay_bundle: Path) -> dict[str, Any]:
    source_hash = next((relay_bundle / "sources").glob("*.bin")).stem
    contract = ResearchContract.model_validate_json(
        (relay_bundle / "contract.json").read_text(encoding="utf-8")
    )
    citation = {
        "source_id": "src-samsung",
        "snapshot_id": "snap-samsung-2nm",
        "locator": "p.1",
        "text_hash": source_hash,
        "quote": "Samsung Foundry begins 2nm GAA volume ramp in 2026.",
    }
    return {
        "contract_id": contract.contract_id,
        "contract_hash": contract.compute_hash(),
        "run_id": contract.run_id,
        "executor_id": "codex-gpt-5.6-sol",
        "completeness": "COMPLETE",
        "requirement_manifest": {"REQ-1": "MET"},
        "proposed_claims": [
            {
                "claim_id": "clm-samsung-gaa",
                "title": "Samsung 2nm GAA Production",
                "statement": "Samsung Foundry plans volume ramp of 2nm GAA in 2026.",
                "claim_type": "fact",
                "confidence": "medium",
                "citations": [citation],
            }
        ],
        "cited_sources": [citation.copy()],
        "usage": {"tokens_used": 100, "cost_usd": "0.00", "external_calls": 1},
        "simulated": False,
    }


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("source_id", "src-other", "Citation source_id"),
        ("snapshot_id", "snap-other", "Citation snapshot_id"),
        ("text_hash", "0" * 64, "Citation text_hash"),
        (
            "quote",
            "11111111-1111-1111-1111-111111111111",
            "UUID-shaped citation quotes",
        ),
        ("quote", "Samsung Foundry begins 2nm GAA volume ramp...", "quote not found"),
    ],
)
def test_subscribed_executor_rejects_unbound_or_non_verbatim_citation(
    relay_bundle: Path, field: str, value: str, message: str
) -> None:
    executor = SubscribedAgentExecutor(provider="codex")
    payload = _compliant_payload(relay_bundle)
    citation = payload["proposed_claims"][0]["citations"][0]
    citation[field] = value
    payload["cited_sources"] = [citation.copy()]

    with patch.object(executor, "_invoke_cli", return_value=(json.dumps(payload), 100)):
        with pytest.raises(SubscribedExecutorError, match=message):
            executor.execute_relay_bundle(relay_bundle)


def test_subscribed_executor_preserves_normal_verbatim_quote_without_repair(
    relay_bundle: Path,
) -> None:
    executor = SubscribedAgentExecutor(provider="codex")
    payload = _compliant_payload(relay_bundle)
    with patch.object(executor, "_invoke_cli", return_value=(json.dumps(payload), 100)):
        package, _ = executor.execute_relay_bundle(relay_bundle)

    assert (
        package.proposed_claims[0].citations[0].quote
        == "Samsung Foundry begins 2nm GAA volume ramp in 2026."
    )


def test_subscribed_executor_compliant_bundle_execution(relay_bundle: Path) -> None:
    executor = SubscribedAgentExecutor(provider="codex")
    source_hash = next((relay_bundle / "sources").glob("*.bin")).stem

    contract_obj = ResearchContract.model_validate_json(
        (relay_bundle / "contract.json").read_text(encoding="utf-8")
    )
    compliant_output = json.dumps(
        {
            "contract_id": "contract-test-p2",
            "contract_hash": contract_obj.compute_hash(),
            "run_id": "run-test-p2",
            "executor_id": "codex-gpt-5.6-sol",
            "completeness": "COMPLETE",
            "requirement_manifest": {"REQ-1": "MET"},
            "failed_searches": [],
            "unmet_requirements": [],
            "proposed_theses": [],
            "proposed_claims": [
                {
                    "claim_id": "clm-samsung-gaa",
                    "title": "Samsung 2nm GAA Production",
                    "statement": "Samsung Foundry plans volume ramp of 2nm GAA in 2026.",
                    "claim_type": "fact",
                    "confidence": "high",
                    "citations": [
                        {
                            "source_id": "src-samsung",
                            "snapshot_id": "snap-samsung-2nm",
                            "locator": "p.1",
                            "text_hash": source_hash,
                            "quote": "Samsung Foundry begins 2nm GAA volume ramp in 2026.",
                        }
                    ],
                }
            ],
            "proposed_evidence": [],
            "proposed_links": [],
            "falsifiers_identified": [],
            "questions_raised": [],
            "identified_gaps": [],
            "cited_sources": [
                {
                    "source_id": "src-samsung",
                    "snapshot_id": "snap-samsung-2nm",
                    "locator": "p.1",
                    "text_hash": source_hash,
                    "quote": "Samsung Foundry begins 2nm GAA volume ramp in 2026.",
                }
            ],
            "usage": {"tokens_used": 1250, "cost_usd": "0.00", "external_calls": 1},
            "simulated": False,
        }
    )

    with patch.object(executor, "_invoke_cli", return_value=(compliant_output, 1250)):
        pkg, evidence = executor.execute_relay_bundle(relay_bundle)

    assert pkg.simulated is False  # Must be real, NOT simulated
    assert pkg.contract_id == "contract-test-p2"
    assert len(pkg.proposed_claims) == 1
    assert pkg.proposed_claims[0].citations[0].snapshot_id == "snap-samsung-2nm"
    assert pkg.usage.cost_usd is None
    assert pkg.usage.tokens_used == 1250
    assert evidence["provider"] == "codex"
    assert evidence["simulated"] is False
    assert evidence["cost_usd"] is None
    assert evidence["provider_cost_status"] == "UNKNOWN"
    assert len(evidence["sources_verified"]) == 1


def test_subscribed_executor_reconciles_template_call_count_after_technical_retry(
    relay_bundle: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A provider's one-result template must not undercount a recorded retry."""
    import irh.infrastructure.executors.call_ledger as call_ledger

    monkeypatch.setenv("IRH_REAL_EXECUTION", "1")
    _set_contract_attempt_budget(relay_bundle, 2)
    ledger = call_ledger.RealCallLedger(max_calls=2, storage_path=tmp_path / "retry-ledger.json")
    monkeypatch.setattr(call_ledger, "_GLOBAL_CALL_LEDGER", ledger)
    executor = SubscribedAgentExecutor(provider="codex", isolated_dir=tmp_path / "scratch")

    payload = _compliant_payload(relay_bundle)
    payload["usage"]["tokens_used"] = None
    provider_output = json.dumps(payload)

    first = MagicMock()
    first.returncode = 1
    first.communicate.return_value = ("partial output", "run timed out")
    second = MagicMock()
    second.returncode = 0
    second.communicate.return_value = (provider_output, "")

    with patch("subprocess.Popen", side_effect=[first, second]):
        package, evidence = executor.execute_relay_bundle(relay_bundle)

    assert package.usage.external_calls == 2
    assert evidence["provider_reported_external_calls"] == 1
    assert evidence["observed_external_calls"] == 2
    assert [entry.status for entry in ledger.entries] == ["FAILED", "COMPLETED"]
    assert ledger.entries[0].parse_status == "TIMEOUT"
    assert ledger.entries[1].parse_status == "VALID_JSON"


def test_single_call_budget_blocks_protocol_retry_after_invalid_json(
    relay_bundle: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import irh.infrastructure.executors.call_ledger as call_ledger

    monkeypatch.setenv("IRH_REAL_EXECUTION", "1")
    ledger = call_ledger.RealCallLedger(max_calls=2, storage_path=tmp_path / "one-call-ledger.json")
    monkeypatch.setattr(call_ledger, "_GLOBAL_CALL_LEDGER", ledger)
    executor = SubscribedAgentExecutor(provider="codex", isolated_dir=tmp_path / "scratch")
    child_process = MagicMock()
    child_process.returncode = 0
    child_process.communicate.return_value = ("not valid JSON", "")

    with patch("subprocess.Popen", return_value=child_process) as child:
        with pytest.raises(SubscribedExecutorError, match="protocol retry is blocked"):
            executor.execute_relay_bundle(relay_bundle)

    child.assert_called_once()
    assert ledger.calls_count == 1
    assert ledger.entries[0].parse_status == "INVALID_JSON"


def test_subscribed_executor_mismatched_contract_id_rejected(relay_bundle: Path) -> None:
    executor = SubscribedAgentExecutor(provider="codex")
    fake = {
        "contract_id": "WRONG_CONTRACT",
        "run_id": "run-test-p2",
        "executor_id": "codex-test",
        "completeness": "COMPLETE",
        "proposed_claims": [],
    }
    with patch.object(executor, "_invoke_cli", return_value=(json.dumps(fake), 0)):
        with pytest.raises(
            SubscribedExecutorError, match="Returned contract_id 'WRONG_CONTRACT' does not match"
        ):
            executor.execute_relay_bundle(relay_bundle)


def test_subscribed_executor_mismatched_run_id_rejected(relay_bundle: Path) -> None:
    executor = SubscribedAgentExecutor(provider="codex")
    fake = {
        "contract_id": "contract-test-p2",
        "run_id": "STALE_RUN",
        "executor_id": "codex-test",
        "completeness": "COMPLETE",
        "proposed_claims": [],
    }
    with patch.object(executor, "_invoke_cli", return_value=(json.dumps(fake), 0)):
        with pytest.raises(
            SubscribedExecutorError, match="Returned run_id 'STALE_RUN' does not match"
        ):
            executor.execute_relay_bundle(relay_bundle)


def test_subscribed_executor_simulated_flag_rejected(relay_bundle: Path) -> None:
    executor = SubscribedAgentExecutor(provider="codex")
    fake = {
        "contract_id": "contract-test-p2",
        "run_id": "run-test-p2",
        "simulated": True,
        "executor_id": "codex-test",
        "completeness": "COMPLETE",
        "proposed_claims": [],
    }
    with patch.object(executor, "_invoke_cli", return_value=(json.dumps(fake), 0)):
        with pytest.raises(
            SubscribedExecutorError,
            match="received simulated=True response; real execution is required",
        ):
            executor.execute_relay_bundle(relay_bundle)


def test_subscribed_executor_reconciles_null_tokens_and_numeric_facts(
    relay_bundle: Path, tmp_path: Path
) -> None:
    executor = SubscribedAgentExecutor(
        provider="codex", model="gpt-5.6-sol", isolated_dir=tmp_path / "scratch"
    )
    payload = _compliant_payload(relay_bundle)
    payload["usage"]["tokens_used"] = None
    payload["proposed_claims"][0]["numeric_facts"] = None

    with patch.object(executor, "_invoke_cli", return_value=(json.dumps(payload), 62066)):
        pkg, _evidence = executor.execute_relay_bundle(relay_bundle)

    assert pkg.usage.tokens_used == 62066
    assert pkg.proposed_claims[0].numeric_facts == []

    # Explicit conflicting non-null model token count must still fail closed
    conflicting = _compliant_payload(relay_bundle)
    conflicting["usage"]["tokens_used"] = 999
    with patch.object(executor, "_invoke_cli", return_value=(json.dumps(conflicting), 62066)):
        with pytest.raises(
            SubscribedExecutorError,
            match="Provider tokens_used 999 does not match observed CLI usage 62066",
        ):
            executor.execute_relay_bundle(relay_bundle)


def test_stream_stderr_summarized_and_live_progress_forwarded() -> None:
    import subprocess
    import sys

    from irh.infrastructure.executors.capabilities import is_provider_unavailable_failure
    from irh.infrastructure.executors.subscribed import (
        _communicate_with_live_progress,
        _summarize_subprocess_stderr,
    )

    lines: list[str] = []
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys; print('[stream] reasoning=128 chars, content=0 chars (5.0s)', file=sys.stderr)",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    _stdout, stderr = _communicate_with_live_progress(
        proc, cmd=["python"], timeout_seconds=10, on_line=lines.append
    )
    assert any(line.startswith("[stream] reasoning=128 chars") for line in lines), lines
    assert "[stream] reasoning=128 chars" in stderr

    noisy_stderr = "\n".join(
        [
            "[stream] reasoning=100 chars, content=0 chars (1.0s)",
            "[stream] reasoning=200 chars, content=0 chars (2.0s)",
            "HTTP 504: Gateway Timeout",
        ]
    )
    summary = _summarize_subprocess_stderr(noisy_stderr)
    assert "HTTP 504: Gateway Timeout" in summary
    assert "[last progress] [stream] reasoning=200 chars" in summary
    assert "reasoning=100 chars" not in summary

    stream_only = "\n".join(f"[stream] reasoning={i * 10} chars" for i in range(1, 6))
    assert _summarize_subprocess_stderr(stream_only) == (
        "[stream] reasoning=40 chars\n[stream] reasoning=50 chars"
    )

    assert is_provider_unavailable_failure(
        "cline",
        'Cline HTTP API exited with code 1: HTTP 403: {"code":"ENTITLEMENT_ERROR","message":"User is not subscribed to required model plan"}',
    )
    assert not is_provider_unavailable_failure("cline", "HTTP 403: Forbidden")
