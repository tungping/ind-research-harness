"""Structural tests for the fail-closed W6 B-matrix evaluator."""

from __future__ import annotations

import subprocess
from pathlib import Path
from xml.etree import ElementTree

import pytest

from irh.application.automation_evaluator import (
    AutomationAcceptanceEvaluator,
    AutomationCaseSpec,
)
from irh.application.evaluator import CaseEvalResult

NODE = "tests/acceptance/test_w6_a_matrix.py::test_normal"
IDENTITY = ("tests.acceptance.test_w6_a_matrix", "test_normal")


def _spec() -> AutomationCaseSpec:
    return AutomationCaseSpec(
        case_id="B01",
        title="structural evaluator probe",
        pytest_node=NODE,
        input={"fixture": True},
        expected_state={"status": "pass"},
        expected_side_effects=["structured junit evidence"],
    )


def _write_junit(path: Path, cases: list[tuple[str, str, str | None]]) -> None:
    root = ElementTree.Element("testsuites")
    suite = ElementTree.SubElement(root, "testsuite")
    for classname, name, child in cases:
        testcase = ElementTree.SubElement(suite, "testcase", {"classname": classname, "name": name})
        if child is not None:
            ElementTree.SubElement(testcase, child)
    ElementTree.ElementTree(root).write(path, encoding="utf-8", xml_declaration=True)


def _run_with_junit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cases: list[tuple[str, str, str | None]],
    *,
    exit_code: int = 0,
) -> CaseEvalResult:
    (tmp_path / "out").mkdir(parents=True, exist_ok=True)
    evaluator = AutomationAcceptanceEvaluator(
        suite_dir=tmp_path,
        output_dir=tmp_path / "out",
        repo_root=Path(__file__).resolve().parents[2],
    )

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        junit_argument = next(value for value in command if value.startswith("--junitxml="))
        Path(junit_argument.split("=", 1)[1]).parent.mkdir(parents=True, exist_ok=True)
        _write_junit(Path(junit_argument.split("=", 1)[1]), cases)
        return subprocess.CompletedProcess(command, exit_code, stdout="1 result", stderr="")

    monkeypatch.setattr("irh.application.automation_evaluator.subprocess.run", fake_run)
    return evaluator._run_case(_spec(), tmp_path / "out" / "B01.json")


def test_normal_single_junit_case_is_pass(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    result = _run_with_junit(tmp_path, monkeypatch, [(*IDENTITY, None)])

    assert result.status == "PASS"
    evidence = result.gate_evidences["B01"]
    assert evidence["junit_sha256"]
    assert result.evidence_path.endswith("B01.json")


@pytest.mark.parametrize(
    ("label", "cases", "exit_code"),
    [
        ("skip", [(*IDENTITY, "skipped")], 0),
        ("xfail", [(*IDENTITY, "skipped")], 0),
        ("xpass", [(*IDENTITY, "failure")], 1),
        ("collection_error", [], 2),
        ("parametrized_expansion", [(*IDENTITY, None), (*IDENTITY, None)], 0),
        (
            "identity_mismatch",
            [("tests.acceptance.other", "test_normal", None)],
            0,
        ),
    ],
)
def test_non_strict_or_ambiguous_junit_result_cannot_pass(
    label: str,
    cases: list[tuple[str, str, str | None]],
    exit_code: int,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    del label
    result = _run_with_junit(
        tmp_path,
        monkeypatch,
        cases,
        exit_code=exit_code,
    )

    assert result.status == "FAIL"
    assert result.failed_assertions == 1


def test_missing_or_corrupt_junit_is_unverified(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    evaluator = AutomationAcceptanceEvaluator(
        suite_dir=tmp_path,
        output_dir=tmp_path / "out",
        repo_root=Path(__file__).resolve().parents[2],
    )

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        junit_argument = next(value for value in command if value.startswith("--junitxml="))
        Path(junit_argument.split("=", 1)[1]).parent.mkdir(parents=True, exist_ok=True)
        Path(junit_argument.split("=", 1)[1]).write_text("not xml", encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, stdout="1 passed", stderr="")

    monkeypatch.setattr("irh.application.automation_evaluator.subprocess.run", fake_run)
    result = evaluator._run_case(_spec(), tmp_path / "out" / "B01.json")

    assert result.status == "FAIL"
    evidence = result.gate_evidences["B01"]
    assert evidence["actual_status"] == "UNVERIFIED"
    assert "missing or invalid" in result.failure_reasons[0]


def test_timeout_is_unverified_and_does_not_use_stale_xml(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    evaluator = AutomationAcceptanceEvaluator(
        suite_dir=tmp_path,
        output_dir=tmp_path / "out",
        repo_root=Path(__file__).resolve().parents[2],
    )
    junit = tmp_path / "out" / "B01.junit.xml"
    junit.parent.mkdir(parents=True)
    junit.write_text(
        "<testsuites><testsuite><testcase classname='x' name='y'/></testsuite></testsuites>",
        encoding="utf-8",
    )

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del command, kwargs
        raise subprocess.TimeoutExpired("pytest", timeout=180, output=b"partial")

    monkeypatch.setattr("irh.application.automation_evaluator.subprocess.run", fake_run)
    result = evaluator._run_case(_spec(), tmp_path / "out" / "B01.json")

    assert result.status == "FAIL"
    assert result.gate_evidences["B01"]["actual_status"] == "UNVERIFIED"
