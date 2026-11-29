"""Offline B01-B20 acceptance runner with one isolated pytest process per case."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from irh.application.evaluator import CaseEvalResult, SuiteEvalReport


class AutomationCaseSpec(BaseModel):
    """Traceability contract for one automation acceptance case."""

    model_config = ConfigDict(extra="forbid")

    case_id: str = Field(pattern=r"^B(?:0[1-9]|1[0-9]|20)$")
    title: str = Field(min_length=1)
    pytest_node: str = Field(min_length=1)
    input: dict[str, Any]
    expected_state: dict[str, Any]
    expected_side_effects: list[str] = Field(min_length=1)


class AutomationMatrixMetadata(BaseModel):
    """Machine-checkable identity for the dedicated semantic-node contract."""

    model_config = ConfigDict(extra="forbid")

    contract_version: str = Field(min_length=1)
    test_module: str = Field(min_length=1)
    node_contract: str = Field(min_length=1)
    evidence_policy: str = Field(min_length=1)


class AutomationAcceptanceMatrix(BaseModel):
    """Versioned, independently reviewable B-case matrix."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = Field(min_length=1)
    suite_name: str = Field(min_length=1)
    metadata: AutomationMatrixMetadata
    cases: list[AutomationCaseSpec] = Field(min_length=1)


@dataclass(frozen=True)
class JUnitSummary:
    """Structured result of exactly one isolated pytest node."""

    collected: int
    executed: int
    passed: int
    failures: int
    errors: int
    skipped: int
    identities: tuple[tuple[str, str], ...]

    @property
    def strict_single_pass(self) -> bool:
        return (
            self.collected == 1
            and self.executed == 1
            and self.passed == 1
            and self.failures == 0
            and self.errors == 0
            and self.skipped == 0
        )


class AutomationAcceptanceEvaluator:
    """Execute each B-case's declared pytest node in a fresh subprocess."""

    def __init__(self, suite_dir: Path, output_dir: Path, repo_root: Path) -> None:
        self.suite_dir = suite_dir
        self.output_dir = output_dir
        self.repo_root = repo_root.resolve()

    def run_suite(self) -> SuiteEvalReport:
        """Run and persist the complete B01-B20 matrix report."""
        matrix = self._load_matrix()
        self.output_dir.mkdir(parents=True, exist_ok=True)
        cases_dir = self.output_dir / "cases"
        cases_dir.mkdir(parents=True, exist_ok=True)

        results: list[CaseEvalResult] = []
        for spec in matrix.cases:
            results.append(self._run_case(spec, cases_dir / f"{spec.case_id}.json"))

        passed = sum(result.status == "PASS" for result in results)
        failed = len(results) - passed
        accepted_ids = [result.case_id for result in results if result.status == "PASS"]
        rejected_ids = [result.case_id for result in results if result.status != "PASS"]
        report = SuiteEvalReport(
            suite_name=matrix.suite_name,
            evaluated_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            total_cases=len(results),
            passed_cases=passed,
            failed_cases=failed,
            accepted_cases_count=passed,
            rejected_cases_count=failed,
            accepted_case_ids=accepted_ids,
            rejected_case_ids=rejected_ids,
            results=results,
            unrun_external_gates=[],
        )
        (self.output_dir / "evaluation-report.json").write_text(
            report.canonical_json(), encoding="utf-8"
        )
        (self.output_dir / "evaluation-report.md").write_text(
            report.render_markdown(), encoding="utf-8"
        )
        return report

    def _load_matrix(self) -> AutomationAcceptanceMatrix:
        matrix_path = self.suite_dir / "automation-matrix.json"
        if not matrix_path.is_file():
            raise ValueError(f"Automation matrix is missing: '{matrix_path}'.")
        matrix = AutomationAcceptanceMatrix.model_validate_json(
            matrix_path.read_text(encoding="utf-8")
        )
        expected_ids = {f"B{index:02d}" for index in range(1, 21)}
        actual_ids = [case.case_id for case in matrix.cases]
        if set(actual_ids) != expected_ids or len(actual_ids) != len(expected_ids):
            raise ValueError(
                f"Automation matrix must contain each B01-B20 exactly once; got {actual_ids}."
            )
        nodes = [case.pytest_node for case in matrix.cases]
        if len(set(nodes)) != len(nodes):
            raise ValueError("Automation matrix pytest nodes must be unique.")
        if matrix.metadata.test_module != "tests/acceptance/test_w6_b_semantics.py":
            raise ValueError("Automation matrix must point at the dedicated W6 semantic module.")
        if matrix.metadata.node_contract != "one_dedicated_pytest_node_with_assertions":
            raise ValueError(
                "Automation matrix node contract is not the dedicated assertion contract."
            )
        for node in nodes:
            self._validate_node(node, expected_module=matrix.metadata.test_module)
        return matrix

    def _validate_node(self, node: str, *, expected_module: str) -> None:
        path_part, separator, test_part = node.partition("::")
        if not separator or not test_part.startswith("test_"):
            raise ValueError(f"Automation pytest node is not a test node: '{node}'.")
        if path_part != expected_module:
            raise ValueError(
                f"Automation pytest node is outside the declared semantic module: '{node}'."
            )
        relative_path = Path(path_part)
        if (
            relative_path.is_absolute()
            or path_part.startswith("../")
            or "/../" in path_part
            or relative_path.suffix != ".py"
        ):
            raise ValueError(f"Automation pytest node escapes the repository: '{node}'.")
        test_file = (self.repo_root / relative_path).resolve()
        if not test_file.is_file() or not test_file.is_relative_to(self.repo_root):
            raise ValueError(f"Automation pytest node file is unavailable: '{node}'.")
        try:
            tree = ast.parse(test_file.read_text(encoding="utf-8"), filename=str(test_file))
        except SyntaxError as exc:
            raise ValueError(f"Automation pytest node module is not parseable: '{node}'.") from exc
        target = next(
            (
                item
                for item in ast.walk(tree)
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                and item.name == test_part
            ),
            None,
        )
        if target is None or not any(isinstance(item, ast.Assert) for item in ast.walk(target)):
            raise ValueError(
                f"Automation pytest node must be a dedicated function with assertions: '{node}'."
            )

    def _run_case(self, spec: AutomationCaseSpec, evidence_path: Path) -> CaseEvalResult:
        started = time.perf_counter()
        junit_path = evidence_path.with_suffix(".junit.xml")
        junit_path.unlink(missing_ok=True)
        command = [
            sys.executable,
            "-m",
            "pytest",
            spec.pytest_node,
            "-q",
            "--disable-socket",
            "--maxfail=1",
            "-o",
            "xfail_strict=true",
            f"--junitxml={junit_path}",
        ]
        env = os.environ.copy()
        env["PYTHONPATH"] = str(self.repo_root / "src")
        env["UV_OFFLINE"] = "1"
        try:
            completed = subprocess.run(
                command,
                cwd=self.repo_root,
                env=env,
                capture_output=True,
                text=True,
                timeout=180,
                check=False,
            )
            exit_code = completed.returncode
            stdout = completed.stdout or ""
            stderr = completed.stderr or ""
            timed_out = False
        except subprocess.TimeoutExpired as exc:
            exit_code = None
            stdout = self._timeout_text(exc.stdout)
            stderr = self._timeout_text(exc.stderr)
            timed_out = True

        duration_ms = int((time.perf_counter() - started) * 1000)
        output_digest = hashlib.sha256(
            (stdout + "\n" + stderr).encode("utf-8", errors="replace")
        ).hexdigest()
        junit_summary: JUnitSummary | None = None
        junit_error: str | None = None
        if not timed_out:
            try:
                junit_summary = self._parse_junit(junit_path)
            except (OSError, ET.ParseError, ValueError) as exc:
                junit_error = str(exc)

        identity_expected = self._expected_identity(spec.pytest_node)
        identity_matches = bool(
            junit_summary is not None
            and len(junit_summary.identities) == 1
            and junit_summary.identities[0] == identity_expected
        )
        strict_counts = bool(junit_summary is not None and junit_summary.strict_single_pass)
        passed = bool(exit_code == 0 and not timed_out and strict_counts and identity_matches)
        if timed_out:
            actual_status = "UNVERIFIED"
        elif junit_summary is None:
            actual_status = "UNVERIFIED"
        else:
            actual_status = "PASS" if passed else "FAIL"
        evidence = {
            "case_id": spec.case_id,
            "title": spec.title,
            "pytest_node": spec.pytest_node,
            "input": spec.input,
            "expected_state": spec.expected_state,
            "expected_side_effects": spec.expected_side_effects,
            "actual": {
                "status": actual_status,
                "exit_code": exit_code,
                "duration_ms": duration_ms,
                "timed_out": timed_out,
                "output_sha256": output_digest,
                "stdout_tail": self._tail(stdout),
                "stderr_tail": self._tail(stderr),
                "junit": {
                    "path": str(junit_path),
                    "sha256": (
                        hashlib.sha256(junit_path.read_bytes()).hexdigest()
                        if junit_path.is_file()
                        else None
                    ),
                    "parse_error": junit_error,
                    "counts": (
                        {
                            "collected": junit_summary.collected,
                            "executed": junit_summary.executed,
                            "passed": junit_summary.passed,
                            "failures": junit_summary.failures,
                            "errors": junit_summary.errors,
                            "skipped": junit_summary.skipped,
                        }
                        if junit_summary is not None
                        else None
                    ),
                    "identities": (
                        [
                            {"classname": classname, "name": name}
                            for classname, name in junit_summary.identities
                        ]
                        if junit_summary is not None
                        else []
                    ),
                    "expected_identity": {
                        "classname": identity_expected[0],
                        "name": identity_expected[1],
                    },
                    "identity_matches": identity_matches,
                },
            },
            "network_policy": "pytest --disable-socket; no provider or public network call",
        }
        evidence_path.write_text(
            json.dumps(evidence, indent=2, sort_keys=True, ensure_ascii=False), encoding="utf-8"
        )
        failure_reasons = []
        if not passed:
            if timed_out:
                failure_reasons.append("pytest node timed out; actual status is UNVERIFIED.")
            elif junit_summary is None:
                failure_reasons.append(
                    f"JUnit XML was missing or invalid ({junit_error or 'unknown error'}); "
                    "actual status is UNVERIFIED."
                )
            else:
                failure_reasons.append(
                    "JUnit result did not satisfy the exact one-collected/one-executed/"
                    f"one-passed contract: {junit_summary}."
                )
                if not identity_matches:
                    failure_reasons.append(
                        "JUnit testcase identity does not exactly match the declared pytest node."
                    )
                if exit_code != 0:
                    failure_reasons.append(f"pytest node exited with {exit_code!r}.")
        return CaseEvalResult(
            case_id=spec.case_id,
            title=spec.title,
            status="PASS" if passed else "FAIL",
            duration_ms=duration_ms,
            disposition="committed" if passed else actual_status,
            passed_assertions=1 if passed else 0,
            failed_assertions=0 if passed else 1,
            tested_gates=[spec.case_id],
            executed_gates=[spec.pytest_node],
            gate_evidences={
                spec.case_id: {
                    "evidence_type": "isolated_pytest_node",
                    "pytest_node": spec.pytest_node,
                    "input": spec.input,
                    "expected_state": spec.expected_state,
                    "expected_side_effects": spec.expected_side_effects,
                    "actual_status": actual_status,
                    "junit_path": str(junit_path),
                    "junit_sha256": (
                        hashlib.sha256(junit_path.read_bytes()).hexdigest()
                        if junit_path.is_file()
                        else None
                    ),
                    "evidence_path": str(evidence_path),
                }
            },
            evidence_path=str(evidence_path),
            failure_reasons=failure_reasons,
            not_run=[],
        )

    @staticmethod
    def _expected_identity(node: str) -> tuple[str, str]:
        path_part, separator, test_part = node.partition("::")
        if not separator:
            raise ValueError(f"Automation pytest node is not a test node: '{node}'.")
        normalized_path = path_part.removeprefix("./").removesuffix(".py")
        return normalized_path.replace("/", "."), test_part

    @classmethod
    def _parse_junit(cls, path: Path) -> JUnitSummary:
        """Parse JUnit XML without using pytest's human-readable summary."""
        if not path.is_file():
            raise ValueError(f"JUnit XML is missing: '{path}'.")
        root = ET.parse(path).getroot()
        testcases = [
            element for element in root.iter() if element.tag.rsplit("}", 1)[-1] == "testcase"
        ]
        if not testcases:
            raise ValueError("JUnit XML contains no testcase elements.")

        identities: list[tuple[str, str]] = []
        failures = 0
        errors = 0
        skipped = 0
        for testcase in testcases:
            classname = testcase.attrib.get("classname")
            name = testcase.attrib.get("name")
            if not classname or not name:
                raise ValueError("JUnit testcase is missing classname or name.")
            identities.append((classname, name))
            children = [child.tag.rsplit("}", 1)[-1] for child in testcase]
            failures += int("failure" in children)
            errors += int("error" in children)
            skipped += int("skipped" in children)
        collected = len(testcases)
        executed = collected - skipped
        passed = sum(
            1
            for testcase in testcases
            if all(
                child.tag.rsplit("}", 1)[-1] not in {"failure", "error", "skipped"}
                for child in testcase
            )
        )
        return JUnitSummary(
            collected=collected,
            executed=executed,
            passed=passed,
            failures=failures,
            errors=errors,
            skipped=skipped,
            identities=tuple(identities),
        )

    @staticmethod
    def _tail(value: str, limit: int = 2000) -> str:
        return value[-limit:]

    @staticmethod
    def _timeout_text(value: str | bytes | None) -> str:
        if value is None:
            return ""
        if isinstance(value, bytes):
            return value.decode("utf-8", errors="replace")
        return value
