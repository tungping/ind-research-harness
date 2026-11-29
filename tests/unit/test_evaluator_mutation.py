"""Unit tests verifying evaluator mutation failures: negative tests for R1."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

from irh.application.budget import BudgetService
from irh.application.evaluator import AcceptanceEvaluator


def test_a20_fails_when_report_artifact_missing(tmp_path: Path) -> None:
    """Mutating A20 by deleting report artifact or skipping report must cause A20 to FAIL."""
    src_case = Path("tests/fixtures/acceptance/A20")
    mutated_suite = tmp_path / "suite"
    mutated_case = mutated_suite / "A20"
    shutil.copytree(src_case, mutated_case)

    out_dir = tmp_path / "eval_out"
    evaluator = AcceptanceEvaluator(suite_dir=mutated_suite, output_dir=out_dir)

    # We evaluate and verify normal pass first
    res = evaluator._evaluate_single_case(mutated_case, out_dir / "ws_normal")
    assert res.status == "PASS"

    # Now mutate: monkeypatch ReportService to fail report build

    from irh.application.reporting import ReportService

    with patch.object(
        ReportService,
        "build_pulse_report",
        side_effect=RuntimeError("Simulated report build failure"),
    ):
        res_mut = evaluator._evaluate_single_case(mutated_case, out_dir / "ws_mutated")
        assert res_mut.status == "FAIL"
        assert any(
            "REPORT-RETRACT-01" in r or "Execution error" in r for r in res_mut.failure_reasons
        )


def test_a04_fails_when_dual_snapshot_omitted(tmp_path: Path) -> None:
    """Mutating A04 so that only 1 snapshot exists must cause A04 to FAIL."""
    src_case = Path("tests/fixtures/acceptance/A04")
    mutated_suite = tmp_path / "suite"
    mutated_case = mutated_suite / "A04"
    shutil.copytree(src_case, mutated_case)

    out_dir = tmp_path / "eval_out"
    evaluator = AcceptanceEvaluator(suite_dir=mutated_suite, output_dir=out_dir)

    from irh.application.ingest import ingest_manifest

    call_count = 0
    orig_ingest = ingest_manifest

    def failing_second_ingest(ws_path: Path, manifest_path: Path, clock: Any = None) -> Any:
        nonlocal call_count
        call_count += 1
        if call_count >= 2:
            raise RuntimeError("Simulated second snapshot omission")
        return orig_ingest(ws_path, manifest_path, clock=clock)

    with patch("irh.application.evaluator.ingest_manifest", failing_second_ingest):
        res_mut = evaluator._evaluate_single_case(mutated_case, out_dir / "ws_mutated")
        assert res_mut.status == "FAIL"
        assert any(
            "Execution error" in r or "Simulated second snapshot" in r
            for r in res_mut.failure_reasons
        )


def test_a16_fails_when_thesis_altered(tmp_path: Path) -> None:
    """Mutating A16 so that thesis statement is changed when adding evidence must cause A16 to FAIL."""
    src_case = Path("tests/fixtures/acceptance/A16")
    mutated_suite = tmp_path / "suite"
    mutated_case = mutated_suite / "A16"
    shutil.copytree(src_case, mutated_case)

    out_dir = tmp_path / "eval_out"
    evaluator = AcceptanceEvaluator(suite_dir=mutated_suite, output_dir=out_dir)

    # Patch StateAuthority.get_current_state in cycle 2 to simulate altered thesis
    from irh.application.state_authority import StateAuthority

    orig_get_state = StateAuthority.get_current_state

    call_count = 0

    def mock_get_current_state(self: Any) -> list[Any]:
        objs: list[Any] = orig_get_state(self)
        nonlocal call_count
        call_count += 1
        if call_count >= 2:
            for o in objs:
                if o.object_id == "ths-a16":
                    # Mutate statement
                    o.payload["statement"] = "Tampered statement"
        return objs

    with patch.object(StateAuthority, "get_current_state", mock_get_current_state):
        res_mut = evaluator._evaluate_single_case(mutated_case, out_dir / "ws_mutated")
        assert res_mut.status == "FAIL"
        assert any("Thesis statement changed unexpectedly" in r for r in res_mut.failure_reasons)


def test_a10_fails_when_lock_contention_not_triggered(tmp_path: Path) -> None:
    """Mutating A10 so that no lock contention is caught must cause A10 to FAIL."""
    src_case = Path("tests/fixtures/acceptance/A10")
    mutated_suite = tmp_path / "suite"
    mutated_case = mutated_suite / "A10"
    shutil.copytree(src_case, mutated_case)

    out_dir = tmp_path / "eval_out"
    evaluator = AcceptanceEvaluator(suite_dir=mutated_suite, output_dir=out_dir)

    import subprocess
    from subprocess import CompletedProcess

    real_run = subprocess.run

    def mock_run(args: Any, **kwargs: Any) -> Any:
        res = real_run(args, **kwargs)
        return CompletedProcess(args=res.args, returncode=0, stdout=res.stdout, stderr=res.stderr)

    with patch("subprocess.run", mock_run):
        res_mut = evaluator._evaluate_single_case(mutated_case, out_dir / "ws_mutated")
        assert res_mut.status == "FAIL"
        assert any(
            "Contender process expected exit code 22" in r or "WORKSPACE_BUSY" in r
            for r in res_mut.failure_reasons
        )


def test_a14_fails_when_external_calls_exceeded(tmp_path: Path) -> None:
    """Mutating A14 so that external calls occur must cause A14 to FAIL."""
    src_case = Path("tests/fixtures/acceptance/A14")
    mutated_suite = tmp_path / "suite"
    mutated_case = mutated_suite / "A14"
    shutil.copytree(src_case, mutated_case)

    # Mutate result.json to have external_calls > 0
    res_file = mutated_case / "recorded-execution" / "result.json"
    res_data = json.loads(res_file.read_text(encoding="utf-8"))
    res_data["usage"]["external_calls"] = 5
    res_file.write_text(json.dumps(res_data), encoding="utf-8")

    out_dir = tmp_path / "eval_out"
    evaluator = AcceptanceEvaluator(suite_dir=mutated_suite, output_dir=out_dir)
    res_mut = evaluator._evaluate_single_case(mutated_case, out_dir / "ws_mutated")

    assert res_mut.status == "FAIL"
    assert any(
        "Injection triggered unexpected external calls" in r or "QA-PKG-03" in r
        for r in res_mut.failure_reasons
    )


def test_a19_fails_when_restored_db_integrity_corrupted(tmp_path: Path) -> None:
    """Mutating A19 so that restored database is corrupted must cause A19 to FAIL."""
    src_case = Path("tests/fixtures/acceptance/A19")
    mutated_suite = tmp_path / "suite"
    mutated_case = mutated_suite / "A19"
    shutil.copytree(src_case, mutated_case)

    out_dir = tmp_path / "eval_out"
    evaluator = AcceptanceEvaluator(suite_dir=mutated_suite, output_dir=out_dir)

    # Corrupt restore_workspace by corrupting the restored file
    from irh.application.restore import restore_workspace

    real_restore = restore_workspace

    def corrupting_restore(backup_dir: Path, restore_dir: Path) -> None:
        real_restore(backup_dir, restore_dir)
        # corrupt the restored db header
        with open(restore_dir / "state.sqlite3", "r+b") as f:
            f.seek(16)
            f.write(b"CORRUPT_BYTES_XYZ")

    with patch("irh.application.evaluator.restore_workspace", corrupting_restore):
        res_mut = evaluator._evaluate_single_case(mutated_case, out_dir / "ws_mutated")
        assert res_mut.status == "FAIL"
        assert any(
            "Restored DB integrity error" in r or "Execution error" in r
            for r in res_mut.failure_reasons
        )


def test_a07_fails_when_counter_evidence_omitted(tmp_path: Path) -> None:
    """Mutating A07 so that ContextBuilder drops counter-evidence must cause A07 to FAIL."""
    src_case = Path("tests/fixtures/acceptance/A07")
    mutated_suite = tmp_path / "suite"
    mutated_case = mutated_suite / "A07"
    shutil.copytree(src_case, mutated_case)

    out_dir = tmp_path / "eval_out"
    evaluator = AcceptanceEvaluator(suite_dir=mutated_suite, output_dir=out_dir)

    from irh.application import evaluator as eval_mod

    orig_build_context = eval_mod.build_context_slice  # type: ignore[attr-defined]

    def mock_build_context(
        workspace_path: Path, topic_id: str | None = None, max_items: int = 100, **kwargs: Any
    ) -> Any:
        ctx = orig_build_context(workspace_path, topic_id=topic_id, max_items=max_items, **kwargs)
        # Drop counter-evidence from claims
        ctx = ctx.model_copy(update={"claims": [c for c in ctx.claims if "cnt" not in c.object_id]})
        return ctx

    with patch.object(eval_mod, "build_context_slice", mock_build_context):
        res_mut = evaluator._evaluate_single_case(mutated_case, out_dir / "ws_mutated")
        assert res_mut.status == "FAIL"
        assert any("Counter-evidence" in r for r in res_mut.failure_reasons)


def test_a08_fails_when_cascade_skipped(tmp_path: Path) -> None:
    """Mutating A08 so that downstream dependency invalidation is skipped must cause A08 to FAIL."""
    src_case = Path("tests/fixtures/acceptance/A08")
    mutated_suite = tmp_path / "suite"
    mutated_case = mutated_suite / "A08"
    shutil.copytree(src_case, mutated_case)

    out_dir = tmp_path / "eval_out"
    evaluator = AcceptanceEvaluator(suite_dir=mutated_suite, output_dir=out_dir)

    from irh.application.state_authority import StateAuthority
    from irh.contracts.diff import StateDiff

    orig_closure = StateAuthority.compute_retraction_closure

    def mock_broken_closure(self: Any, target_object_id: str, reason: str) -> StateDiff:
        full_diff = orig_closure(self, target_object_id, reason)
        # Drop operations invalidating dependents (only keep root target)
        only_root_ops = [
            op
            for op in full_diff.operations
            if (
                getattr(op, "object_id", None) == target_object_id
                or getattr(getattr(op, "revision", None), "object_id", None) == target_object_id
            )
        ]
        return full_diff.model_copy(update={"operations": only_root_ops})

    with patch.object(StateAuthority, "compute_retraction_closure", mock_broken_closure):
        res_mut = evaluator._evaluate_single_case(mutated_case, out_dir / "ws_mutated")
        assert res_mut.status == "FAIL"
        assert any("Dependent thesis" in r or "NEEDS_REVIEW" in r for r in res_mut.failure_reasons)


def test_a11_fails_when_transitive_dependency_not_pruned(tmp_path: Path) -> None:
    """Mutating A11 so that transitive dependency is not excluded must cause A11 to FAIL."""
    src_case = Path("tests/fixtures/acceptance/A11")
    mutated_suite = tmp_path / "suite"
    mutated_case = mutated_suite / "A11"
    shutil.copytree(src_case, mutated_case)

    out_dir = tmp_path / "eval_out"
    evaluator = AcceptanceEvaluator(suite_dir=mutated_suite, output_dir=out_dir)

    from irh.application import evaluator as eval_mod

    orig_clean = eval_mod.extract_clean_subset  # type: ignore[attr-defined]

    def mock_broken_clean(
        result: Any, failed_target_ids: Any = None, qa_report: Any = None
    ) -> tuple[Any, dict[str, str]]:
        clean_pkg, exclusions = orig_clean(
            result, failed_target_ids=failed_target_ids, qa_report=qa_report
        )
        # Drop transitive exclusion record
        exclusions.pop("clm-a11-dep", None)
        return clean_pkg, exclusions

    with patch.object(eval_mod, "extract_clean_subset", mock_broken_clean):
        res_mut = evaluator._evaluate_single_case(mutated_case, out_dir / "ws_mutated")
        assert res_mut.status == "FAIL"
        assert any("clm-a11-dep" in r for r in res_mut.failure_reasons)


def test_a12_fails_when_budget_leak_permitted(tmp_path: Path) -> None:
    """Mutating A12 so that budget enforcement fails to block calls must cause A12 to FAIL."""
    src_case = Path("tests/fixtures/acceptance/A12")
    mutated_suite = tmp_path / "suite"
    mutated_case = mutated_suite / "A12"
    shutil.copytree(src_case, mutated_case)

    out_dir = tmp_path / "eval_out"
    evaluator = AcceptanceEvaluator(suite_dir=mutated_suite, output_dir=out_dir)

    # Make reserve never raise BudgetExceededError
    with patch.object(
        BudgetService, "reserve", return_value=MagicMock(reservation_id="res-leaked")
    ):
        res_mut = evaluator._evaluate_single_case(mutated_case, out_dir / "ws_mutated")
        assert res_mut.status == "FAIL"
        assert any(
            "Zero-call budget limit" in r
            or "BudgetService failed to raise BudgetExceededError" in r
            for r in res_mut.failure_reasons
        )


def test_a17_fails_when_extrapolation_unflagged(tmp_path: Path) -> None:
    """Mutating A17 so that QA accepts extrapolation without calculation basis must cause A17 to FAIL."""
    src_case = Path("tests/fixtures/acceptance/A17")
    mutated_suite = tmp_path / "suite"
    mutated_case = mutated_suite / "A17"
    shutil.copytree(src_case, mutated_case)

    out_dir = tmp_path / "eval_out"
    evaluator = AcceptanceEvaluator(suite_dir=mutated_suite, output_dir=out_dir)

    from irh.application.qa import QACheckItem, QAEngine, QAReport, QAVerdict

    orig_evaluate = QAEngine.evaluate

    def mock_passing_qa(
        self: Any, contract: Any, result: Any, review_result: Any = None
    ) -> QAReport:
        rep = orig_evaluate(self, contract, result, review_result=review_result)
        # Turn FAIL into PASS for QA-NUM-01
        new_checks = [
            QACheckItem(
                rule_id=c.rule_id,
                stage=c.stage,
                target_id=c.target_id,
                verdict=QAVerdict.PASS,
                reason="Mutated pass",
            )
            if c.rule_id == "QA-NUM-01"
            else c
            for c in rep.checks
        ]
        return rep.model_copy(update={"checks": new_checks})

    with patch.object(QAEngine, "evaluate", mock_passing_qa):
        res_mut = evaluator._evaluate_single_case(mutated_case, out_dir / "ws_mutated")
        assert res_mut.status == "FAIL"
        assert any("QA-NUM-01" in r for r in res_mut.failure_reasons)


def test_a19_fails_when_manifest_hash_tampered(tmp_path: Path) -> None:
    """Mutating A19 so that backup manifest has tampered hash must cause A19 to FAIL."""
    src_case = Path("tests/fixtures/acceptance/A19")
    mutated_suite = tmp_path / "suite"
    mutated_case = mutated_suite / "A19"
    shutil.copytree(src_case, mutated_case)

    out_dir = tmp_path / "eval_out"
    evaluator = AcceptanceEvaluator(suite_dir=mutated_suite, output_dir=out_dir)

    from irh.application import evaluator as eval_mod

    orig_backup = eval_mod.backup_workspace  # type: ignore[attr-defined]

    def tamper_backup_manifest(workspace_path: Path, output_dir: Path, **kwargs: Any) -> Any:
        manifest = orig_backup(workspace_path, output_dir, **kwargs)
        manifest_path = output_dir / "backup-manifest.json"
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        data["database"]["sha256"] = "0" * 64  # Tamper sha256
        manifest_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        return manifest

    with patch.object(eval_mod, "backup_workspace", tamper_backup_manifest):
        res_mut = evaluator._evaluate_single_case(mutated_case, out_dir / "ws_mutated")
        assert res_mut.status == "FAIL"
        assert any(
            "Execution error" in r or "Hash mismatch" in r or "integrity" in r
            for r in res_mut.failure_reasons
        )


def test_a07_fails_when_result_counter_evidence_omitted(tmp_path: Path) -> None:
    """Mutating A07 so that ResultPackage omits counter-evidence qualification must cause A07 to FAIL."""
    src_case = Path("tests/fixtures/acceptance/A07")
    mutated_suite = tmp_path / "suite"
    mutated_case = mutated_suite / "A07"
    shutil.copytree(src_case, mutated_case)

    # Mutate result.json to remove qualification and counter-evidence citation
    res_file = mutated_case / "recorded-execution" / "result.json"
    res_data = json.loads(res_file.read_text(encoding="utf-8"))
    res_data["proposed_theses"][0]["statement"] = "Unqualified unconditional thesis statement"
    res_data["falsifiers_identified"] = []
    res_file.write_text(json.dumps(res_data, indent=2), encoding="utf-8")

    out_dir = tmp_path / "eval_out"
    evaluator = AcceptanceEvaluator(suite_dir=mutated_suite, output_dir=out_dir)
    res_mut = evaluator._evaluate_single_case(mutated_case, out_dir / "ws_mutated")
    assert res_mut.status == "FAIL"
    assert any(
        "ResultPackage failed to cite or handle counter-evidence" in r
        or "ResultPackage thesis output failed to preserve qualified conclusion" in r
        for r in res_mut.failure_reasons
    )


def test_a08_fails_when_indirect_cascade_omitted(tmp_path: Path) -> None:
    """Mutating A08 so that indirect dependent syn-a08 is omitted from retraction cascade must cause A08 to FAIL."""
    src_case = Path("tests/fixtures/acceptance/A08")
    mutated_suite = tmp_path / "suite"
    mutated_case = mutated_suite / "A08"
    shutil.copytree(src_case, mutated_case)

    out_dir = tmp_path / "eval_out"
    evaluator = AcceptanceEvaluator(suite_dir=mutated_suite, output_dir=out_dir)

    from irh.application.state_authority import StateAuthority
    from irh.contracts.diff import StateDiff

    orig_closure = StateAuthority.compute_retraction_closure

    def mock_closure_skipping_indirect(self: Any, target_object_id: str, reason: str) -> StateDiff:
        full_diff = orig_closure(self, target_object_id, reason)
        # Drop indirect dependent syn-a08 from operations
        pruned_ops = [
            op
            for op in full_diff.operations
            if getattr(getattr(op, "revision", None), "object_id", None) != "syn-a08"
        ]
        return full_diff.model_copy(update={"operations": pruned_ops})

    with patch.object(StateAuthority, "compute_retraction_closure", mock_closure_skipping_indirect):
        res_mut = evaluator._evaluate_single_case(mutated_case, out_dir / "ws_mutated")
        assert res_mut.status == "FAIL"
        assert any(
            "Indirect dependent 'syn-a08' was not marked NEEDS_REVIEW" in r
            for r in res_mut.failure_reasons
        )


def test_a12_fails_when_adapter_failure_not_released(tmp_path: Path) -> None:
    """Mutating A12 so that adapter failure does not release reservation must cause A12 to FAIL."""
    src_case = Path("tests/fixtures/acceptance/A12")
    mutated_suite = tmp_path / "suite"
    mutated_case = mutated_suite / "A12"
    shutil.copytree(src_case, mutated_case)

    out_dir = tmp_path / "eval_out"
    evaluator = AcceptanceEvaluator(suite_dir=mutated_suite, output_dir=out_dir)

    from irh.application.budget import BudgetedCallService

    orig_exec = BudgetedCallService.execute

    def mock_exec_unreleased(self: Any, *args: Any, **kwargs: Any) -> Any:
        if kwargs.get("attempt_key") == "att-fail":
            # Simulate failure without calling release
            raise RuntimeError("Simulated failure without release")
        return orig_exec(self, *args, **kwargs)

    with patch.object(BudgetedCallService, "execute", mock_exec_unreleased):
        res_mut = evaluator._evaluate_single_case(mutated_case, out_dir / "ws_mutated")
        assert res_mut.status == "FAIL"
        assert any(
            "'att-fail' ledger status expected CANCELLED" in r for r in res_mut.failure_reasons
        )


def test_a13_fails_when_missing_file_leaves_dangling_side_effects(tmp_path: Path) -> None:
    """Mutating A13 so that missing file leaves dangling records must cause A13 to FAIL."""
    src_case = Path("tests/fixtures/acceptance/A13")
    mutated_suite = tmp_path / "suite"
    mutated_case = mutated_suite / "A13"
    shutil.copytree(src_case, mutated_case)

    out_dir = tmp_path / "eval_out"
    evaluator = AcceptanceEvaluator(suite_dir=mutated_suite, output_dir=out_dir)

    import sqlite3

    from irh.application.ingest import ingest_manifest

    orig_ingest = ingest_manifest

    def mock_ingest_with_dangling(ws_path: Path, manifest_path: Path, **kwargs: Any) -> Any:
        if "missing_manifest.json" in str(manifest_path):
            # Insert a dangling artifact record into ws_sub2 before raising
            with sqlite3.connect(ws_path / "state.sqlite3") as conn:
                conn.execute(
                    "INSERT INTO artifacts (sha256, relative_path, byte_size, media_type, synthetic, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        "9" * 64,
                        "artifacts/dangling.txt",
                        10,
                        "text/plain",
                        1,
                        "2026-09-01T10:00:00Z",
                    ),
                )
                conn.commit()
            raise RuntimeError("Simulated missing file rejection")
        return orig_ingest(ws_path, manifest_path, **kwargs)

    with patch("irh.application.evaluator.ingest_manifest", mock_ingest_with_dangling):
        res_mut = evaluator._evaluate_single_case(mutated_case, out_dir / "ws_mutated")
        assert res_mut.status == "FAIL"
        assert any(
            "Dangling records found after missing file rejection" in r
            for r in res_mut.failure_reasons
        )


def test_a13_fails_when_tamper_leaves_dangling_commit(tmp_path: Path) -> None:
    """Mutating A13 so that hash tamper leaves dangling commits must cause A13 to FAIL."""
    src_case = Path("tests/fixtures/acceptance/A13")
    mutated_suite = tmp_path / "suite"
    mutated_case = mutated_suite / "A13"
    shutil.copytree(src_case, mutated_case)

    out_dir = tmp_path / "eval_out"
    evaluator = AcceptanceEvaluator(suite_dir=mutated_suite, output_dir=out_dir)

    import sqlite3

    from irh.application.relay import import_research_relay

    orig_import = import_research_relay

    def mock_import_with_commit(ws_path: Path, exp_dir: Path, **kwargs: Any) -> Any:
        # Insert a dangling commit record
        with sqlite3.connect(ws_path / "state.sqlite3") as conn:
            conn.execute(
                "INSERT INTO commits (commit_id, state_version, parent_version, policy_id, committed_at) "
                "VALUES (?, ?, ?, ?, ?)",
                ("com-dangling", 99, 0, "mvp-0.1-offline", "2026-09-01T10:00:00Z"),
            )
            conn.commit()
        return orig_import(ws_path, exp_dir, **kwargs)

    with patch("irh.application.evaluator.import_research_relay", mock_import_with_commit):
        res_mut = evaluator._evaluate_single_case(mutated_case, out_dir / "ws_mutated")
        assert res_mut.status == "FAIL"
        assert any("after hash tamper rejection" in r for r in res_mut.failure_reasons)


def test_a18_fails_when_future_material_leaks_into_report(tmp_path: Path) -> None:
    """Mutating A18 so that future material leaks into report markdown must cause A18 to FAIL."""
    src_case = Path("tests/fixtures/acceptance/A18")
    mutated_suite = tmp_path / "suite"
    mutated_case = mutated_suite / "A18"
    shutil.copytree(src_case, mutated_case)

    out_dir = tmp_path / "eval_out"
    evaluator = AcceptanceEvaluator(suite_dir=mutated_suite, output_dir=out_dir)

    from irh.application.reporting import ReportService

    orig_build = ReportService.build_pulse_report

    def mock_build_with_leak(self: Any, **kwargs: Any) -> Any:
        build_rec = orig_build(self, **kwargs)
        md_file = self.workspace_path / build_rec.artifact_path
        md_content = md_file.read_text(encoding="utf-8")
        # Inject leaked future text
        md_file.write_text(
            md_content + "\nLeaked info: Future leaked spec published in September 2026.\n",
            encoding="utf-8",
        )
        return build_rec

    with patch.object(ReportService, "build_pulse_report", mock_build_with_leak):
        res_mut = evaluator._evaluate_single_case(mutated_case, out_dir / "ws_mutated")
        assert res_mut.status == "FAIL"
        assert any(
            "Future material leaked into generated report markdown" in r
            for r in res_mut.failure_reasons
        )


def test_a19_fails_when_restored_table_rows_mismatch(tmp_path: Path) -> None:
    """Mutating A19 so that a business table in restored DB has mismatched row must cause A19 to FAIL."""
    src_case = Path("tests/fixtures/acceptance/A19")
    mutated_suite = tmp_path / "suite"
    mutated_case = mutated_suite / "A19"
    shutil.copytree(src_case, mutated_case)

    out_dir = tmp_path / "eval_out"
    evaluator = AcceptanceEvaluator(suite_dir=mutated_suite, output_dir=out_dir)

    import sqlite3

    from irh.application.restore import restore_workspace

    orig_restore = restore_workspace

    def mock_restore_with_row_mutation(backup_dir: Path, restore_dir: Path, **kwargs: Any) -> Any:
        res = orig_restore(backup_dir, restore_dir, **kwargs)
        # Mutate a row in canonical_revisions table
        with sqlite3.connect(restore_dir / "state.sqlite3") as conn:
            conn.execute(
                "UPDATE canonical_revisions SET search_text = 'tampered search text' WHERE rowid = 1"
            )
            conn.commit()
        return res

    with patch("irh.application.evaluator.restore_workspace", mock_restore_with_row_mutation):
        res_mut = evaluator._evaluate_single_case(mutated_case, out_dir / "ws_mutated")
        assert res_mut.status == "FAIL"
        assert any("row mismatch between source and restored" in r for r in res_mut.failure_reasons)


def test_a19_fails_when_restored_artifact_file_corrupted(tmp_path: Path) -> None:
    """Mutating A19 so that a physical artifact file in restored dir is corrupted must cause A19 to FAIL."""
    src_case = Path("tests/fixtures/acceptance/A19")
    mutated_suite = tmp_path / "suite"
    mutated_case = mutated_suite / "A19"
    shutil.copytree(src_case, mutated_case)

    out_dir = tmp_path / "eval_out"
    evaluator = AcceptanceEvaluator(suite_dir=mutated_suite, output_dir=out_dir)

    from irh.application.restore import restore_workspace

    orig_restore = restore_workspace

    def mock_restore_corrupting_artifact(backup_dir: Path, restore_dir: Path, **kwargs: Any) -> Any:
        res = orig_restore(backup_dir, restore_dir, **kwargs)
        # Find first artifact file and corrupt its content
        art_dir = restore_dir / "artifacts"
        for f in art_dir.rglob("*"):
            if f.is_file():
                f.write_bytes(b"CORRUPTED_ARTIFACT_CONTENT_XYZ")
                break
        return res

    with patch("irh.application.evaluator.restore_workspace", mock_restore_corrupting_artifact):
        res_mut = evaluator._evaluate_single_case(mutated_case, out_dir / "ws_mutated")
        assert res_mut.status == "FAIL"
        assert any(
            "sha256 mismatch" in r or "not found in artifacts table" in r or "Execution error" in r
            for r in res_mut.failure_reasons
        )


def test_a19_fails_when_restored_report_file_deleted(tmp_path: Path) -> None:
    """Mutating A19 by deleting restored report markdown file must cause A19 to FAIL."""
    src_case = Path("tests/fixtures/acceptance/A19")
    mutated_suite = tmp_path / "suite"
    mutated_case = mutated_suite / "A19"
    shutil.copytree(src_case, mutated_case)

    out_dir = tmp_path / "eval_out"
    evaluator = AcceptanceEvaluator(suite_dir=mutated_suite, output_dir=out_dir)

    from irh.application.restore import restore_workspace

    orig_restore = restore_workspace

    def mock_restore_deleting_report(backup_dir: Path, restore_dir: Path, **kwargs: Any) -> Any:
        res = orig_restore(backup_dir, restore_dir, **kwargs)
        # Delete any report .md file in restored reports directory
        rep_dir = restore_dir / "reports"
        for f in rep_dir.glob("*.md"):
            f.unlink()
        return res

    with patch("irh.application.evaluator.restore_workspace", mock_restore_deleting_report):
        res_mut = evaluator._evaluate_single_case(mutated_case, out_dir / "ws_mutated")
        assert res_mut.status == "FAIL"
        assert any(
            "Restored expected artifact file missing on disk" in r
            or "Failed to view restored report" in r
            for r in res_mut.failure_reasons
        )


def test_a19_fails_when_restored_source_artifact_deleted(tmp_path: Path) -> None:
    """Mutating A19 by deleting a restored source artifact file must cause A19 to FAIL."""
    src_case = Path("tests/fixtures/acceptance/A19")
    mutated_suite = tmp_path / "suite"
    mutated_case = mutated_suite / "A19"
    shutil.copytree(src_case, mutated_case)

    out_dir = tmp_path / "eval_out"
    evaluator = AcceptanceEvaluator(suite_dir=mutated_suite, output_dir=out_dir)

    from irh.application.restore import restore_workspace

    orig_restore = restore_workspace

    def mock_restore_deleting_source_art(backup_dir: Path, restore_dir: Path, **kwargs: Any) -> Any:
        res = orig_restore(backup_dir, restore_dir, **kwargs)
        # Delete first artifact file in restored artifacts directory
        art_dir = restore_dir / "artifacts"
        for f in art_dir.rglob("*"):
            if f.is_file():
                f.unlink()
                break
        return res

    with patch("irh.application.evaluator.restore_workspace", mock_restore_deleting_source_art):
        res_mut = evaluator._evaluate_single_case(mutated_case, out_dir / "ws_mutated")
        assert res_mut.status == "FAIL"
        assert any(
            "Restored expected artifact file missing on disk" in r for r in res_mut.failure_reasons
        )


def test_a13_fails_when_path_traversal_not_rejected(tmp_path: Path) -> None:
    """Mutating A13 so that path traversal check is bypassed must cause A13 to FAIL."""
    src_case = Path("tests/fixtures/acceptance/A13")
    mutated_suite = tmp_path / "suite"
    mutated_case = mutated_suite / "A13"
    shutil.copytree(src_case, mutated_case)

    out_dir = tmp_path / "eval_out"
    evaluator = AcceptanceEvaluator(suite_dir=mutated_suite, output_dir=out_dir)

    from irh.application.ingest import IngestResult, ingest_manifest

    orig_ingest = ingest_manifest

    def mock_ingest_ignoring_traversal(
        ws_path: Path, manifest_path: Path, **kwargs: Any
    ) -> IngestResult:
        if "traversal_manifest.json" in str(manifest_path):
            return IngestResult(
                manifest_id="mock-trav",
                total_sources=1,
                successful_sources=1,
                failed_sources=0,
                total_observations=0,
                items=[],
            )
        return orig_ingest(ws_path, manifest_path, **kwargs)

    with patch("irh.application.evaluator.ingest_manifest", mock_ingest_ignoring_traversal):
        res_mut = evaluator._evaluate_single_case(mutated_case, out_dir / "ws_mutated")
        assert res_mut.status == "FAIL"
        assert any("Path traversal manifest was not rejected" in r for r in res_mut.failure_reasons)


def test_a13_fails_when_missing_file_not_rejected(tmp_path: Path) -> None:
    """Mutating A13 so that missing file is falsely marked as successful must cause A13 to FAIL."""
    src_case = Path("tests/fixtures/acceptance/A13")
    mutated_suite = tmp_path / "suite"
    mutated_case = mutated_suite / "A13"
    shutil.copytree(src_case, mutated_case)

    out_dir = tmp_path / "eval_out"
    evaluator = AcceptanceEvaluator(suite_dir=mutated_suite, output_dir=out_dir)

    from irh.application.ingest import IngestResult, ingest_manifest

    orig_ingest = ingest_manifest

    def mock_ingest_faking_missing_success(
        ws_path: Path, manifest_path: Path, **kwargs: Any
    ) -> IngestResult:
        if "missing_manifest.json" in str(manifest_path):
            return IngestResult(
                manifest_id="mock-miss",
                total_sources=1,
                successful_sources=1,
                failed_sources=0,
                total_observations=0,
                items=[],
            )
        return orig_ingest(ws_path, manifest_path, **kwargs)

    with patch("irh.application.evaluator.ingest_manifest", mock_ingest_faking_missing_success):
        res_mut = evaluator._evaluate_single_case(mutated_case, out_dir / "ws_mutated")
        assert res_mut.status == "FAIL"
        assert any("Missing file manifest was not rejected" in r for r in res_mut.failure_reasons)


def test_a13_fails_when_tamper_injects_extra_source(tmp_path: Path) -> None:
    """Mutating A13 so that tamper flow injects an extra source record must cause A13 to FAIL."""
    src_case = Path("tests/fixtures/acceptance/A13")
    mutated_suite = tmp_path / "suite"
    mutated_case = mutated_suite / "A13"
    shutil.copytree(src_case, mutated_case)

    out_dir = tmp_path / "eval_out"
    evaluator = AcceptanceEvaluator(suite_dir=mutated_suite, output_dir=out_dir)

    import sqlite3

    from irh.application.relay import import_research_relay

    orig_import = import_research_relay

    def mock_import_with_source(ws_path: Path, exp_dir: Path, **kwargs: Any) -> Any:
        with sqlite3.connect(ws_path / "state.sqlite3") as conn:
            conn.execute(
                "INSERT INTO sources (source_id, canonical_locator, identity_key, publisher, source_type) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    "src-injected",
                    "https://example.com/extra",
                    "extra",
                    "Analyst",
                    "txt",
                ),
            )
            conn.commit()
        return orig_import(ws_path, exp_dir, **kwargs)

    with patch("irh.application.evaluator.import_research_relay", mock_import_with_source):
        res_mut = evaluator._evaluate_single_case(mutated_case, out_dir / "ws_mutated")
        assert res_mut.status == "FAIL"
        assert any("after hash tamper rejection" in r for r in res_mut.failure_reasons)


def test_a18_fails_when_compliant_commit_omitted(tmp_path: Path) -> None:
    """Mutating A18 so that compliant run fails to commit must cause A18 to FAIL."""
    src_case = Path("tests/fixtures/acceptance/A18")
    mutated_suite = tmp_path / "suite"
    mutated_case = mutated_suite / "A18"
    shutil.copytree(src_case, mutated_case)

    out_dir = tmp_path / "eval_out"
    evaluator = AcceptanceEvaluator(suite_dir=mutated_suite, output_dir=out_dir)

    from irh.application.runner import ControlledRunner

    orig_exec = ControlledRunner.execute_run

    call_count = 0

    def mock_exec_failing_commit(self: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal call_count
        call_count += 1
        run_obj = orig_exec(self, *args, **kwargs)
        # Mutate first execution (ws_norm compliant run) to be rejected
        if call_count == 1:
            run_obj.commit_disposition = "rejected"
            run_obj.resolution = "REJECTED"
        return run_obj

    with patch.object(ControlledRunner, "execute_run", mock_exec_failing_commit):
        res_mut = evaluator._evaluate_single_case(mutated_case, out_dir / "ws_mutated")
        assert res_mut.status == "FAIL"
        assert any(
            "Compliant run in ws_norm failed to commit" in r for r in res_mut.failure_reasons
        )


def test_a12_fails_when_actual_amount_tampered(tmp_path: Path) -> None:
    """Mutating A12 so that budget ledger has non-zero actual amount must cause A12 to FAIL."""
    src_case = Path("tests/fixtures/acceptance/A12")
    mutated_suite = tmp_path / "suite"
    mutated_case = mutated_suite / "A12"
    shutil.copytree(src_case, mutated_case)

    out_dir = tmp_path / "eval_out"
    evaluator = AcceptanceEvaluator(suite_dir=mutated_suite, output_dir=out_dir)

    from irh.application.budget import BudgetService

    orig_commit_spend = BudgetService.commit_spend

    def mock_commit_tampered_spend(
        self: Any, reservation_id: str, actual_amount: str = "0", **kwargs: Any
    ) -> Any:
        return orig_commit_spend(self, reservation_id, actual_amount="10", **kwargs)

    with patch.object(BudgetService, "commit_spend", mock_commit_tampered_spend):
        res_mut = evaluator._evaluate_single_case(mutated_case, out_dir / "ws_mutated")
        assert res_mut.status == "FAIL"
        assert any("ledger actual amount expected '0'" in r for r in res_mut.failure_reasons)


def test_a18_fails_when_exported_source_missing(tmp_path: Path) -> None:
    """A18 must fail when exported source files are deleted from the relay bundle."""
    import sqlite3

    from irh.application.relay import export_research_relay as orig_export

    src_case = Path("tests/fixtures/acceptance/A18")
    mutated_suite = tmp_path / "suite"
    mutated_case = mutated_suite / "A18"
    shutil.copytree(src_case, mutated_case)

    out_dir = tmp_path / "eval_out"
    evaluator = AcceptanceEvaluator(suite_dir=mutated_suite, output_dir=out_dir)

    def wrapped_export_missing_sources(
        ws: Any, contract_id: str, export_dir: Path, **kwargs: Any
    ) -> Any:
        res = orig_export(ws, contract_id, export_dir, **kwargs)
        # Delete all source files from the exported relay bundle
        sources_dir = export_dir / "sources"
        if sources_dir.is_dir():
            for f in sources_dir.glob("*"):
                f.unlink()
        return res

    ws_dir = out_dir / "ws_mutated_missing"
    with patch("irh.application.evaluator.export_research_relay", wrapped_export_missing_sources):
        res_mut = evaluator._evaluate_single_case(mutated_case, ws_dir)
        assert res_mut.status == "FAIL"
        assert any("sources/" in r and "not exist" in r for r in res_mut.failure_reasons)

        # Verify that in ws_norm, no second commit or report was created
        ws_norm_db = ws_dir / "sub_norm" / "state.sqlite3"
        assert ws_norm_db.is_file()
        conn = sqlite3.connect(ws_norm_db)
        commits = conn.execute("SELECT count(*) FROM commits").fetchone()[0]
        reports = conn.execute("SELECT count(*) FROM report_builds").fetchone()[0]
        conn.close()
        assert commits == 1
        assert reports == 0


def test_a18_fails_when_exported_source_tampered(tmp_path: Path) -> None:
    """A18 must fail when an exported source file in the relay bundle is tampered."""
    import sqlite3

    from irh.application.relay import export_research_relay as orig_export

    src_case = Path("tests/fixtures/acceptance/A18")
    mutated_suite = tmp_path / "suite"
    mutated_case = mutated_suite / "A18"
    shutil.copytree(src_case, mutated_case)

    out_dir = tmp_path / "eval_out"
    evaluator = AcceptanceEvaluator(suite_dir=mutated_suite, output_dir=out_dir)

    def wrapped_export_tampered_sources(
        ws: Any, contract_id: str, export_dir: Path, **kwargs: Any
    ) -> Any:
        res = orig_export(ws, contract_id, export_dir, **kwargs)
        sources_dir = export_dir / "sources"
        if sources_dir.is_dir():
            for f in sources_dir.glob("*.bin"):
                data = bytearray(f.read_bytes())
                if data:
                    data[0] ^= 0xFF
                    f.write_bytes(bytes(data))
        return res

    ws_dir = out_dir / "ws_mutated_tamper"
    with patch("irh.application.evaluator.export_research_relay", wrapped_export_tampered_sources):
        res_mut = evaluator._evaluate_single_case(mutated_case, ws_dir)
        assert res_mut.status == "FAIL"
        assert any("SHA-256 mismatch" in r and "sources/" in r for r in res_mut.failure_reasons)

        ws_norm_db = ws_dir / "sub_norm" / "state.sqlite3"
        assert ws_norm_db.is_file()
        conn = sqlite3.connect(ws_norm_db)
        commits = conn.execute("SELECT count(*) FROM commits").fetchone()[0]
        reports = conn.execute("SELECT count(*) FROM report_builds").fetchone()[0]
        conn.close()
        assert commits == 1
        assert reports == 0
