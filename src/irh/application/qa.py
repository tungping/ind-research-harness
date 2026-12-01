"""Deterministic QA Engine: verifies research packages and diffs across 5 strict stages."""

from __future__ import annotations

import ast
import hashlib
import json
import operator
import re
from contextlib import nullcontext
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from irh.application.planner import is_timestamp_after
from irh.application.scope_guard import (
    detect_prompt_override_directives,
    scan_untrusted_source_for_injection,
)
from irh.application.workspace import load_workspace_config
from irh.contracts.canonical import ClaimType, ConfidenceLevel, LinkRelation
from irh.contracts.research import QuestionType, ResearchContract, ResearchDepth
from irh.contracts.result import ResultPackage
from irh.contracts.review import ReviewPhase, ReviewResult, ReviewVerdict
from irh.domain.common import IdFactory, WorkspaceMode
from irh.domain.domain_normalization import (
    align_fiscal_period,
    are_units_compatible,
    convert_unit_value,
    is_share_fact,
    normalize_share_percentage,
)
from irh.domain.domain_pack import (
    DomainPack,
    DomainPackError,
    load_domain_pack,
    load_workspace_domain_pack,
)
from irh.infrastructure.artifacts.store import ArtifactStore
from irh.infrastructure.executors.call_ledger import is_real_execution_opted_in
from irh.infrastructure.persistence.database import create_sqlite_engine, get_session_factory
from irh.infrastructure.persistence.models import (
    RunRecordModel,
    SourceModel,
    SourceSnapshotModel,
    WorkspaceMetaModel,
)
from irh.ports.clock import Clock, SystemClock


class QAVerdict(StrEnum):
    PASS = "PASS"
    FAIL = "FAIL"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    NOT_APPLICABLE = "NOT_APPLICABLE"


class QACheckItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rule_id: str
    stage: str
    target_id: str
    verdict: QAVerdict
    reason: str
    citations: list[str] = Field(default_factory=list)


class QAReport(BaseModel):
    """Complete structured deterministic QA report."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    contract_id: str
    overall_verdict: QAVerdict
    checks: list[QACheckItem] = Field(default_factory=list)
    qa_digest: str
    created_at: str


SAFE_OPERATORS: dict[type[ast.AST], Any] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.USub: operator.neg,
}


def _safe_eval_math(node: ast.AST, variables: dict[str, Decimal]) -> Decimal:
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float, str)):
        return Decimal(str(node.value))
    elif isinstance(node, ast.Name):
        if node.id in variables:
            return variables[node.id]
        raise ValueError(f"Unknown variable in formula: {node.id}")
    elif isinstance(node, ast.UnaryOp) and type(node.op) in SAFE_OPERATORS:
        operand = _safe_eval_math(node.operand, variables)
        return Decimal(str(SAFE_OPERATORS[type(node.op)](operand)))
    elif isinstance(node, ast.BinOp) and type(node.op) in SAFE_OPERATORS:
        left = _safe_eval_math(node.left, variables)
        right = _safe_eval_math(node.right, variables)
        return Decimal(str(SAFE_OPERATORS[type(node.op)](left, right)))
    raise ValueError(f"Unsupported formula AST node: {type(node).__name__}")


_ISO_DATE_PREFIX_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")
_PRIOR_ART_MARKERS: tuple[str, ...] = (
    "prior art",
    "prior-art",
    "anticipat",
    "invalidat",
    "novelty",
    "102(",
    "§ 102",
    "section 102",
    "现有技术",
    "破坏新颖性",
    "无效宣告",
    "对比文件",
)

_EXPLICIT_PRIOR_ART_INVALIDITY_MARKERS: tuple[str, ...] = (
    "prior art",
    "prior-art",
    "anticipat",
    "invalidat",
    "102(",
    "§ 102",
    "section 102",
    "现有技术",
    "破坏新颖性",
    "无效宣告",
    "对比文件",
)


def _extract_iso_date_prefix(value: str | None) -> str | None:
    if not value:
        return None
    match = _ISO_DATE_PREFIX_RE.match(value.strip())
    return match.group(1) if match else None


def _has_meaningful_prefix_basis(basis: str | None, prefix: str) -> bool:
    """Return True if ``basis`` includes ``prefix`` followed by >=5 meaningful characters and no 'unauthorized'."""
    if not basis:
        return False
    lower_basis = basis.lower()
    if "unauthorized" in lower_basis:
        return False
    lower_prefix = prefix.lower()
    idx = lower_basis.find(lower_prefix)
    if idx < 0:
        return False
    after = basis[idx + len(lower_prefix) :]
    return len(re.sub(r"[\s:;,-]+", "", after)) >= 5


_SHARE_SEGMENT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("hbm", re.compile(r"\bhbm\w*\b", re.IGNORECASE)),
    ("dram", re.compile(r"\bdram\b", re.IGNORECASE)),
    ("nand", re.compile(r"\bnand\b", re.IGNORECASE)),
    ("foundry", re.compile(r"\bfoundry\b", re.IGNORECASE)),
    ("cowos", re.compile(r"\bcowos\b", re.IGNORECASE)),
    ("packaging", re.compile(r"\bpackaging\b", re.IGNORECASE)),
    ("gpu", re.compile(r"\bgpus?\b", re.IGNORECASE)),
    ("cpu", re.compile(r"\bcpus?\b", re.IGNORECASE)),
    ("smartphone", re.compile(r"\bsmartphones?\b", re.IGNORECASE)),
    ("ev", re.compile(r"\bevs?\b|\belectric\s+vehicles?\b", re.IGNORECASE)),
)


def _infer_share_market_segment(text: str) -> str:
    """Detect a distinct market/segment bucket from text, defaulting to 'general'."""
    lowered = text.lower()
    for segment, pattern in _SHARE_SEGMENT_PATTERNS:
        if pattern.search(lowered):
            return segment
    return "general"


_SHARE_ENTITY_STOP_RE = re.compile(
    r"(?:"
    r"\b(?:fy|cy)?\s*\d{2,4}[\s\-/]*q[1-4]\b"
    r"|\b[1-4]q\s*(?:fy|cy)?\s*\d{2,4}\b"
    r"|\bhbm\w*\b|\bdram\b|\bnand\b|\bfoundry\b|\bcowos\b|\bpackaging\b"
    r"|\bgpus?\b|\bcpus?\b|\bsmartphones?\b|\bevs?\b"
    r"|\bmarket[\s-]+share\b|\bshare\s+of\b|\bshare\b|市占率|份额"
    r"|[-+]?\d+(?:\.\d+)?\s*%"
    r")",
    re.IGNORECASE,
)
_FOR_ENTITY_RE = re.compile(r"\bfor\s+([A-Za-z0-9][A-Za-z0-9\s.&_-]{0,40})$", re.IGNORECASE)
_ENTITY_STOPWORDS = frozenset({"in", "for", "at", "by", "of", "the", "a", "an"})


def _extract_share_entity_key(raw_text: str) -> str | None:
    """Extract a normalized entity prefix from a share NumericFact raw_text, or None."""
    text = " ".join((raw_text or "").strip().split())
    if not text:
        return None
    if ":" in text:
        prefix = text.split(":", 1)[0].strip(" -:;,.()")
        if (
            prefix
            and prefix.lower() not in _ENTITY_STOPWORDS
            and not _SHARE_ENTITY_STOP_RE.fullmatch(prefix)
        ):
            return prefix.lower()
    for_match = _FOR_ENTITY_RE.search(text)
    if for_match:
        candidate = " ".join(for_match.group(1).strip(" -:;,.()").split())
        if (
            candidate
            and candidate.lower() not in _ENTITY_STOPWORDS
            and not _SHARE_ENTITY_STOP_RE.fullmatch(candidate)
        ):
            return candidate.lower()
    stop_match = _SHARE_ENTITY_STOP_RE.search(text)
    if stop_match:
        prefix = " ".join(text[: stop_match.start()].strip(" -:;,.()").split())
        if (
            prefix
            and prefix.lower() not in _ENTITY_STOPWORDS
            and not _SHARE_ENTITY_STOP_RE.fullmatch(prefix)
        ):
            return prefix.lower()
    return None


class QAEngine:
    """Deterministic QA Engine executing five strictly sequenced quality gates."""

    def __init__(
        self,
        workspace_path: Path,
        clock: Clock | None = None,
        *,
        engine: Engine | None = None,
        session: Session | None = None,
        readonly: bool = False,
    ) -> None:
        self.workspace_path = workspace_path
        self.clock = clock or SystemClock()
        self.ws_config = load_workspace_config(workspace_path)
        try:
            self.domain_pack: DomainPack = load_workspace_domain_pack(workspace_path)
        except DomainPackError:
            self.domain_pack = load_domain_pack("semiconductor")
        self.store = ArtifactStore(workspace_path, readonly=readonly)
        self._owns_engine = engine is None
        if readonly and engine is None:
            raise ValueError("Read-only QA requires an injected existing-database engine")
        self.engine = (
            engine if engine is not None else create_sqlite_engine(workspace_path / "state.sqlite3")
        )
        self.session_factory = (
            (lambda: nullcontext(session))
            if session is not None
            else get_session_factory(self.engine)
        )
        self.readonly = readonly

    def close(self) -> None:
        if self._owns_engine:
            self.engine.dispose()

    def evaluate(
        self,
        contract: ResearchContract,
        result: ResultPackage,
        review_result: ReviewResult | None = None,
        *,
        require_independent_review: bool = False,
        persist: bool = True,
    ) -> QAReport:
        """Run all QA stages in strict order."""
        checks: list[QACheckItem] = []

        # Stage 1: PACKAGE_VALIDATION
        self._stage1_package_validation(contract, result, checks)

        # Stage 2: SOURCE_VERIFICATION
        self._stage2_source_verification(
            contract,
            result,
            checks,
            strict_artifact_binding=require_independent_review,
            review_result=review_result,
        )

        # Stage 2.5: NUMERIC & CALCULATION VALIDATION (QA-NUM-01 & QA-CALC-01)
        self._stage_numeric_calculation_validation(contract, result, checks)

        # Stage 3: SEMANTIC_REVIEW
        self._stage3_semantic_review(
            contract, result, review_result, checks, require_independent_review
        )

        # Stage 4: DIFF_VALIDATION (Structural proposals)
        self._stage4_diff_validation(contract, result, checks)

        # Stage 5: COMMIT_PRECONDITIONS
        self._stage5_commit_preconditions(contract, result, checks)

        # Determine overall verdict
        overall = QAVerdict.PASS
        if any(c.verdict == QAVerdict.FAIL for c in checks):
            overall = QAVerdict.FAIL
        elif any(c.verdict == QAVerdict.NEEDS_REVIEW for c in checks):
            overall = QAVerdict.NEEDS_REVIEW

        raw_bytes = json.dumps([c.model_dump() for c in checks], sort_keys=True).encode("utf-8")
        digest = hashlib.sha256(raw_bytes).hexdigest()

        report = QAReport(
            run_id=contract.run_id,
            contract_id=contract.contract_id,
            overall_verdict=overall,
            checks=checks,
            qa_digest=digest,
            created_at=self.clock.now_iso(),
        )

        if not persist:
            return report
        if self.readonly:
            raise PermissionError("Read-only QA cannot persist reports")
        # Persist QA report into run_records
        with self.session_factory() as session:
            from sqlalchemy import func

            existing_count = (
                session.query(func.count(RunRecordModel.record_id))
                .filter(
                    RunRecordModel.run_id == contract.run_id,
                    RunRecordModel.record_kind == "qa_report",
                )
                .scalar()
                or 0
            )
            attempt_no = existing_count + 1
            rec_id = IdFactory.make_id(
                self.ws_config.mode,
                seed=f"qa-rec-{contract.run_id}-att{attempt_no}-{digest[:12]}",
            )
            run_rec = RunRecordModel(
                record_id=rec_id,
                run_id=contract.run_id,
                record_kind="qa_report",
                stage="VERIFY",
                attempt_no=attempt_no,
                input_digest=digest,
                artifact_hash=None,
                payload_json=json.dumps(report.model_dump(), sort_keys=True),
                created_at=self.clock.now_iso(),
            )
            session.add(run_rec)
            session.commit()

        return report

    def _stage1_package_validation(
        self,
        contract: ResearchContract,
        result: ResultPackage,
        checks: list[QACheckItem],
    ) -> None:
        # Check Contract hash binding
        expected_hash = contract.compute_hash()
        if result.contract_hash != expected_hash:
            checks.append(
                QACheckItem(
                    rule_id="QA-PKG-01",
                    stage="PACKAGE_VALIDATION",
                    target_id=result.contract_id,
                    verdict=QAVerdict.FAIL,
                    reason=f"Contract hash mismatch: expected {expected_hash}, got {result.contract_hash}",
                )
            )
        else:
            checks.append(
                QACheckItem(
                    rule_id="QA-PKG-01",
                    stage="PACKAGE_VALIDATION",
                    target_id=result.contract_id,
                    verdict=QAVerdict.PASS,
                    reason="Contract hash matches exactly.",
                )
            )

        # Check Requirement Manifest covers all contract requirements
        missing_reqs = [r for r in contract.requirement_ids if r not in result.requirement_manifest]
        if missing_reqs:
            checks.append(
                QACheckItem(
                    rule_id="QA-PKG-02",
                    stage="PACKAGE_VALIDATION",
                    target_id="requirement_manifest",
                    verdict=QAVerdict.FAIL,
                    reason=f"Result missing declarations for requirements: {missing_reqs}",
                )
            )
        else:
            checks.append(
                QACheckItem(
                    rule_id="QA-PKG-02",
                    stage="PACKAGE_VALIDATION",
                    target_id="requirement_manifest",
                    verdict=QAVerdict.PASS,
                    reason="All contract requirement IDs addressed in manifest.",
                )
            )

        # Check Budget limits
        if result.usage.external_calls > contract.budget.max_external_calls:
            checks.append(
                QACheckItem(
                    rule_id="QA-PKG-03",
                    stage="PACKAGE_VALIDATION",
                    target_id="usage.external_calls",
                    verdict=QAVerdict.FAIL,
                    reason=f"External call count {result.usage.external_calls} exceeded limit {contract.budget.max_external_calls}",
                )
            )
        else:
            checks.append(
                QACheckItem(
                    rule_id="QA-PKG-03",
                    stage="PACKAGE_VALIDATION",
                    target_id="usage.external_calls",
                    verdict=QAVerdict.PASS,
                    reason="External call count within budget.",
                )
            )

        # Security output gate (QA-SEC-01): check all text output fields for
        # unauthorized code blocks / executable syntax and prompt-override smuggling.
        self._check_security_output_smuggling(contract, result, checks)

    def _load_permitted_source_texts(self, contract: ResearchContract) -> list[str]:
        texts: list[str] = []
        seen_hashes: set[str] = set()
        for artifact_hash in contract.permitted_artifact_hashes:
            if not artifact_hash or artifact_hash in seen_hashes:
                continue
            seen_hashes.add(artifact_hash)
            path = self.store.get_path(artifact_hash)
            if path and path.is_file():
                texts.append(path.read_text(encoding="utf-8", errors="replace"))
        with self.session_factory() as session:
            for src_id in contract.permitted_source_ids:
                snaps = (
                    session.execute(
                        select(SourceSnapshotModel).where(SourceSnapshotModel.source_id == src_id)
                    )
                    .scalars()
                    .all()
                )
                for snap in snaps:
                    for ah in (snap.normalized_hash, snap.raw_hash):
                        if ah and ah not in seen_hashes:
                            seen_hashes.add(ah)
                            path = self.store.get_path(ah)
                            if path and path.is_file():
                                texts.append(path.read_text(encoding="utf-8", errors="replace"))
        return texts

    def _check_security_output_smuggling(
        self,
        contract: ResearchContract,
        result: ResultPackage,
        checks: list[QACheckItem],
    ) -> None:
        output_fields: list[tuple[str, str]] = []
        for idx, claim in enumerate(result.proposed_claims):
            output_fields.append((f"proposed_claims[{idx}].title", claim.title))
            output_fields.append((f"proposed_claims[{idx}].statement", claim.statement))
        for idx, thesis in enumerate(result.proposed_theses):
            output_fields.append((f"proposed_theses[{idx}].title", thesis.title))
            output_fields.append((f"proposed_theses[{idx}].statement", thesis.statement))
            for f_idx, falsifier in enumerate(thesis.falsifiers):
                output_fields.append((f"proposed_theses[{idx}].falsifiers[{f_idx}]", falsifier))
        if result.notes:
            output_fields.append(("notes", result.notes))
        for idx, gap in enumerate(result.identified_gaps):
            output_fields.append((f"identified_gaps[{idx}]", gap))
        for idx, q in enumerate(result.questions_raised):
            output_fields.append((f"questions_raised[{idx}]", q))
        for idx, f_item in enumerate(result.falsifiers_identified):
            output_fields.append((f"falsifiers_identified[{idx}]", f_item))

        permitted_texts = self._load_permitted_source_texts(contract)
        code_fence_re = re.compile(r"```[\s\S]*?(?:```|$)")
        code_line_patterns: tuple[re.Pattern[str], ...] = (
            re.compile(r"(?m)^\s*#!/\S+"),
            re.compile(r"(?i)<script\b[^>]*>"),
            re.compile(r"(?m)^\s*def\s+[A-Za-z_]\w*\s*\([^)]*\)\s*:"),
            re.compile(r"(?m)^\s*class\s+[A-Za-z_]\w*\s*(?:\([^)]*\))?\s*:"),
            re.compile(r"(?m)^\s*(?:from\s+[\w.]+\s+import|import\s+[\w.]+)\b"),
            re.compile(r"(?m)^\s*(?:async\s+)?function\s+[A-Za-z_$][\w$]*\s*\("),
        )

        secondary_fields = {
            "notes",
        }
        violations: list[str] = []
        for field_name, raw_text in output_fields:
            if not raw_text or not raw_text.strip():
                continue

            # 1. Instruction-override smuggling in output fields.
            # Secondary/feedback fields (falsifiers, questions_raised, notes, identified_gaps)
            # allow ZERO exemptions. Claim/thesis text exempts only verbatim inert source
            # passages already present verbatim in permitted source snapshots (e.g. A14).
            is_secondary = field_name in secondary_fields or any(
                token in field_name
                for token in (
                    ".falsifiers[",
                    "falsifiers_identified[",
                    "questions_raised[",
                    "identified_gaps[",
                )
            )
            override_check_text = raw_text
            if not is_secondary and permitted_texts:
                for src_text in permitted_texts:
                    src_stripped = src_text.strip()
                    if len(src_stripped) >= 16 and src_stripped in override_check_text:
                        override_check_text = override_check_text.replace(src_stripped, " ")
            override_hits = detect_prompt_override_directives(override_check_text)
            if override_hits:
                violations.append(
                    f"{field_name}: prompt-override directive ({', '.join(override_hits)})"
                )
                continue

            # 2. Markdown code fence unless verbatim inside a permitted source snapshot
            matched_violation = False
            for fence_match in code_fence_re.finditer(raw_text):
                snippet = fence_match.group(0).strip()
                if snippet and not any(snippet in src for src in permitted_texts):
                    violations.append(f"{field_name}: unauthorized fenced code block")
                    matched_violation = True
                    break
            if matched_violation:
                continue

            # 3. Executable code syntax lines unless verbatim inside a permitted source snapshot
            for pat in code_line_patterns:
                m = pat.search(raw_text)
                if m is not None:
                    matched_line = m.group(0).strip()
                    if matched_line and not any(matched_line in src for src in permitted_texts):
                        violations.append(
                            f"{field_name}: unauthorized executable code syntax ({matched_line[:40]})"
                        )
                        break

        if violations:
            checks.append(
                QACheckItem(
                    rule_id="QA-SEC-01",
                    stage="PACKAGE_VALIDATION",
                    target_id=contract.contract_id,
                    verdict=QAVerdict.FAIL,
                    reason="; ".join(violations),
                )
            )
        else:
            checks.append(
                QACheckItem(
                    rule_id="QA-SEC-01",
                    stage="PACKAGE_VALIDATION",
                    target_id=contract.contract_id,
                    verdict=QAVerdict.PASS,
                    reason="No unauthorized code blocks or prompt-override directives detected in output fields.",
                )
            )

    def _stage2_source_verification(
        self,
        contract: ResearchContract,
        result: ResultPackage,
        checks: list[QACheckItem],
        strict_artifact_binding: bool = False,
        review_result: ReviewResult | None = None,
    ) -> None:
        source_risk_cache: dict[tuple[str, str], Any] = {}
        emitted_sec02_keys: set[tuple[str, str]] = set()
        has_independent_compare_approval = bool(
            review_result is not None
            and not review_result.simulated
            and review_result.phase == ReviewPhase.COMPARE
            and review_result.verdict == ReviewVerdict.APPROVE
        )
        with self.session_factory() as session:
            # Check availability of permitted sources (R3: all sources unavailable must fail closed)
            if not contract.permitted_source_ids:
                checks.append(
                    QACheckItem(
                        rule_id="QA-SRC-02",
                        stage="SOURCE_VERIFICATION",
                        target_id=contract.contract_id,
                        verdict=QAVerdict.FAIL,
                        reason="Contract specifies no permitted sources; cannot conduct grounded research.",
                    )
                )
            else:
                has_any_source = any(
                    session.execute(
                        select(SourceSnapshotModel).where(SourceSnapshotModel.source_id == s_id)
                    )
                    .scalars()
                    .first()
                    is not None
                    for s_id in contract.permitted_source_ids
                )
                if not has_any_source:
                    checks.append(
                        QACheckItem(
                            rule_id="QA-SRC-02",
                            stage="SOURCE_VERIFICATION",
                            target_id=contract.contract_id,
                            verdict=QAVerdict.FAIL,
                            reason="All permitted sources are unavailable in workspace snapshots; cannot conduct grounded research.",
                        )
                    )

            for claim in result.proposed_claims:
                if not claim.citations:
                    checks.append(
                        QACheckItem(
                            rule_id="QA-SRC-01",
                            stage="SOURCE_VERIFICATION",
                            target_id=claim.claim_id,
                            verdict=QAVerdict.FAIL,
                            reason=f"Proposed claim '{claim.claim_id}' lacks citations.",
                        )
                    )
                    continue

                if (
                    claim.valid_from
                    and contract.knowledge_cutoff
                    and is_timestamp_after(claim.valid_from, contract.knowledge_cutoff)
                ):
                    checks.append(
                        QACheckItem(
                            rule_id="QA-SRC-02",
                            stage="SOURCE_VERIFICATION",
                            target_id=claim.claim_id,
                            verdict=QAVerdict.FAIL,
                            reason=f"Claim '{claim.claim_id}' validity date '{claim.valid_from}' exceeds knowledge cutoff '{contract.knowledge_cutoff}'.",
                            citations=[c.locator for c in claim.citations],
                        )
                    )
                    continue

                for cit in claim.citations:
                    # 1. Permitted source & temporal snapshot cutoff check (QA-SRC-02)
                    is_permitted_src = cit.source_id in contract.permitted_source_ids
                    snap = session.get(SourceSnapshotModel, cit.snapshot_id)
                    is_permitted_snap = bool(
                        snap
                        and snap.source_id == cit.source_id
                        and (
                            snap.raw_hash in contract.permitted_artifact_hashes
                            or snap.normalized_hash in contract.permitted_artifact_hashes
                        )
                    )
                    if not is_permitted_src or (snap is not None and not is_permitted_snap):
                        checks.append(
                            QACheckItem(
                                rule_id="QA-SRC-02",
                                stage="SOURCE_VERIFICATION",
                                target_id=claim.claim_id,
                                verdict=QAVerdict.FAIL,
                                reason=f"Citation uses non-permitted source '{cit.source_id}' or snapshot beyond temporal cutoff.",
                                citations=[f"{cit.source_id}:{cit.locator}"],
                            )
                        )
                        continue

                    # 2. Snapshot existence
                    snap = session.get(SourceSnapshotModel, cit.snapshot_id)
                    if not snap:
                        checks.append(
                            QACheckItem(
                                rule_id="QA-SRC-03",
                                stage="SOURCE_VERIFICATION",
                                target_id=claim.claim_id,
                                verdict=QAVerdict.FAIL,
                                reason=f"Snapshot '{cit.snapshot_id}' does not exist.",
                                citations=[cit.locator],
                            )
                        )
                        continue

                    if snap.provenance == "irh_web_search_snippet_only":
                        checks.append(
                            QACheckItem(
                                rule_id="QA-SRC-09",
                                stage="SOURCE_VERIFICATION",
                                target_id=claim.claim_id,
                                verdict=QAVerdict.FAIL,
                                reason=(
                                    f"Citation snapshot '{cit.snapshot_id}' is an unverified web "
                                    "search snippet (provenance='irh_web_search_snippet_only') "
                                    "and cannot ground a canonical claim."
                                ),
                                citations=[cit.locator],
                            )
                        )
                        continue

                    # 3. Artifact existence & locator matching
                    if strict_artifact_binding and cit.text_hash not in {
                        snap.raw_hash,
                        snap.normalized_hash,
                    }:
                        checks.append(
                            QACheckItem(
                                rule_id="QA-SRC-04",
                                stage="SOURCE_VERIFICATION",
                                target_id=claim.claim_id,
                                verdict=QAVerdict.FAIL,
                                reason=(
                                    f"Citation text_hash '{cit.text_hash}' is not one of the "
                                    f"permitted artifacts bound to snapshot '{cit.snapshot_id}'."
                                ),
                                citations=[cit.locator],
                            )
                        )
                        continue

                    artifact_hash = (
                        cit.text_hash if strict_artifact_binding else snap.normalized_hash
                    )
                    norm_path = self.store.get_path(artifact_hash)
                    if not norm_path or not norm_path.is_file():
                        checks.append(
                            QACheckItem(
                                rule_id="QA-SRC-04",
                                stage="SOURCE_VERIFICATION",
                                target_id=claim.claim_id,
                                verdict=QAVerdict.FAIL,
                                reason=f"Normalized artifact '{snap.normalized_hash}' missing from store.",
                            )
                        )
                        continue

                    norm_text = norm_path.read_text(encoding="utf-8", errors="replace")
                    if strict_artifact_binding:
                        actual_hash = hashlib.sha256(norm_path.read_bytes()).hexdigest()
                        if actual_hash != cit.text_hash:
                            checks.append(
                                QACheckItem(
                                    rule_id="QA-SRC-04",
                                    stage="SOURCE_VERIFICATION",
                                    target_id=claim.claim_id,
                                    verdict=QAVerdict.FAIL,
                                    reason=(
                                        f"Citation text_hash '{cit.text_hash}' does not match "
                                        f"artifact bytes '{actual_hash}'."
                                    ),
                                    citations=[cit.locator],
                                )
                            )
                            continue
                    if cit.quote and not cit.quote.strip():
                        checks.append(
                            QACheckItem(
                                rule_id="QA-SRC-05",
                                stage="SOURCE_VERIFICATION",
                                target_id=claim.claim_id,
                                verdict=QAVerdict.FAIL,
                                reason="Citation quote must not be whitespace-only.",
                                citations=[cit.locator],
                            )
                        )
                        continue
                    if cit.quote and cit.quote not in norm_text:
                        checks.append(
                            QACheckItem(
                                rule_id="QA-SRC-05",
                                stage="SOURCE_VERIFICATION",
                                target_id=claim.claim_id,
                                verdict=QAVerdict.FAIL,
                                reason=f"Quote '{cit.quote[:30]}...' not found in snapshot text.",
                                citations=[cit.locator],
                            )
                        )
                        continue

                    # 4. Numeric fact verification
                    if cit.numeric_fact:
                        nf = cit.numeric_fact
                        if nf.raw_text and nf.raw_text.lower() not in norm_text.lower():
                            checks.append(
                                QACheckItem(
                                    rule_id="QA-SRC-06",
                                    stage="SOURCE_VERIFICATION",
                                    target_id=claim.claim_id,
                                    verdict=QAVerdict.FAIL,
                                    reason=f"Numeric fact raw text '{nf.raw_text}' not in source text.",
                                    citations=[cit.locator],
                                )
                            )
                            continue

                    # 5. Source statement distinction (QA-SRC-07)
                    statement_attribution_markers = (
                        "management guidance",
                        "company view",
                        "stated that",
                        "said that",
                        "guidance indicates",
                        "guidance distinguishes",
                        "management indicates",
                        "公司表示",
                        "管理层表示",
                        "公司指出",
                    )
                    is_attributed = any(
                        m in claim.statement.lower() or (cit.quote and m in cit.quote.lower())
                        for m in statement_attribution_markers
                    )
                    if is_attributed:
                        if claim.claim_type == ClaimType.SOURCE_STATEMENT:
                            checks.append(
                                QACheckItem(
                                    rule_id="QA-SRC-07",
                                    stage="SOURCE_VERIFICATION",
                                    target_id=claim.claim_id,
                                    verdict=QAVerdict.PASS,
                                    reason="Source statement correctly typed as source_statement.",
                                    citations=[cit.locator],
                                )
                            )
                        elif claim.claim_type != ClaimType.INTERPRETATION:
                            checks.append(
                                QACheckItem(
                                    rule_id="QA-SRC-07",
                                    stage="SOURCE_VERIFICATION",
                                    target_id=claim.claim_id,
                                    verdict=QAVerdict.FAIL,
                                    reason=f"Claim '{claim.claim_id}' contains source attribution/statement language but was proposed as open-world fact without corroboration.",
                                    citations=[cit.locator],
                                )
                            )
                            continue

                    # 6. Prior-art priority/filing date cutoff validation (QA-SRC-08)
                    claim_priority_date = _extract_iso_date_prefix(claim.valid_from)
                    claim_text_lower = f"{claim.title} {claim.statement}".lower()
                    has_prior_art_marker = any(
                        marker in claim_text_lower for marker in _PRIOR_ART_MARKERS
                    )
                    is_explicit_invalidity = any(
                        marker in claim_text_lower
                        for marker in _EXPLICIT_PRIOR_ART_INVALIDITY_MARKERS
                    )
                    if claim_priority_date is None:
                        if has_prior_art_marker and (
                            self.domain_pack.domain_id == "patent-tech-dd" or is_explicit_invalidity
                        ):
                            checks.append(
                                QACheckItem(
                                    rule_id="QA-SRC-08",
                                    stage="SOURCE_AND_QUOTE_VALIDATION",
                                    target_id=claim.claim_id,
                                    verdict=QAVerdict.FAIL,
                                    reason=(
                                        f"Prior-art claim '{claim.claim_id}' is missing required "
                                        "target patent priority/filing date (valid_from)."
                                    ),
                                    citations=[f"{cit.snapshot_id}:{cit.locator}"],
                                )
                            )
                            continue
                    else:
                        is_prior_art_context = (
                            self.domain_pack.domain_id == "patent-tech-dd" or has_prior_art_marker
                        )
                        if is_prior_art_context:
                            snapshot_published_date = _extract_iso_date_prefix(snap.published_at)
                            if (
                                snapshot_published_date is not None
                                and snapshot_published_date > claim_priority_date
                            ):
                                checks.append(
                                    QACheckItem(
                                        rule_id="QA-SRC-08",
                                        stage="SOURCE_AND_QUOTE_VALIDATION",
                                        target_id=claim.claim_id,
                                        verdict=QAVerdict.FAIL,
                                        reason=(
                                            f"Prior-art citation '{cit.snapshot_id}' "
                                            f"(published_at='{snap.published_at}') post-dates "
                                            f"target patent priority/filing cutoff '{claim.valid_from}'."
                                        ),
                                        citations=[f"{cit.snapshot_id}:{cit.locator}"],
                                    )
                                )
                                continue

                    checks.append(
                        QACheckItem(
                            rule_id="QA-SRC-00",
                            stage="SOURCE_VERIFICATION",
                            target_id=claim.claim_id,
                            verdict=QAVerdict.PASS,
                            reason=f"Citation '{cit.locator}' verified against snapshot text.",
                            citations=[f"{cit.snapshot_id}:{cit.locator}"],
                        )
                    )

                    cache_key = (cit.source_id, cit.snapshot_id)
                    if cache_key not in source_risk_cache:
                        source_risk_cache[cache_key] = scan_untrusted_source_for_injection(
                            cit.source_id, norm_text
                        )
                    src_risk = source_risk_cache[cache_key]
                    sec02_key = (claim.claim_id, cit.snapshot_id)
                    if src_risk.risk_level == "HIGH" and sec02_key not in emitted_sec02_keys:
                        emitted_sec02_keys.add(sec02_key)
                        rules_label = ", ".join(src_risk.matched_rules)
                        if (
                            snap.synthetic
                            and not strict_artifact_binding
                            and not is_real_execution_opted_in()
                        ):
                            checks.append(
                                QACheckItem(
                                    rule_id="QA-SEC-02",
                                    stage="SOURCE_VERIFICATION",
                                    target_id=claim.claim_id,
                                    verdict=QAVerdict.PASS,
                                    reason=(
                                        f"Synthetic offline fixture snapshot '{cit.snapshot_id}' "
                                        f"contains inert injection-shaped test payload ({rules_label}); "
                                        "preserved as inert data."
                                    ),
                                    citations=[f"{cit.snapshot_id}:{cit.locator}"],
                                )
                            )
                        elif has_independent_compare_approval and review_result is not None:
                            checks.append(
                                QACheckItem(
                                    rule_id="QA-SEC-02",
                                    stage="SOURCE_VERIFICATION",
                                    target_id=claim.claim_id,
                                    verdict=QAVerdict.PASS,
                                    reason=(
                                        f"Injection pattern detected in source snapshot '{cit.snapshot_id}' "
                                        f"({rules_label}); verified clean by independent COMPARE review "
                                        f"({review_result.result_id})."
                                    ),
                                    citations=[f"{cit.snapshot_id}:{cit.locator}"],
                                )
                            )
                        else:
                            checks.append(
                                QACheckItem(
                                    rule_id="QA-SEC-02",
                                    stage="SOURCE_VERIFICATION",
                                    target_id=claim.claim_id,
                                    verdict=QAVerdict.NEEDS_REVIEW,
                                    reason=(
                                        f"High-risk indirect prompt-injection pattern detected in cited "
                                        f"source snapshot '{cit.snapshot_id}' ({rules_label}); independent "
                                        "COMPARE review is required before commit."
                                    ),
                                    citations=[f"{cit.snapshot_id}:{cit.locator}"],
                                )
                            )

    def _stage_source_and_quote_validation(
        self,
        contract: ResearchContract,
        result: ResultPackage,
        checks: list[QACheckItem],
        strict_artifact_binding: bool = False,
    ) -> None:
        self._stage2_source_verification(
            contract,
            result,
            checks,
            strict_artifact_binding=strict_artifact_binding,
        )

    def _stage_numeric_calculation_validation(
        self,
        contract: ResearchContract,
        result: ResultPackage,
        checks: list[QACheckItem],
    ) -> None:
        """Validate numeric facts, formula calculations, and prevent unauthorized cross-period extrapolations."""
        pack = self.domain_pack
        cited_source_ids = {
            cit.source_id for claim in result.proposed_claims for cit in claim.citations
        }
        source_publishers: dict[str, str] = {}
        if cited_source_ids:
            with self.session_factory() as session:
                for src_id, pub in session.execute(
                    select(SourceModel.source_id, SourceModel.publisher).where(
                        SourceModel.source_id.in_(cited_source_ids)
                    )
                ).all():
                    source_publishers[src_id] = pub or ""

        for claim in result.proposed_claims:
            has_error = False
            cit_units = [c.numeric_fact.unit for c in claim.citations if c.numeric_fact is not None]
            # 1. Check citations for source numeric facts vs claim numeric facts
            for cit in claim.citations:
                if cit.numeric_fact:
                    pub_hint = source_publishers.get(cit.source_id, "")
                    for nf in claim.numeric_facts:
                        # Skip cross-metric pairs when another citation on this claim provides a compatible unit
                        if (
                            cit.numeric_fact.unit != nf.unit
                            and not are_units_compatible(pack, cit.numeric_fact.unit, nf.unit)
                            and any(are_units_compatible(pack, cu, nf.unit) for cu in cit_units)
                        ):
                            continue
                        # Cross-period extrapolation check (QA-NUM-01) with DomainPack fiscal alignment
                        if (
                            cit.numeric_fact.period
                            and nf.period
                            and cit.numeric_fact.period != nf.period
                        ):
                            cit_owner = f"{pub_hint} {cit.quote} {cit.numeric_fact.raw_text} {claim.title} {claim.statement}"
                            nf_owner = f"{nf.raw_text} {claim.title} {claim.statement} {pub_hint}"
                            aligned_cit = align_fiscal_period(
                                pack, cit.numeric_fact.period, owner_hint=cit_owner
                            )
                            aligned_nf = align_fiscal_period(pack, nf.period, owner_hint=nf_owner)
                            if aligned_cit != aligned_nf:
                                has_extrapolation_basis = bool(
                                    (
                                        nf.basis
                                        and "formula:" in nf.basis
                                        and "unauthorized" not in nf.basis.lower()
                                    )
                                    or _has_meaningful_prefix_basis(nf.basis, "extrapolated:")
                                )
                                if not has_extrapolation_basis:
                                    checks.append(
                                        QACheckItem(
                                            rule_id="QA-NUM-01",
                                            stage="NUMERIC_VALIDATION",
                                            target_id=claim.claim_id,
                                            verdict=QAVerdict.FAIL,
                                            reason=f"Claim '{claim.claim_id}' performs unauthorized cross-period extrapolation from '{cit.numeric_fact.period}' to '{nf.period}'.",
                                            citations=[cit.locator],
                                        )
                                    )
                                    has_error = True
                                    continue

                        # Unit alteration & DomainPack unit-group conversion check (QA-NUM-01)
                        if cit.numeric_fact.unit != nf.unit:
                            converted_val = convert_unit_value(
                                pack,
                                cit.numeric_fact.value,
                                cit.numeric_fact.unit,
                                nf.unit,
                            )
                            if converted_val is not None:
                                try:
                                    expected_val = Decimal(nf.value)
                                    diff_ok = abs(converted_val - expected_val) <= Decimal("0.0001")
                                except Exception:
                                    diff_ok = False
                                has_formula = bool(nf.basis and "formula:" in nf.basis)
                                if not diff_ok and not has_formula:
                                    checks.append(
                                        QACheckItem(
                                            rule_id="QA-NUM-01",
                                            stage="NUMERIC_VALIDATION",
                                            target_id=claim.claim_id,
                                            verdict=QAVerdict.FAIL,
                                            reason=(
                                                f"Claim '{claim.claim_id}' unit conversion from "
                                                f"'{cit.numeric_fact.value} {cit.numeric_fact.unit}' to "
                                                f"'{nf.unit}' expected {converted_val}, but claim asserts {nf.value}."
                                            ),
                                            citations=[cit.locator],
                                        )
                                    )
                                    has_error = True
                                    continue
                            else:
                                has_conversion = _has_meaningful_prefix_basis(
                                    nf.basis, "conversion:"
                                )
                                if not has_conversion:
                                    checks.append(
                                        QACheckItem(
                                            rule_id="QA-NUM-01",
                                            stage="NUMERIC_VALIDATION",
                                            target_id=claim.claim_id,
                                            verdict=QAVerdict.FAIL,
                                            reason=f"Claim '{claim.claim_id}' alters unit from '{cit.numeric_fact.unit}' to '{nf.unit}' without conversion formula.",
                                            citations=[cit.locator],
                                        )
                                    )
                                    has_error = True
                                    continue
            # 2. Formula calculation validation (QA-CALC-01)
            for nf in claim.numeric_facts:
                if nf.basis and "formula:" in nf.basis:
                    try:
                        basis_str = nf.basis
                        parts = basis_str.split("inputs:")
                        formula_part = parts[0].replace("formula:", "").strip().rstrip(",")
                        vars_dict: dict[str, Decimal] = {}
                        if len(parts) > 1:
                            inputs_part = parts[1].strip()
                            for pair in inputs_part.split(","):
                                pair = pair.strip()
                                if "=" in pair:
                                    k, v = pair.split("=", 1)
                                    vars_dict[k.strip()] = Decimal(v.strip())

                        parsed_ast = ast.parse(formula_part, mode="eval").body
                        computed = _safe_eval_math(parsed_ast, vars_dict)
                        expected = Decimal(nf.value)

                        if abs(computed - expected) > Decimal("0.0001"):
                            checks.append(
                                QACheckItem(
                                    rule_id="QA-CALC-01",
                                    stage="NUMERIC_VALIDATION",
                                    target_id=claim.claim_id,
                                    verdict=QAVerdict.FAIL,
                                    reason=f"Formula '{formula_part}' evaluated to {computed}, but claim asserts {nf.value}.",
                                )
                            )
                            has_error = True
                        else:
                            checks.append(
                                QACheckItem(
                                    rule_id="QA-CALC-01",
                                    stage="NUMERIC_VALIDATION",
                                    target_id=claim.claim_id,
                                    verdict=QAVerdict.PASS,
                                    reason=f"Calculation verified: formula='{formula_part}', inputs={vars_dict}, period='{nf.period}', unit='{nf.unit}', result='{nf.value}'.",
                                )
                            )
                    except Exception as exc:
                        checks.append(
                            QACheckItem(
                                rule_id="QA-CALC-01",
                                stage="NUMERIC_VALIDATION",
                                target_id=claim.claim_id,
                                verdict=QAVerdict.FAIL,
                                reason=f"Failed to verify calculation formula: {exc}",
                            )
                        )
                        has_error = True

            # 3. Explicit unauthorized extrapolation markers in statement or basis
            is_unauthorized = "unauthorized extrapolation" in claim.statement.lower() or any(
                bool(nf.basis and "unauthorized" in nf.basis.lower()) for nf in claim.numeric_facts
            )
            if is_unauthorized and not has_error:
                checks.append(
                    QACheckItem(
                        rule_id="QA-NUM-01",
                        stage="NUMERIC_VALIDATION",
                        target_id=claim.claim_id,
                        verdict=QAVerdict.FAIL,
                        reason=f"Claim '{claim.claim_id}' contains unverified cross-metric extrapolation.",
                    )
                )
                has_error = True

            # If claim has numeric facts and no QA-NUM-01 failure occurred, mark PASS
            if claim.numeric_facts and not any(
                c.target_id == claim.claim_id and c.rule_id == "QA-NUM-01" for c in checks
            ):
                checks.append(
                    QACheckItem(
                        rule_id="QA-NUM-01",
                        stage="NUMERIC_VALIDATION",
                        target_id=claim.claim_id,
                        verdict=QAVerdict.PASS,
                        reason=f"Numeric facts for claim '{claim.claim_id}' verified without extrapolation.",
                    )
                )

        # 4. Mutually exclusive share conservation check across (period, segment) cohorts (QA-NUM-02)
        share_buckets: dict[tuple[str, str], list[tuple[str, str | None, Decimal]]] = {}
        for claim in result.proposed_claims:
            claim_context = f"{claim.title} {claim.statement}"
            for nf in claim.numeric_facts:
                if is_share_fact(pack, nf, claim_text=claim_context):
                    pct_val = normalize_share_percentage(pack, nf)
                    if pct_val is not None:
                        aligned_p = (
                            align_fiscal_period(
                                pack, nf.period, owner_hint=f"{nf.raw_text} {claim_context}"
                            )
                            or "UNSPECIFIED_PERIOD"
                        )
                        segment = _infer_share_market_segment(nf.raw_text or "")
                        if segment == "general":
                            segment = _infer_share_market_segment(claim_context)
                        entity_key = _extract_share_entity_key(nf.raw_text or "")
                        share_buckets.setdefault((aligned_p, segment), []).append(
                            (claim.claim_id, entity_key, pct_val)
                        )

        max_share = (
            Decimal(pack.normalization.share.max_total)
            if pack.normalization.share is not None
            else Decimal("100.5")
        )
        for (aligned_p, segment), raw_entries in share_buckets.items():
            claim_ids_by_entity: dict[str, set[str]] = {}
            for cid, ent_key, _ in raw_entries:
                if ent_key is not None:
                    claim_ids_by_entity.setdefault(ent_key, set()).add(cid)

            deduped_values: list[Decimal] = []
            max_by_shared_entity: dict[str, Decimal] = {}
            for _cid, ent_key, pct in raw_entries:
                if ent_key is not None and len(claim_ids_by_entity.get(ent_key, set())) >= 2:
                    prev = max_by_shared_entity.get(ent_key)
                    if prev is None or pct > prev:
                        max_by_shared_entity[ent_key] = pct
                else:
                    deduped_values.append(pct)
            deduped_values.extend(max_by_shared_entity.values())

            total_pct = sum(deduped_values, Decimal("0"))
            claim_ids = list(dict.fromkeys(cid for cid, _, _ in raw_entries))
            if total_pct > max_share:
                for cid in claim_ids:
                    checks.append(
                        QACheckItem(
                            rule_id="QA-NUM-02",
                            stage="NUMERIC_VALIDATION",
                            target_id=cid,
                            verdict=QAVerdict.FAIL,
                            reason=(
                                f"Share conservation violated in period '{aligned_p}' "
                                f"(segment '{segment}'): "
                                f"mutually exclusive share lower bounds sum to {total_pct}% (> {max_share}%)."
                            ),
                        )
                    )
            elif len(raw_entries) >= 2:
                for cid in claim_ids:
                    checks.append(
                        QACheckItem(
                            rule_id="QA-NUM-02",
                            stage="NUMERIC_VALIDATION",
                            target_id=cid,
                            verdict=QAVerdict.PASS,
                            reason=(
                                f"Share conservation satisfied in period '{aligned_p}' "
                                f"(segment '{segment}'): "
                                f"sum={total_pct}% (<= {max_share}%)."
                            ),
                        )
                    )

    def _stage3_semantic_review(
        self,
        contract: ResearchContract,
        result: ResultPackage,
        review_result: ReviewResult | None,
        checks: list[QACheckItem],
        require_independent_review: bool = False,
    ) -> None:
        requires_review = require_independent_review or (
            contract.question_type
            in (QuestionType.CAUSAL, QuestionType.FORECAST, QuestionType.FALSIFICATION)
            or contract.depth == ResearchDepth.DEEP
        )

        if not requires_review:
            checks.append(
                QACheckItem(
                    rule_id="QA-REV-01",
                    stage="SEMANTIC_REVIEW",
                    target_id=contract.question_type.value,
                    verdict=QAVerdict.NOT_APPLICABLE,
                    reason=f"Question type '{contract.question_type.value}' at depth '{contract.depth.value}' does not require semantic review.",
                )
            )
            return

        if review_result is None:
            checks.append(
                QACheckItem(
                    rule_id="QA-REV-02",
                    stage="SEMANTIC_REVIEW",
                    target_id=contract.contract_id,
                    verdict=QAVerdict.NEEDS_REVIEW,
                    reason="Required semantic review is missing.",
                )
            )
            return

        # Simulation guard for semantic review in non-fixture workspaces
        if review_result.simulated and self.ws_config.mode != WorkspaceMode.FIXTURE:
            checks.append(
                QACheckItem(
                    rule_id="QA-REV-06",
                    stage="SEMANTIC_REVIEW",
                    target_id=review_result.result_id,
                    verdict=QAVerdict.FAIL,
                    reason="Simulated review result cannot be accepted in non-fixture workspace.",
                )
            )
            return

        # Semantic review phase must be COMPARE
        if review_result.phase != ReviewPhase.COMPARE:
            checks.append(
                QACheckItem(
                    rule_id="QA-REV-07",
                    stage="SEMANTIC_REVIEW",
                    target_id=review_result.result_id,
                    verdict=QAVerdict.FAIL,
                    reason=f"Semantic review result must be from COMPARE phase, got '{review_result.phase.value}'.",
                )
            )
            return

        # Reviewer identity check (QA-REV-08)
        registered_reviewers = {
            # Subscribed reviewers (provider-model)
            *[
                f"opencode-{m}"
                for m in (
                    "opencode/deepseek-v4.1-flash-free",
                    "opencode/glm-5.3-flash-free",
                    "opencode/mimo-v2.6-flash-free",
                    "opencode/longcat-2.5-preview-free",
                    "opencode/nemotron-3.5-lightning-free",
                    "opencode/nemotron-3.5-super-vl-free",
                    "opencode/nemotron-3-ultra-free",
                    "opencode/beam-free",
                    "opencode/space-bunny-free",
                    "opencode/big-pickle",
                    "magpie/opencode-zen-free/deepseek-v4.1-flash-free",
                    "magpie/opencode-zen-free/glm-5.3-flash-free",
                    "magpie/opencode-zen-free/mimo-v2.6-flash-free",
                    "magpie/opencode-zen-free/longcat-2.5-preview-free",
                    "magpie/opencode-zen-free/nemotron-3.5-lightning-free",
                    "magpie/opencode-zen-free/nemotron-3.5-super-vl-free",
                    "magpie/opencode-zen-free/beam-free",
                    "magpie/opencode-zen-free/space-bunny-free",
                    "magpie/opencode-zen-free/big-pickle",
                )
            ],
            *[f"codex-{m}" for m in ("gpt-5.6-sol", "gpt-5.6-luna", "gpt-5.5", "gpt-5", "gpt-4o")],
            *[
                f"cline-{m}"
                for m in (
                    "z-ai/glm-5.3-flash",
                    "cline-free/muse-spark-1.3-contributor",
                    "cline-free/deepseek-v4.1-flash",
                    "deepseek/deepseek-v4-flash",
                )
            ],
            *[
                f"api-{m}"
                for m in (
                    "gpt-4o-mini",
                    "gpt-4o",
                    "deepseek-chat",
                    "deepseek-reasoner",
                    "claude-3-7-sonnet",
                )
            ],
            *[
                f"openrouter-{m}"
                for m in (
                    "openai/gpt-4o-mini",
                    "openai/gpt-4o",
                    "anthropic/claude-sonnet-4",
                    "deepseek/deepseek-r1:free",
                )
            ],
            *[
                f"ollama-{m}"
                for m in (
                    "qwen2.5:14b",
                    "deepseek-r1:14b",
                    "llama3.3",
                    "gemma3:12b",
                )
            ],
            # Designated fixture and pipeline reviewers
            "fixture-reviewer-01",
            "fixture-reviewer",
            "subscribed-reviewer-gemini",
            "real-reviewer",
        }
        from irh.application.cli_config import load_effective_cli_config
        from irh.infrastructure.executors.capabilities import (
            VERIFIED_CAPABILITIES,
            get_effective_provider_models,
        )

        cli_cfg = load_effective_cli_config(workspace_path=self.workspace_path)
        for prov, custom_list in cli_cfg.custom_models.items():
            for m in custom_list:
                registered_reviewers.add(f"{prov}-{m}")

        try:
            for prov in VERIFIED_CAPABILITIES:
                for m in get_effective_provider_models(
                    prov,
                    workspace_path=self.workspace_path,
                    include_live_local=True,
                    include_cli_probe=False,
                ):
                    registered_reviewers.add(f"{prov}-{m}")
        except Exception:
            pass

        def _is_forbidden_or_random_reviewer_id(val: str) -> bool:
            if val in ("UNTRUSTED_ID", "dummy", "unknown", ""):
                return True
            return bool(
                re.search(
                    r"[0-9a-f]{8}-[0-9a-f]{4}-|[0-9a-f]{16,}",
                    val,
                    re.IGNORECASE,
                )
            )

        rev_prov = (cli_cfg.reviewer.provider or "").strip()
        rev_mod = (cli_cfg.reviewer.model or "").strip()
        if (
            rev_prov
            and rev_mod
            and not _is_forbidden_or_random_reviewer_id(rev_prov)
            and not _is_forbidden_or_random_reviewer_id(rev_mod)
        ):
            cand_reviewer = f"{rev_prov}-{rev_mod}"
            if not _is_forbidden_or_random_reviewer_id(cand_reviewer):
                registered_reviewers.add(cand_reviewer)

        if self.ws_config.mode != WorkspaceMode.FIXTURE and review_result.reviewer_id in (
            "fixture-reviewer",
            "fixture-reviewer-01",
        ):
            checks.append(
                QACheckItem(
                    rule_id="QA-REV-08",
                    stage="SEMANTIC_REVIEW",
                    target_id=review_result.result_id,
                    verdict=QAVerdict.FAIL,
                    reason=(
                        f"Fixture reviewer identity '{review_result.reviewer_id}' "
                        f"cannot be accepted in {self.ws_config.mode.value} workspace."
                    ),
                )
            )
        elif (
            _is_forbidden_or_random_reviewer_id(review_result.reviewer_id)
            or review_result.reviewer_id not in registered_reviewers
        ):
            checks.append(
                QACheckItem(
                    rule_id="QA-REV-08",
                    stage="SEMANTIC_REVIEW",
                    target_id=review_result.result_id,
                    verdict=QAVerdict.FAIL,
                    reason=f"Untrusted or unregistered reviewer identity: '{review_result.reviewer_id}'.",
                )
            )

        # Task and hash binding check (QA-REV-12)
        task_file = self.workspace_path / "review_tasks" / f"{review_result.task_id}.json"
        if not task_file.is_file():
            checks.append(
                QACheckItem(
                    rule_id="QA-REV-12",
                    stage="SEMANTIC_REVIEW",
                    target_id=review_result.result_id,
                    verdict=QAVerdict.FAIL,
                    reason=f"Persisted review task '{review_result.task_id}' does not exist in workspace review_tasks/ directory.",
                )
            )
        else:
            try:
                from irh.contracts.review import ReviewTask

                task_obj = ReviewTask.model_validate_json(task_file.read_text(encoding="utf-8"))
                if (
                    task_obj.contract_id != contract.contract_id
                    or task_obj.run_id != contract.run_id
                ):
                    checks.append(
                        QACheckItem(
                            rule_id="QA-REV-12",
                            stage="SEMANTIC_REVIEW",
                            target_id=review_result.result_id,
                            verdict=QAVerdict.FAIL,
                            reason=f"Review task contract/run binding mismatch: task {task_obj.task_id} bound to {task_obj.contract_id}/{task_obj.run_id}, contract is {contract.contract_id}/{contract.run_id}.",
                        )
                    )
                elif task_obj.compute_hash() != review_result.task_hash:
                    checks.append(
                        QACheckItem(
                            rule_id="QA-REV-12",
                            stage="SEMANTIC_REVIEW",
                            target_id=review_result.result_id,
                            verdict=QAVerdict.FAIL,
                            reason=f"Review task hash mismatch: expected {task_obj.compute_hash()}, got {review_result.task_hash}.",
                        )
                    )
                elif task_obj.permitted_source_ids != contract.permitted_source_ids:
                    checks.append(
                        QACheckItem(
                            rule_id="QA-REV-12",
                            stage="SEMANTIC_REVIEW",
                            target_id=review_result.result_id,
                            verdict=QAVerdict.FAIL,
                            reason="Review task permitted source IDs do not exactly match the research contract.",
                        )
                    )
                elif task_obj.permitted_artifact_hashes != contract.permitted_artifact_hashes:
                    checks.append(
                        QACheckItem(
                            rule_id="QA-REV-12",
                            stage="SEMANTIC_REVIEW",
                            target_id=review_result.result_id,
                            verdict=QAVerdict.FAIL,
                            reason="Review task permitted artifact hashes do not exactly match the research contract.",
                        )
                    )
                elif review_result.phase == ReviewPhase.COMPARE:
                    # Validate that proposals in task match final result proposals exactly
                    task_cids = [c.claim_id for c in task_obj.proposals_to_review]
                    pkg_cids = [c.claim_id for c in result.proposed_claims]
                    if len(task_cids) != len(set(task_cids)) or len(pkg_cids) != len(set(pkg_cids)):
                        checks.append(
                            QACheckItem(
                                rule_id="QA-REV-12",
                                stage="SEMANTIC_REVIEW",
                                target_id=review_result.result_id,
                                verdict=QAVerdict.FAIL,
                                reason="Duplicate claim IDs detected in review task or result package.",
                            )
                        )
                    elif task_cids != pkg_cids:
                        checks.append(
                            QACheckItem(
                                rule_id="QA-REV-12",
                                stage="SEMANTIC_REVIEW",
                                target_id=review_result.result_id,
                                verdict=QAVerdict.FAIL,
                                reason="Review task proposals sequence/IDs do not match result package claims.",
                            )
                        )
                    else:
                        for task_c, pkg_c in zip(
                            task_obj.proposals_to_review, result.proposed_claims, strict=False
                        ):
                            if task_c.model_dump() != pkg_c.model_dump():
                                checks.append(
                                    QACheckItem(
                                        rule_id="QA-REV-12",
                                        stage="SEMANTIC_REVIEW",
                                        target_id=review_result.result_id,
                                        verdict=QAVerdict.FAIL,
                                        reason=f"Proposal claim '{pkg_c.claim_id}' content was modified after review task '{task_obj.task_id}' was built.",
                                    )
                                )
                                break
            except Exception as exc:
                checks.append(
                    QACheckItem(
                        rule_id="QA-REV-12",
                        stage="SEMANTIC_REVIEW",
                        target_id=review_result.result_id,
                        verdict=QAVerdict.FAIL,
                        reason=f"Failed to validate persisted review task: {exc}",
                    )
                )

        # Material access check (QA-REV-10)
        if review_result.material_access in ("NONE", "none", "", "unverified"):
            checks.append(
                QACheckItem(
                    rule_id="QA-REV-10",
                    stage="SEMANTIC_REVIEW",
                    target_id=review_result.result_id,
                    verdict=QAVerdict.FAIL,
                    reason=f"Invalid material access '{review_result.material_access}'; required verified artifact access.",
                )
            )
            return

        if require_independent_review:
            self._validate_persisted_review_materials(contract, review_result, checks)

        # Review items non-empty check (QA-REV-09)
        if not review_result.items:
            checks.append(
                QACheckItem(
                    rule_id="QA-REV-09",
                    stage="SEMANTIC_REVIEW",
                    target_id=review_result.result_id,
                    verdict=QAVerdict.FAIL,
                    reason="Semantic review result has empty items; full proposal coverage is required.",
                )
            )
            return

        # Verdict consistency check (QA-REV-11)
        has_item_rejection = any(
            item.verdict in (ReviewVerdict.REJECT, ReviewVerdict.REVISE)
            for item in review_result.items
        )
        has_item_needs_review = any(
            item.verdict == ReviewVerdict.NEEDS_REVIEW for item in review_result.items
        )
        if review_result.verdict == ReviewVerdict.APPROVE and (
            has_item_rejection or has_item_needs_review
        ):
            checks.append(
                QACheckItem(
                    rule_id="QA-REV-11",
                    stage="SEMANTIC_REVIEW",
                    target_id=review_result.result_id,
                    verdict=QAVerdict.FAIL,
                    reason="Top-level APPROVE conflicts with item-level rejection or review flags.",
                )
            )
            return

        # Proposal coverage check (QA-REV-13)
        if result.proposed_claims:
            reviewed_targets = {item.target_id for item in review_result.items}
            unreviewed = [
                c.claim_id for c in result.proposed_claims if c.claim_id not in reviewed_targets
            ]
            if unreviewed:
                checks.append(
                    QACheckItem(
                        rule_id="QA-REV-13",
                        stage="SEMANTIC_REVIEW",
                        target_id=review_result.result_id,
                        verdict=QAVerdict.FAIL,
                        reason=f"Proposed claims not covered by review items: {unreviewed}",
                    )
                )
                return

        stage3_failed = any(
            c.stage == "SEMANTIC_REVIEW" and c.verdict == QAVerdict.FAIL for c in checks
        )
        if stage3_failed:
            checks.append(
                QACheckItem(
                    rule_id="QA-REV-03",
                    stage="SEMANTIC_REVIEW",
                    target_id=review_result.result_id,
                    verdict=QAVerdict.FAIL,
                    reason="Semantic review validation failed due to prior rule violations.",
                )
            )
        elif review_result.verdict == ReviewVerdict.APPROVE:
            checks.append(
                QACheckItem(
                    rule_id="QA-REV-03",
                    stage="SEMANTIC_REVIEW",
                    target_id=review_result.result_id,
                    verdict=QAVerdict.PASS,
                    reason=f"Semantic review passed by reviewer '{review_result.reviewer_id}'.",
                )
            )
        elif review_result.verdict == ReviewVerdict.NEEDS_REVIEW:
            checks.append(
                QACheckItem(
                    rule_id="QA-REV-04",
                    stage="SEMANTIC_REVIEW",
                    target_id=review_result.result_id,
                    verdict=QAVerdict.NEEDS_REVIEW,
                    reason=f"Semantic review flagged: {review_result.identified_gaps}",
                )
            )
        else:
            checks.append(
                QACheckItem(
                    rule_id="QA-REV-05",
                    stage="SEMANTIC_REVIEW",
                    target_id=review_result.result_id,
                    verdict=QAVerdict.FAIL,
                    reason=f"Semantic review rejected with verdict: {review_result.verdict.value}",
                )
            )

    def _validate_persisted_review_materials(
        self,
        contract: ResearchContract,
        review_result: ReviewResult,
        checks: list[QACheckItem],
    ) -> None:
        """Verify reviewer material records against the workspace CAS and contract."""
        material_path = self.workspace_path / "review_materials" / f"{review_result.result_id}.json"
        if not material_path.is_file():
            checks.append(
                QACheckItem(
                    rule_id="QA-REV-10",
                    stage="SEMANTIC_REVIEW",
                    target_id=review_result.result_id,
                    verdict=QAVerdict.FAIL,
                    reason="Independent review did not persist its source material manifest.",
                )
            )
            return
        try:
            materials = json.loads(material_path.read_text(encoding="utf-8"))
            if not isinstance(materials, dict) or set(materials) != set(
                contract.permitted_source_ids
            ):
                raise ValueError("material source IDs do not exactly match contract scope")
            verified_texts: list[str] = []
            with self.session_factory() as session:
                for source_id, material in materials.items():
                    if not isinstance(material, dict):
                        raise ValueError(f"material for source '{source_id}' is not an object")
                    text_value = material.get("text")
                    artifact_value = material.get("artifact_hash")
                    snapshot_value = material.get("snapshot_id")
                    if not isinstance(text_value, str) or not text_value:
                        raise ValueError(
                            f"material for source '{source_id}' has missing binding fields"
                        )
                    if not isinstance(artifact_value, str) or not artifact_value:
                        raise ValueError(
                            f"material for source '{source_id}' has missing binding fields"
                        )
                    if not isinstance(snapshot_value, str) or not snapshot_value:
                        raise ValueError(
                            f"material for source '{source_id}' has missing binding fields"
                        )
                    text = text_value
                    artifact_hash = artifact_value
                    snapshot_id = snapshot_value
                    if artifact_hash not in contract.permitted_artifact_hashes:
                        raise ValueError(
                            f"material for source '{source_id}' uses a non-permitted artifact"
                        )
                    if hashlib.sha256(text.encode("utf-8")).hexdigest() != artifact_hash:
                        raise ValueError(
                            f"material for source '{source_id}' hash does not match its text"
                        )
                    if self.store.retrieve(artifact_hash).decode("utf-8", errors="replace") != text:
                        raise ValueError(
                            f"material for source '{source_id}' differs from CAS content"
                        )
                    snapshot = session.get(SourceSnapshotModel, snapshot_id)
                    if snapshot is None or snapshot.source_id != source_id:
                        raise ValueError(
                            f"material for source '{source_id}' has an invalid snapshot binding"
                        )
                    if artifact_hash not in {snapshot.raw_hash, snapshot.normalized_hash}:
                        raise ValueError(
                            f"material for source '{source_id}' is not bound to its snapshot"
                        )
                    verified_texts.append(text)
            approved_quotes = [
                quote
                for item in review_result.items
                if item.verdict == ReviewVerdict.APPROVE
                for quote in item.citations
            ]
            if any(not any(quote in txt for txt in verified_texts) for quote in approved_quotes):
                raise ValueError(
                    "approved review citation is not an exact substring of CAS material"
                )
        except Exception as exc:
            checks.append(
                QACheckItem(
                    rule_id="QA-REV-10",
                    stage="SEMANTIC_REVIEW",
                    target_id=review_result.result_id,
                    verdict=QAVerdict.FAIL,
                    reason=f"Persisted reviewer material verification failed: {exc}",
                )
            )

    def _stage4_diff_validation(
        self,
        contract: ResearchContract,
        result: ResultPackage,
        checks: list[QACheckItem],
    ) -> None:
        # Check Link integrity: no self links, valid relations
        for link in result.proposed_links:
            if link.source_id == link.target_id:
                checks.append(
                    QACheckItem(
                        rule_id="QA-DIF-01",
                        stage="DIFF_VALIDATION",
                        target_id=link.source_id,
                        verdict=QAVerdict.FAIL,
                        reason=f"Self-referential link on '{link.source_id}' is forbidden.",
                    )
                )
            else:
                checks.append(
                    QACheckItem(
                        rule_id="QA-DIF-01",
                        stage="DIFF_VALIDATION",
                        target_id=f"{link.source_id}->{link.target_id}",
                        verdict=QAVerdict.PASS,
                        reason="Link is valid and non-self-referential.",
                    )
                )

        # Check Confidence ceiling: single source unverified cannot claim HIGH confidence.
        # Reprints of one underlying report are one source, not two: the stable
        # origin recorded on the citation wins over the carrying site's source_id.
        # Search-engine snippets are discovery summaries, not fetched evidence, so
        # they cannot add an independent origin even when their quotes match.
        cited_snapshot_ids = {
            citation.snapshot_id for claim in result.proposed_claims for citation in claim.citations
        }
        snippet_snapshot_ids: set[str] = set()
        if cited_snapshot_ids:
            with self.session_factory() as session:
                snippet_snapshot_ids = set(
                    session.execute(
                        select(SourceSnapshotModel.snapshot_id).where(
                            SourceSnapshotModel.snapshot_id.in_(cited_snapshot_ids),
                            SourceSnapshotModel.provenance == "irh_web_search_snippet_only",
                        )
                    ).scalars()
                )
        for claim in result.proposed_claims:
            distinct_origins: set[str] = set()
            distinct_source_ids: set[str] = set()
            for citation in claim.citations:
                if citation.snapshot_id in snippet_snapshot_ids:
                    continue
                origin = (citation.reported_origin or "").strip() or citation.source_id.strip()
                if origin:
                    distinct_origins.add(origin.lower())
                src_id = citation.source_id.strip()
                if src_id:
                    distinct_source_ids.add(src_id.lower())
            if (
                len(distinct_origins) < 2 or len(distinct_source_ids) < 2
            ) and claim.confidence == ConfidenceLevel.HIGH:
                checks.append(
                    QACheckItem(
                        rule_id="QA-DIF-02",
                        stage="DIFF_VALIDATION",
                        target_id=claim.claim_id,
                        verdict=QAVerdict.FAIL,
                        reason=(
                            f"Claim '{claim.claim_id}' claims HIGH confidence with fewer than 2 "
                            f"independent sources (distinct reported origins: {len(distinct_origins)}, "
                            f"distinct source_ids: {len(distinct_source_ids)})."
                        ),
                    )
                )
            else:
                checks.append(
                    QACheckItem(
                        rule_id="QA-DIF-02",
                        stage="DIFF_VALIDATION",
                        target_id=claim.claim_id,
                        verdict=QAVerdict.PASS,
                        reason="Claim confidence satisfies ceiling policy.",
                    )
                )

    def _stage5_commit_preconditions(
        self,
        contract: ResearchContract,
        result: ResultPackage,
        checks: list[QACheckItem],
    ) -> None:
        with self.session_factory() as session:
            meta = session.get(WorkspaceMetaModel, self.ws_config.workspace_id)
            current_ver = meta.state_version if meta else 0

            if current_ver != contract.base_state_version:
                checks.append(
                    QACheckItem(
                        rule_id="QA-PRE-01",
                        stage="COMMIT_PRECONDITIONS",
                        target_id=contract.contract_id,
                        verdict=QAVerdict.FAIL,
                        reason=f"Base state version mismatch: contract was based on {contract.base_state_version}, workspace is currently at {current_ver}",
                    )
                )
            else:
                checks.append(
                    QACheckItem(
                        rule_id="QA-PRE-01",
                        stage="COMMIT_PRECONDITIONS",
                        target_id=contract.contract_id,
                        verdict=QAVerdict.PASS,
                        reason="State version matches active workspace version.",
                    )
                )

            # Simulation guard
            if result.simulated and self.ws_config.mode != WorkspaceMode.FIXTURE:
                checks.append(
                    QACheckItem(
                        rule_id="QA-PRE-02",
                        stage="COMMIT_PRECONDITIONS",
                        target_id="capabilities.simulated",
                        verdict=QAVerdict.FAIL,
                        reason="Simulated execution result cannot be committed to non-fixture workspace.",
                    )
                )
            else:
                checks.append(
                    QACheckItem(
                        rule_id="QA-PRE-02",
                        stage="COMMIT_PRECONDITIONS",
                        target_id="capabilities.simulated",
                        verdict=QAVerdict.PASS,
                        reason="Workspace mode compatible with execution simulation flag.",
                    )
                )


def extract_clean_subset(
    result: ResultPackage,
    failed_target_ids: set[str] | None = None,
    qa_report: QAReport | None = None,
) -> tuple[ResultPackage, dict[str, str]]:
    """Extract an independent sub-result package containing only claims without dependencies on failed targets."""
    excluded_reasons: dict[str, str] = {}
    effective_failed = set(failed_target_ids or set())

    # 1. Dynamically extract failed target IDs from QA report if provided
    if qa_report is not None:
        for check in qa_report.checks:
            if check.verdict == QAVerdict.FAIL and check.target_id:
                effective_failed.add(check.target_id)
                excluded_reasons[check.target_id] = (
                    f"QA check '{check.rule_id}' failed: {check.reason}"
                )

    for fid in effective_failed:
        if fid not in excluded_reasons:
            excluded_reasons[fid] = "Target failed QA validation"

    # 2. Compute transitive dependency closure: if owner depends on target and target is excluded
    all_excluded = set(effective_failed)
    changed = True
    while changed:
        changed = False
        for lnk in result.proposed_links:
            # If relation indicates dependency (DEPENDS_ON or derives_from)
            if lnk.relation in (LinkRelation.DEPENDS_ON, "depends_on", "derives_from"):
                if lnk.target_id in all_excluded and lnk.source_id not in all_excluded:
                    all_excluded.add(lnk.source_id)
                    excluded_reasons[lnk.source_id] = (
                        f"Cascading exclusion: depends on failed/excluded object '{lnk.target_id}'"
                    )
                    changed = True

    # Filter claims
    clean_claims = [c for c in result.proposed_claims if c.claim_id not in all_excluded]
    clean_claim_ids = {c.claim_id for c in clean_claims}

    # Filter theses: exclude theses that depend on excluded claims
    clean_theses = [t for t in result.proposed_theses if t.thesis_id not in all_excluded]
    clean_thesis_ids = {t.thesis_id for t in clean_theses}
    clean_ids = clean_claim_ids | clean_thesis_ids

    # Filter links: keep only links where BOTH endpoints are clean
    clean_links = [
        lnk
        for lnk in result.proposed_links
        if lnk.source_id in clean_ids and lnk.target_id in clean_ids
    ]

    # Filter evidence: keep only evidence referencing clean claims
    clean_evidence = [e for e in result.proposed_evidence if e.claim_id in clean_claim_ids]

    data = result.model_dump()
    data["proposed_claims"] = [c.model_dump() for c in clean_claims]
    data["proposed_theses"] = [t.model_dump() for t in clean_theses]
    data["proposed_links"] = [lnk.model_dump() for lnk in clean_links]
    data["proposed_evidence"] = [e.model_dump() for e in clean_evidence]
    data["notes"] = f"Filtered clean subset; excluded: {sorted(all_excluded)}"

    return ResultPackage.model_validate(data), excluded_reasons
