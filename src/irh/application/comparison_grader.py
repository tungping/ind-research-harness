"""Independent, source-backed grading of actual anonymous answers.

Labels and expected dispositions are deliberately absent from the grading input.
Invalid/missing judgments are unavailable evidence, never a zero error score.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from irh.infrastructure.executors.subscribed_reviewer import (
    SubscribedReviewer,
    _canonical_quote_text,
)


class Finding(BaseModel):
    model_config = ConfigDict(extra="forbid")
    answer_quote: str
    source_quote: str
    reason: str


class AnswerAssessment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: str
    errors: list[Finding] = Field(default_factory=list)
    falsifiers: list[Finding] = Field(default_factory=list)
    confidence_errors: list[Finding] = Field(default_factory=list)
    reason: str


def grade_answer(
    reviewer: SubscribedReviewer,
    question: str,
    sources: dict[str, str],
    answer: dict[str, Any],
    evidence_dir: Path,
    reuse_existing: bool = False,
) -> AnswerAssessment:
    request = {"question": question, "sources": sources, "answer": answer}
    request_text = json.dumps(request, ensure_ascii=False, sort_keys=True)
    digest = hashlib.sha256(request_text.encode()).hexdigest()
    evidence_dir.mkdir(parents=True, exist_ok=True)
    (evidence_dir / f"{digest}.request.json").write_text(request_text, encoding="utf-8")
    if reuse_existing:
        result_path = evidence_dir / f"{digest}.result.json"
        if result_path.is_file():
            try:
                cached = AnswerAssessment.model_validate_json(
                    result_path.read_text(encoding="utf-8")
                )
            except Exception:
                cached = None
            if cached is not None and cached.status == "EVALUATED":
                return cached
    try:
        if not answer.get("statements"):
            raise ValueError("No completed answer to assess")
        prompt = (
            "INDEPENDENT ANSWER GRADING\nAssess this anonymous answer only against the supplied "
            "sources and question. Distinguish assertion from quotation, negation and correction. "
            "Do not count a refuted allegation as an endorsed error. Do not assume an omitted answer "
            "is a refutation. Count each distinct error once. Identify explicit, supported counterevidence. "
            "Assess confidence from actual confidence fields and source independence. "
            "Return strict JSON: {status: EVALUATED or NOT_EVALUATED, errors: [], falsifiers: [], "
            "confidence_errors: [], reason: string}. Every list item has answer_quote (exact excerpt "
            "from a statement), source_quote (exact excerpt from a supplied source), reason (explanation). "
            "Use NOT_EVALUATED for insufficient materials. No system labels or expected verdicts exist.\n"
            + request_text
        )
        raw = reviewer._invoke_cli(prompt)
        (evidence_dir / f"{digest}.raw.txt").write_text(raw, encoding="utf-8")
        try:
            payload = reviewer._extract_json_payload(raw)
            result = AnswerAssessment.model_validate(payload)
        except Exception as exc:
            reviewer._record_parse_status("INVALID_JSON", str(exc))
            raise
        reviewer._record_parse_status("VALID_JSON")
        if result.status not in {"EVALUATED", "NOT_EVALUATED"} or not result.reason.strip():
            raise ValueError("Invalid assessment status or missing reasoning")
        statements = answer["statements"]
        answer_anchors = [str(statement) for statement in statements]
        # Confidence findings are anchored to the structured confidence field,
        # not necessarily to prose in a statement.  Keep this explicit so a
        # scorer cannot smuggle an unrelated quote through the validation.
        confidence_values = answer.get("confidence", [])
        if isinstance(confidence_values, list):
            answer_anchors.extend(str(value) for value in confidence_values)
        normalized_answer_anchors = [_canonical_quote_text(value) for value in answer_anchors]
        normalized_sources = [_canonical_quote_text(str(source)) for source in sources.values()]
        for finding in result.errors + result.falsifiers + result.confidence_errors:
            if (
                not finding.answer_quote.strip()
                or not finding.source_quote.strip()
                or not finding.reason.strip()
                or not any(
                    _canonical_quote_text(finding.answer_quote) in anchor
                    for anchor in normalized_answer_anchors
                )
                or not any(
                    _canonical_quote_text(finding.source_quote) in source
                    for source in normalized_sources
                )
            ):
                raise ValueError("Finding is not anchored in actual answer and source")
        (evidence_dir / f"{digest}.result.json").write_text(
            result.model_dump_json(indent=2), encoding="utf-8"
        )
        return result
    except Exception as exc:
        result = AnswerAssessment(status="NOT_EVALUATED", reason=str(exc))
        (evidence_dir / f"{digest}.result.json").write_text(
            result.model_dump_json(indent=2), encoding="utf-8"
        )
        return result
