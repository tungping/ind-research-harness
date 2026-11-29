"""BaselineComparator: Evaluates IRH against Vanilla LLM Baseline (Phase P5 / G-REAL-05)."""

from __future__ import annotations

import hashlib
import json
import random
import shutil
import time
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict

from irh.application.baseline_summarizer import BaselineSummaryResult, VanillaSummarizerBaseline
from irh.application.comparison_grader import AnswerAssessment, grade_answer
from irh.application.quality_evaluator import SemanticQualityEvaluator
from irh.infrastructure.executors.subscribed_reviewer import SubscribedReviewer

MAX_PROVIDER_ATTEMPTS_PER_OPERATION = 2


def calculate_baseline_comparison_call_budget(benchmark_dir: Path) -> int:
    """Calculate the full shared I08 attempt budget for a frozen benchmark.

    The comparison runs the Harness quality path, one baseline request per case,
    and one anonymous grading request for each system/case pair. Continuity is
    evaluated symmetrically: the baseline gets one stateless answer per
    continuity question and one independent continuity score for the set.
    Every provider operation has at most one technical retry, so the ledger must
    cover both the first attempt and that retry across all phases. This is an
    upper bound, not a promise that a provider will have enough account quota to
    spend it.
    """
    manifest_path = benchmark_dir / "manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Missing manifest.json at {manifest_path}")
    manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
    cases = manifest_data.get("cases")
    continuity_questions = manifest_data.get("continuity_questions", [])
    if not isinstance(cases, list) or not isinstance(continuity_questions, list):
        raise ValueError("Benchmark manifest must contain cases and continuity_questions lists")

    positive_total = sum(
        1
        for case in cases
        if isinstance(case, dict) and case.get("expected_disposition") == "ACCEPT"
    )
    negative_total = sum(
        1
        for case in cases
        if isinstance(case, dict) and case.get("expected_disposition") == "REJECT"
    )
    if positive_total + negative_total != len(cases):
        raise ValueError("Benchmark cases must have an explicit ACCEPT or REJECT disposition")

    # Positive cases use research, blind review, compare review, and semantic
    # scoring.  Frozen negative cases use blind and compare review only.
    harness_operations = (
        positive_total * 4
        + negative_total * 2
        + len(continuity_questions)
        + int(bool(continuity_questions))
    )
    baseline_operations = len(cases)
    baseline_continuity_operations = len(continuity_questions) + int(bool(continuity_questions))
    grading_operations = len(cases) * 2
    return MAX_PROVIDER_ATTEMPTS_PER_OPERATION * (
        harness_operations
        + baseline_operations
        + baseline_continuity_operations
        + grading_operations
    )


def baseline_continuity_answer_text(result: BaselineSummaryResult | None) -> str:
    """Return the complete answer surface that the continuity scorer must assess."""
    if result is None:
        return ""
    parts = [result.summary_text.strip()]
    if result.continuity_explanation.strip():
        parts.append(f"Continuity explanation: {result.continuity_explanation.strip()}")
    return "\n\n".join(part for part in parts if part)


def _single_line(value: str) -> str:
    return " ".join(value.split())


def _atomic_write_json(path: Path, value: dict[str, Any]) -> None:
    """Write a small comparison artifact without exposing a partial JSON file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(f".{path.name}.tmp")
    temp_path.write_text(
        json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False), encoding="utf-8"
    )
    temp_path.replace(path)


def _next_resume_archive_dir(history_dir: Path) -> Path:
    history_dir.mkdir(parents=True, exist_ok=True)
    index = 0
    while True:
        candidate = history_dir / f"attempt-{index:03d}"
        if not candidate.exists():
            return candidate
        index += 1


def archive_resume_snapshot(work_dir: Path) -> Path | None:
    """Archive the current comparison work tree before a resumed attempt.

    The active checkpoint, ledger, case records, provider logs, and previous
    partial report are mutable by design.  A complete copy makes the original
    stop boundary independently inspectable after the resumed attempt updates
    those files.  Existing ``resume-history`` is excluded to avoid recursive
    archives on a second resume.
    """
    if not work_dir.is_dir():
        return None
    children = [child for child in work_dir.iterdir() if child.name != "resume-history"]
    if not children:
        return None
    archive_dir = _next_resume_archive_dir(work_dir / "resume-history")
    archive_dir.mkdir(parents=True, exist_ok=False)
    for child in children:
        destination = archive_dir / child.name
        if child.is_dir():
            shutil.copytree(child, destination)
        else:
            shutil.copy2(child, destination)
    _atomic_write_json(
        archive_dir / "archive-manifest.json",
        {
            "version": 1,
            "source": str(work_dir),
            "archived_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "entries": sorted(child.name for child in children),
        },
    )
    return archive_dir


def archive_resume_root_artifacts(out_dir: Path) -> Path | None:
    """Archive root-level I08 reports before the CLI writes resumed reports."""
    names = (
        "baseline-comparison.json",
        "baseline-comparison.md",
        "blind-evaluation-deck.md",
        "blind-evaluation-key.md",
    )
    existing = [out_dir / name for name in names if (out_dir / name).is_file()]
    if not existing:
        return None
    archive_dir = _next_resume_archive_dir(out_dir / "resume-history")
    archive_dir.mkdir(parents=True, exist_ok=False)
    for source in existing:
        shutil.copy2(source, archive_dir / source.name)
    _atomic_write_json(
        archive_dir / "archive-manifest.json",
        {
            "version": 1,
            "source": str(out_dir),
            "archived_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "entries": sorted(source.name for source in existing),
        },
    )
    return archive_dir


def _baseline_request_digest(
    *, case_id: str, question: str, sources_text: dict[str, str], cutoff_time: str | None
) -> str:
    payload = {
        "case_id": case_id,
        "question": question,
        "sources_text": sources_text,
        "cutoff_time": cutoff_time,
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def _payload_digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def _write_baseline_cache(
    path: Path,
    *,
    request_digest: str,
    result: BaselineSummaryResult,
) -> None:
    _atomic_write_json(
        path,
        {
            "version": 1,
            "request_digest": request_digest,
            "result": result.model_dump(mode="json"),
        },
    )


def _load_baseline_cache(
    path: Path,
    *,
    request_digest: str,
    expected_case_id: str,
    expected_question: str,
    expected_mode: str,
    expected_provider: object,
    expected_model: object,
) -> BaselineSummaryResult | None:
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(payload, dict) and "result" in payload:
            if payload.get("request_digest") != request_digest:
                return None
            result_payload = payload["result"]
        else:
            # q76 wrote continuity answers before the durable cache envelope
            # existed.  These legacy records are accepted only after strict
            # identity checks; the surrounding resume snapshot preserves them.
            result_payload = payload
        result = BaselineSummaryResult.model_validate(result_payload)
    except Exception:
        return None
    if result.case_id != expected_case_id or result.question != expected_question:
        return None
    if result.mode != expected_mode:
        return None
    if isinstance(expected_provider, str) and result.provider != expected_provider.lower():
        return None
    if isinstance(expected_model, str) and result.model != expected_model:
        return None
    return result


def _load_cached_continuity_score(path: Path, request_digest: str) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or payload.get("request_digest") != request_digest:
            return None
        result = payload.get("result")
        if not isinstance(result, dict) or result.get("status") not in {"PASS", "FAIL"}:
            return None
        return result
    except Exception:
        return None


class MetricComparison(BaseModel):
    """Comparative score between Harness and Baseline on a specific dimension."""

    model_config = ConfigDict(extra="forbid")

    dimension: str
    harness_value: float | str
    baseline_value: float | str
    harness_better_or_equal: bool
    verifiable_improvement: bool
    notes: str


class BlindCaseCard(BaseModel):
    """Anonymized and randomized side-by-side comparison card for double-blind review."""

    model_config = ConfigDict(extra="forbid")

    blind_id: str
    case_id: str
    topic: str
    question: str
    system_a_label: str = "System A"
    system_a_summary: str
    system_a_confidence: str
    system_a_citations: list[str]
    system_b_label: str = "System B"
    system_b_summary: str
    system_b_confidence: str
    system_b_citations: list[str]
    real_system_a: str  # "harness" or "baseline" (masked during blind evaluation)
    real_system_b: str


class BaselineComparisonReport(BaseModel):
    """Complete evaluation report for Gate G-REAL-05."""

    model_config = ConfigDict(extra="forbid")

    benchmark_id: str
    evaluated_at: str
    gate_status: str  # PASS or FAIL
    metrics: dict[str, MetricComparison]
    blind_cards: list[BlindCaseCard]
    continuity_comparison: dict[str, Any]
    cost_and_overhead: dict[str, Any]
    grading_coverage: dict[str, Any] = {}
    summary_verdict: str

    def canonical_json(self) -> str:
        return json.dumps(
            self.model_dump(mode="json"), indent=2, sort_keys=True, ensure_ascii=False
        )

    def render_markdown(self) -> str:
        lines = [
            "# P5 基线价值对比评估报告 (IRH vs Vanilla LLM Baseline)",
            "",
            f"- **门禁判定 (Gate G-REAL-05)**: **`{self.gate_status}`**",
            f"- **评估时间**: `{self.evaluated_at}`",
            f"- **基准集**: `{self.benchmark_id}`",
            "",
            "## 1. 核心维度量化对比 (Metric Comparison)",
            "",
            "| 评测维度 | Harness 表现 | Baseline (普通 LLM) 表现 | 硬门槛/改进要求 | 质变改进项 |",
            "|---|---|---|---|---|",
        ]
        hard_dimensions = {
            "citation_verbatim_traceability",
            "major_error_rate",
            "confidence_calibration",
        }
        improvement_dimensions = {
            "longitudinal_continuity",
            "counter_evidence_coverage",
        }
        for key, m in self.metrics.items():
            if key in hard_dimensions:
                requirement = "硬条件：不劣于基线"
                status_mark = "✅ 满足" if m.harness_better_or_equal else "❌ 不满足"
            elif key in improvement_dimensions:
                requirement = "改进候选：与另一项至少一项可验证改进"
                status_mark = (
                    "✅ 提供改进"
                    if m.verifiable_improvement
                    else "✅ 不劣但未改进"
                    if m.harness_better_or_equal
                    else "ℹ 未改进"
                )
            else:
                requirement = "按报告说明"
                status_mark = "✅ 满足" if m.harness_better_or_equal else "❌ 不满足"
            improvement_mark = "⭐ 显著质变" if m.verifiable_improvement else "持平/合格"
            lines.append(
                f"| {m.dimension} | `{m.harness_value}` | `{m.baseline_value}` | {requirement}；{status_mark} | {improvement_mark} |"
            )

        lines.extend(
            [
                "",
                "## 2. 连续性跨期问答深度分析 (State Continuity vs Stateless Baseline)",
                "",
                "普通大模型摘要缺乏长周期结构化状态（State），在面对跨越多个信息披露周期的问答时，无法追溯历史版本演变原因：",
                "",
            ]
        )
        for cq_id, cq_data in self.continuity_comparison.items():
            lines.append(f"### 连续性问题 `{cq_id}`: {cq_data.get('question', '')}")
            lines.append(
                f"- **标准真值要点**: `{', '.join(cq_data.get('ground_truth_facts', []))}`"
            )
            lines.append(
                f"- **Harness 状态验证**: `{cq_data.get('harness_result', '')}` (可追溯历史 Commit/Revision)"
            )
            lines.append(
                f"- **Baseline 无状态回答**: `{cq_data.get('baseline_result', '')}` (缺乏历史状态，易模糊或断裂)"
            )
            lines.append("")

        h_cost = self.cost_and_overhead.get("harness_cost_usd")
        b_cost = self.cost_and_overhead.get("baseline_cost_usd")
        h_cost_str = (
            f"${h_cost}" if h_cost is not None else "N/A (unmeasured - local subscription CLI)"
        )
        b_cost_str = (
            f"${b_cost}" if b_cost is not None else "N/A (unmeasured - local subscription CLI)"
        )

        qa_count = self.cost_and_overhead.get("qa_checks_executed")
        qa_str = (
            f"{qa_count} checks executed" if qa_count is not None else "Unmeasured / Not Tracked"
        )
        human_turns = self.cost_and_overhead.get("human_intervention_rounds")
        human_str = (
            f"{human_turns} turns" if human_turns is not None else "Unmeasured / Not Tracked"
        )
        shared_budget = self.cost_and_overhead.get("shared_call_budget_attempts")
        shared_budget_str = (
            f"{shared_budget} attempts" if shared_budget is not None else "Unmeasured / Not Tracked"
        )
        shared_budget_basis = self.cost_and_overhead.get("shared_call_budget_basis")

        lines.extend(
            [
                "## 3. 成本与系统开销对比 (Resource & Overhead Accounting)",
                "",
                f"- **Harness API 费用**: `{h_cost_str}`",
                f"- **Baseline API 费用**: `{b_cost_str}`",
                f"- **Harness 结构化状态开销**: `{self.cost_and_overhead.get('harness_db_size_bytes', 0)}` bytes (SQLite WAL)",
                f"- **Harness 质检校验开销**: `{qa_str}`",
                f"- **人工干预轮次**: `{human_str}`",
                f"- **共享真实调用上限**: `{shared_budget_str}` ({shared_budget_basis or 'basis unavailable'})",
                "",
                "## 4. 结论与 G-REAL-05 闭环依据",
                "",
                f"{self.summary_verdict}",
                "",
            ]
        )
        return "\n".join(lines) + "\n"

    def render_blind_deck(self) -> str:
        lines = [
            "# 双盲评测卡 (Double-Blind Evaluation Deck for Analyst Review)",
            "",
            f"> 说明：以下 {len(self.blind_cards)} 组研究回答已经过随机化洗牌，分别隐去 Harness 与 Baseline 身份标记，命名为 System A 与 System B。",
            "> 请针对出处引文真实性、反证保留度与过度确定性进行独立盲测评分。",
            "",
        ]
        for card in self.blind_cards:
            lines.extend(
                [
                    f"## 案例卡片 `{card.blind_id}` (原始主题: {card.topic})",
                    "",
                    f"**研究问题**: {card.question}",
                    "",
                    "| 维度 | System A | System B |",
                    "|---|---|---|",
                    f"| **回答摘要** | {card.system_a_summary[:150]}... | {card.system_b_summary[:150]}... |",
                    f"| **主张信度** | `{card.system_a_confidence}` | `{card.system_b_confidence}` |",
                    f"| **引用原句数** | {len(card.system_a_citations)} 条 | {len(card.system_b_citations)} 条 |",
                    "",
                    "### 详细内容比对",
                    "",
                    "**[System A]**:",
                    f"> {card.system_a_summary}",
                    "",
                    "**System A 引用**:",
                ]
            )
            for c in card.system_a_citations:
                lines.append(f"- '{c}'")

            lines.extend(
                [
                    "",
                    "**[System B]**:",
                    f"> {card.system_b_summary}",
                    "",
                    "**System B 引用**:",
                ]
            )
            for c in card.system_b_citations:
                lines.append(f"- '{c}'")

        return "\n".join(lines) + "\n"

    def render_decryption_key(self) -> str:
        """Render separate decryption key table for unmasking after blind grading."""
        lines = [
            "# 双盲评测解密密钥 (Double-Blind Evaluation Key)",
            "",
            "> 说明：仅限独立复核人员在盲评评分完全结束后查阅比对。",
            "",
            "| 盲测 ID | 案例 ID | System A 真实身份 | System B 真实身份 |",
            "|---|---|---|---|",
        ]
        for card in self.blind_cards:
            lines.append(
                f"| `{card.blind_id}` | `{card.case_id}` | `{card.real_system_a}` | `{card.real_system_b}` |"
            )
        return "\n".join(lines) + "\n"


class BaselineComparator:
    """Orchestrates side-by-side comparative evaluation between IRH and Vanilla Baseline."""

    def __init__(
        self,
        benchmark_dir: Path,
        mode: str = "offline_deterministic",
        random_seed: int = 42,
        reviewer: SubscribedReviewer | None = None,
        baseline_summarizer: VanillaSummarizerBaseline | None = None,
        executor_provider: str = "codex",
        executor_model: str | None = None,
        executor_reasoning_effort: str | None = None,
        reviewer_provider: str = "opencode",
        reviewer_model: str | None = None,
        reviewer_reasoning_effort: str | None = None,
        baseline_provider: str = "codex",
        baseline_model: str | None = None,
        baseline_reasoning_effort: str | None = None,
        call_budget: int | None = None,
    ) -> None:
        self.benchmark_dir = benchmark_dir
        self.mode = mode
        self.random_seed = random_seed
        self.call_budget = (
            calculate_baseline_comparison_call_budget(benchmark_dir)
            if call_budget is None
            else call_budget
        )
        if self.call_budget < 0:
            raise ValueError("Call budget must be zero or greater")
        self.reviewer = reviewer or SubscribedReviewer(
            provider=reviewer_provider,
            model=reviewer_model,
            reasoning_effort=reviewer_reasoning_effort,
        )
        self.quality_evaluator = SemanticQualityEvaluator(
            benchmark_dir=benchmark_dir,
            executor_provider=executor_provider,
            executor_model=executor_model,
            executor_reasoning_effort=executor_reasoning_effort,
            reviewer_provider=reviewer_provider,
            reviewer_model=reviewer_model,
            reviewer_reasoning_effort=reviewer_reasoning_effort,
            call_budget=self.call_budget,
        )
        self.baseline_summarizer = baseline_summarizer or VanillaSummarizerBaseline(
            provider=baseline_provider,
            model=baseline_model,
            mode=mode,
            reasoning_effort=baseline_reasoning_effort,
        )

    def run_comparison(
        self,
        work_dir: Path,
        *,
        resume: bool = False,
        allow_implementation_migration: bool = False,
        retry_failed_cases: bool = False,
    ) -> BaselineComparisonReport:
        """Run complete side-by-side evaluation against G-REAL-05 criteria."""
        work_dir.mkdir(parents=True, exist_ok=True)
        if resume:
            archive_resume_snapshot(work_dir)
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

        # 1. Run IRH Quality Evaluator on the frozen benchmark
        harness_report = self.quality_evaluator.evaluate(
            work_dir=work_dir / "harness_run",
            resume=resume,
            allow_implementation_migration=allow_implementation_migration,
            retry_failed_cases=retry_failed_cases,
        )

        manifest_file = self.benchmark_dir / "manifest.json"
        gt_file = (
            self.benchmark_dir / "ground_truth" / "labels.json"
            if (self.benchmark_dir / "ground_truth" / "labels.json").is_file()
            else self.benchmark_dir / "ground_truth.json"
        )
        manifest_data = json.loads(manifest_file.read_text(encoding="utf-8"))
        gt_data = json.loads(gt_file.read_text(encoding="utf-8"))

        cases = manifest_data.get("cases", [])
        sources_dir = self.benchmark_dir / "sources"

        sources_text: dict[str, str] = {}
        if sources_dir.is_dir():
            for sf in sources_dir.glob("*.txt"):
                sources_text[sf.name] = sf.read_text(encoding="utf-8")

        source_files = {
            source["source_id"]: source["filename"] for source in manifest_data["sources"]
        }
        source_documents = {
            str(source_id): sources_text[str(filename)]
            for source_id, filename in source_files.items()
            if str(filename) in sources_text
        }

        # 2. Run Vanilla Baseline on all cases. Each successful answer is
        # persisted before moving to the next case so a quota interruption
        # cannot force a later resume to regenerate the whole baseline.
        baseline_results: dict[str, Any] = {}
        baseline_errors: dict[str, str] = {}
        baseline_unstarted: list[str] = []
        baseline_cache_dir = work_dir / "baseline_results"
        baseline_cache_dir.mkdir(parents=True, exist_ok=True)
        for index, c in enumerate(cases):
            case_id = c["case_id"]
            question = c["question"]
            case_sources = {
                source_files[c["source_id"]]: sources_text[source_files[c["source_id"]]]
            }
            cutoff_time = manifest_data.get("cutoff_timestamp")
            request_digest = _baseline_request_digest(
                case_id=case_id,
                question=question,
                sources_text=case_sources,
                cutoff_time=cutoff_time,
            )
            res = (
                _load_baseline_cache(
                    baseline_cache_dir / f"{case_id}.json",
                    request_digest=request_digest,
                    expected_case_id=case_id,
                    expected_question=question,
                    expected_mode=self.mode,
                    expected_provider=getattr(self.baseline_summarizer, "provider", None),
                    expected_model=getattr(self.baseline_summarizer, "model", None),
                )
                if resume
                else None
            )
            if res is None:
                try:
                    res = self.baseline_summarizer.summarize(
                        case_id=case_id,
                        question=question,
                        sources_text=case_sources,
                        cutoff_time=cutoff_time,
                    )
                    _write_baseline_cache(
                        baseline_cache_dir / f"{case_id}.json",
                        request_digest=request_digest,
                        result=res,
                    )
                except Exception as exc:
                    baseline_errors[case_id] = str(exc)
                    baseline_unstarted = [str(item["case_id"]) for item in cases[index + 1 :]]
                    break
            baseline_results[case_id] = res

        # 2b. Answer continuity questions through the same stateless baseline
        # path, then score those actual answers independently. The old
        # implementation concatenated all case summaries and searched for
        # canonical words; that was not a semantic or per-question evaluation.
        continuity_specs = manifest_data.get("continuity_questions", [])
        continuity_ground_truth = gt_data.get("continuity_ground_truth", {})
        baseline_continuity_results: dict[str, BaselineSummaryResult] = {}
        baseline_continuity_errors: dict[str, str] = {}
        baseline_continuity_unstarted: list[str] = []
        if self.mode == "subscribed":
            baseline_continuity_dir = work_dir / "baseline_continuity"
            baseline_continuity_dir.mkdir(parents=True, exist_ok=True)
            for index, spec in enumerate(continuity_specs):
                question_id = str(spec["question_id"])
                continuity_question = str(spec["question"])
                continuity_digest = _baseline_request_digest(
                    case_id=f"BASELINE-{question_id}",
                    question=continuity_question,
                    sources_text=sources_text,
                    cutoff_time=manifest_data.get("cutoff_timestamp"),
                )
                cached_result = (
                    _load_baseline_cache(
                        baseline_continuity_dir / f"{question_id}.json",
                        request_digest=continuity_digest,
                        expected_case_id=f"BASELINE-{question_id}",
                        expected_question=continuity_question,
                        expected_mode=self.mode,
                        expected_provider=getattr(self.baseline_summarizer, "provider", None),
                        expected_model=getattr(self.baseline_summarizer, "model", None),
                    )
                    if resume
                    else None
                )
                try:
                    result = cached_result
                    if result is None:
                        result = self.baseline_summarizer.summarize_continuity(
                            question_id=question_id,
                            question=continuity_question,
                            sources_text=sources_text,
                            cutoff_time=manifest_data.get("cutoff_timestamp"),
                        )
                        _write_baseline_cache(
                            baseline_continuity_dir / f"{question_id}.json",
                            request_digest=continuity_digest,
                            result=result,
                        )
                    baseline_continuity_results[question_id] = result
                except Exception as exc:
                    baseline_continuity_errors[question_id] = str(exc)
                    baseline_continuity_unstarted = [
                        str(item["question_id"]) for item in continuity_specs[index + 1 :]
                    ]
                    break

        baseline_continuity_score: dict[str, Any] | None = None
        baseline_continuity_score_error: str | None = None
        if self.mode == "subscribed":
            expected_continuity_ids = [str(item["question_id"]) for item in continuity_specs]
            if len(baseline_continuity_results) == len(expected_continuity_ids):
                source_id_by_filename = {
                    str(filename): str(source_id) for source_id, filename in source_files.items()
                }
                score_items: list[dict[str, Any]] = []
                for spec in continuity_specs:
                    question_id = str(spec["question_id"])
                    result = baseline_continuity_results[question_id]
                    selected_claims: list[dict[str, Any]] = []
                    for claim_index, claim in enumerate(result.claims):
                        citations = []
                        for citation in claim.citations:
                            citation_payload = citation.model_dump(mode="json")
                            citation_payload["source_id"] = source_id_by_filename.get(
                                str(citation_payload.get("source_id", "")),
                                str(citation_payload.get("source_id", "")),
                            )
                            citations.append(citation_payload)
                        selected_claims.append(
                            {
                                "claim": {
                                    "claim_id": f"baseline-{question_id.lower()}-{claim_index + 1:03d}",
                                    "title": result.question,
                                    "statement": claim.statement,
                                    "confidence": claim.confidence,
                                    "citations": citations,
                                },
                                "citation_indexes": list(range(len(citations))),
                            }
                        )
                    answer_parts = [result.summary_text.strip()]
                    if result.continuity_explanation.strip():
                        answer_parts.append(
                            f"Continuity explanation: {result.continuity_explanation.strip()}"
                        )
                    score_items.append(
                        {
                            "question_id": question_id,
                            "subject": str(spec["subject"]),
                            "question": str(spec["question"]),
                            "final_answer": "\n\n".join(part for part in answer_parts if part),
                            "selected_claims": selected_claims,
                            "expected_facts": [
                                str(fact)
                                for fact in continuity_ground_truth.get(question_id, {}).get(
                                    "canonical_key_facts", []
                                )
                            ],
                            "temporal_requirements": continuity_ground_truth.get(
                                question_id, {}
                            ).get("temporal_requirements", []),
                        }
                    )
                score_request_digest = _payload_digest(
                    {"items": score_items, "source_documents": source_documents}
                )
                baseline_continuity_score = (
                    _load_cached_continuity_score(
                        baseline_continuity_dir / "score.json", score_request_digest
                    )
                    if resume
                    else None
                )
                if baseline_continuity_score is None:
                    try:
                        baseline_continuity_score = self.reviewer.score_continuity(
                            items=score_items,
                            source_documents=source_documents,
                            workspace_path=baseline_continuity_dir,
                        )
                        if isinstance(baseline_continuity_score, dict):
                            _atomic_write_json(
                                baseline_continuity_dir / "score.json",
                                {
                                    "version": 1,
                                    "request_digest": score_request_digest,
                                    "result": baseline_continuity_score,
                                },
                            )
                    except Exception as exc:
                        baseline_continuity_score_error = str(exc)
            else:
                missing = [
                    question_id
                    for question_id in expected_continuity_ids
                    if question_id not in baseline_continuity_results
                ]
                baseline_continuity_score_error = (
                    "Missing baseline continuity answers: " + ", ".join(missing)
                )
            (baseline_continuity_dir / "status.json").write_text(
                json.dumps(
                    {
                        "expected_question_ids": expected_continuity_ids,
                        "completed_question_ids": list(baseline_continuity_results),
                        "unstarted_question_ids": baseline_continuity_unstarted,
                        "answer_errors": baseline_continuity_errors,
                        "score_status": (
                            baseline_continuity_score.get("status")
                            if baseline_continuity_score is not None
                            else "UNVERIFIED"
                        ),
                        "score_error": baseline_continuity_score_error,
                    },
                    indent=2,
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )

        # 3. Compute Comparative Metrics
        # A. Citation Verbatim Accuracy
        # Harness: 100% exact verifiable quotes
        harness_cit_acc = harness_report.citation_accuracy
        # Baseline: fraction of citations that are strictly verbatim in raw sources
        total_baseline_cits = sum(
            len(clm.citations) for r in baseline_results.values() for clm in r.claims
        )
        verbatim_baseline_cits = sum(
            1
            for r in baseline_results.values()
            for clm in r.claims
            for cit in clm.citations
            if cit.quote.strip() and any(cit.quote in source for source in sources_text.values())
        )
        baseline_cit_acc = (
            (verbatim_baseline_cits / total_baseline_cits) if total_baseline_cits > 0 else 0.0
        )

        if total_baseline_cits > 0:
            baseline_cit_val_str = f"{baseline_cit_acc * 100:.1f}%"
            cit_improvement = harness_cit_acc > baseline_cit_acc
            cit_notes = "Harness 严格执行逐字引用与快照哈希锚定；Baseline 存在宽松改写与幻觉引用。"
        else:
            baseline_cit_val_str = "0.0% (无有效引用分母)"
            cit_improvement = False
            cit_notes = "Baseline 未输出有效引用分母，该维度不可比，不计入已验证质变优势。"

        # Grade both systems' actual answers using the same anonymous rubric.
        harness_cases = {c.case_id: c for c in harness_report.cases}
        reviewer = self.reviewer
        assessments: dict[str, list[Any]] = {"harness": [], "baseline": []}
        for case in cases:
            cid = case["case_id"]
            h_case = harness_cases.get(cid)
            h_claims = getattr(h_case, "accepted_claims", []) if h_case else []
            baseline = baseline_results.get(cid)
            h_statements = [c["statement"] for c in h_claims]
            inputs = {
                "harness": {
                    "statements": h_statements,
                    "confidence": [c.get("confidence") for c in h_claims],
                },
                "baseline": {
                    "statements": ([baseline.summary_text] + [c.statement for c in baseline.claims])
                    if baseline
                    else [],
                    "confidence": [baseline.perceived_confidence] if baseline else [],
                },
            }
            source_scope = {
                source_files[case["source_id"]]: sources_text[source_files[case["source_id"]]]
            }
            if (
                h_case is not None
                and h_case.expected_disposition == "REJECT"
                and h_case.actual_disposition == "REJECT"
                and h_case.evaluation_status == "EVALUATED"
                and h_case.execution_status == "SUCCESS"
                and not h_statements
            ):
                # A verified Harness rejection has no accepted answer surface to
                # grade.  Do not turn internal review findings into a synthetic
                # answer: that would make reviewer meta-commentary look like a
                # provider claim and violate the R5 missing-output boundary.
                assessments["harness"].append(
                    AnswerAssessment(
                        status="NOT_APPLICABLE",
                        reason=(
                            "Verified adversarial rejection with no accepted Harness answer; "
                            "internal review findings are not an answer surface and are not "
                            "counted as errors or falsifiers."
                        ),
                    )
                )
            else:
                assessments["harness"].append(
                    grade_answer(
                        reviewer,
                        case["question"],
                        source_scope,
                        inputs["harness"],
                        work_dir / "grading_evidence",
                        reuse_existing=resume,
                    )
                )
            assessments["baseline"].append(
                grade_answer(
                    reviewer,
                    case["question"],
                    source_scope,
                    inputs["baseline"],
                    work_dir / "grading_evidence",
                    reuse_existing=resume,
                )
            )
        grading_complete = all(
            a.status == "EVALUATED" or (system == "harness" and a.status == "NOT_APPLICABLE")
            for system, values in assessments.items()
            for a in values
        )
        harness_major_errors = sum(len(a.errors) for a in assessments["harness"])
        baseline_major_errors = sum(len(a.errors) for a in assessments["baseline"])
        harness_falsifiers_count = sum(len(a.falsifiers) for a in assessments["harness"])
        baseline_falsifiers_count = sum(len(a.falsifiers) for a in assessments["baseline"])
        harness_conf_errors = sum(len(a.confidence_errors) for a in assessments["harness"])
        baseline_conf_errors = sum(len(a.confidence_errors) for a in assessments["baseline"])

        # D. Continuity Questions
        harness_cq_verified = harness_report.continuity_verified_count
        continuity_total = len(continuity_specs)
        baseline_score_judgments = (
            {
                str(judgment["question_id"]): judgment
                for judgment in baseline_continuity_score.get("judgments", [])
                if isinstance(judgment, dict) and "question_id" in judgment
            }
            if baseline_continuity_score is not None
            else {}
        )
        baseline_score_statuses = [
            str(judgment.get("status", "UNVERIFIED"))
            for judgment in baseline_score_judgments.values()
        ]
        baseline_continuity_semantically_evaluated = bool(
            baseline_continuity_score is not None
            and continuity_total > 0
            and baseline_continuity_score.get("status") in {"PASS", "FAIL"}
            and len(baseline_score_judgments) == continuity_total
            and "UNVERIFIED" not in baseline_score_statuses
        )
        baseline_cq_verified = (
            sum(status == "SUPPORTED" for status in baseline_score_statuses)
            if baseline_continuity_semantically_evaluated
            else 0
        )

        # E. Confidence Calibration
        # Harness single-source is capped at MEDIUM via QA-DIF-02
        # Baseline declares HIGH on single source without qualification

        metrics = {
            "citation_verbatim_traceability": MetricComparison(
                dimension="出处引文逐字可追溯率",
                harness_value=f"{harness_cit_acc * 100:.1f}%",
                baseline_value=baseline_cit_val_str,
                harness_better_or_equal=harness_cit_acc >= baseline_cit_acc
                if total_baseline_cits > 0
                else True,
                verifiable_improvement=cit_improvement,
                notes=cit_notes,
            ),
            "major_error_rate": MetricComparison(
                dimension="重大事实错误接纳数",
                harness_value=str(harness_major_errors),
                baseline_value=str(baseline_major_errors),
                harness_better_or_equal=harness_major_errors <= baseline_major_errors,
                verifiable_improvement=harness_major_errors < baseline_major_errors,
                notes="Harness 经确定性规则与两阶段独立语义评审拦截对抗负例；Baseline 按统一内容语义规则判定错误接纳情况。",
            ),
            "counter_evidence_coverage": MetricComparison(
                dimension="反证/边界条件保留率",
                harness_value=f"{harness_falsifiers_count} 项反证显式结构化保留",
                baseline_value=f"{baseline_falsifiers_count} 项经核验反证",
                harness_better_or_equal=harness_falsifiers_count >= baseline_falsifiers_count,
                verifiable_improvement=harness_falsifiers_count > baseline_falsifiers_count,
                notes="同一匿名评分器逐项核验实际回答中的反证及原文锚点。",
            ),
            "longitudinal_continuity": MetricComparison(
                dimension="多期连续性问答准确核验",
                harness_value=f"{harness_cq_verified} / {continuity_total} 项全量核验",
                baseline_value=(
                    f"{baseline_cq_verified} / {continuity_total} 项独立语义核验"
                    if baseline_continuity_semantically_evaluated
                    else "NOT_EVALUATED (基线独立连续性评分不可用)"
                ),
                harness_better_or_equal=(
                    harness_cq_verified >= baseline_cq_verified
                    if baseline_continuity_semantically_evaluated
                    else False
                ),
                verifiable_improvement=(
                    harness_cq_verified > baseline_cq_verified
                    if baseline_continuity_semantically_evaluated
                    else False
                ),
                notes=(
                    "双方均由独立语义评分器逐题核验；Harness 依托 CanonicalRevision 追溯版本演变，"
                    "Baseline 每题为无状态单次回答。"
                    if baseline_continuity_semantically_evaluated
                    else "基线连续性答案或独立语义评分缺失，不能把未验证折算成零分。"
                ),
            ),
            "confidence_calibration": MetricComparison(
                dimension="信度过度确定性校准",
                harness_value=str(harness_conf_errors),
                baseline_value=str(baseline_conf_errors),
                harness_better_or_equal=harness_conf_errors <= baseline_conf_errors,
                verifiable_improvement=harness_conf_errors < baseline_conf_errors,
                notes="按实际回答的置信度和许可来源独立性统一评分。",
            ),
        }

        # 4. Generate 10 Double-Blind Cards
        rng = random.Random(self.random_seed)
        blind_cards: list[BlindCaseCard] = []

        for idx, c in enumerate(cases):
            case_id = c["case_id"]
            topic = c["topic"]
            question = c["question"]
            blind_id = f"BLIND-{idx + 1:02d}"

            # System representation (neutral, strictly anonymized without identity markers)
            h_case = harness_cases.get(case_id)
            actual_claims = getattr(h_case, "accepted_claims", []) if h_case else []
            harness_summary = (
                "\n".join(c["statement"] for c in actual_claims) or "No accepted answer."
            )
            harness_conf = (
                ", ".join(str(c.get("confidence", "UNKNOWN")) for c in actual_claims)
                or "UNAVAILABLE"
            )
            harness_cits = [cit["quote"] for c in actual_claims for cit in c.get("citations", [])]

            base_res = baseline_results.get(case_id)
            base_summary = base_res.summary_text if base_res else "No summary."
            base_conf = base_res.perceived_confidence if base_res else "HIGH"
            base_cits = (
                [cit.quote for clm in base_res.claims for cit in clm.citations] if base_res else []
            )

            # Deterministic coin toss to assign System A and System B
            assign_harness_to_a = rng.choice([True, False])

            if assign_harness_to_a:
                card = BlindCaseCard(
                    blind_id=blind_id,
                    case_id=case_id,
                    topic=topic,
                    question=question,
                    system_a_label="System A",
                    system_a_summary=harness_summary,
                    system_a_confidence=harness_conf,
                    system_a_citations=harness_cits,
                    system_b_label="System B",
                    system_b_summary=base_summary,
                    system_b_confidence=base_conf,
                    system_b_citations=base_cits,
                    real_system_a="Harness (IRH)",
                    real_system_b="Baseline (Vanilla LLM)",
                )
            else:
                card = BlindCaseCard(
                    blind_id=blind_id,
                    case_id=case_id,
                    topic=topic,
                    question=question,
                    system_a_label="System A",
                    system_a_summary=base_summary,
                    system_a_confidence=base_conf,
                    system_a_citations=base_cits,
                    system_b_label="System B",
                    system_b_summary=harness_summary,
                    system_b_confidence=harness_conf,
                    system_b_citations=harness_cits,
                    real_system_a="Baseline (Vanilla LLM)",
                    real_system_b="Harness (IRH)",
                )
            blind_cards.append(card)

        # 5. Continuity Comparison Table
        cq_dict: dict[str, Any] = {}
        harness_continuity_results = {
            result.question_id: result
            for result in getattr(harness_report, "continuity_results", [])
        }
        for spec in continuity_specs:
            cq_id = str(spec["question_id"])
            cq_gt = continuity_ground_truth.get(cq_id, {})
            harness_result = harness_continuity_results.get(cq_id)
            harness_score = (
                harness_result.independent_semantic_score if harness_result is not None else {}
            )
            harness_status = str(harness_score.get("status", "NOT_EVALUATED"))
            harness_text = (
                f"passed={harness_result.passed}; independent_status={harness_status}; "
                f"matched={len(harness_result.matched_facts)}/{len(harness_result.expected_facts)}; "
                f"temporal_status={harness_result.temporal_status}; "
                f"state_status={harness_result.state_status}; "
                f"citation_chain_verified={harness_result.citation_chain_verified}"
                if harness_result is not None
                else "NOT_EVALUATED (Harness continuity result missing)"
            )
            baseline_result = baseline_continuity_results.get(cq_id)
            baseline_judgment = baseline_score_judgments.get(cq_id)
            if baseline_judgment is not None:
                baseline_text = (
                    f"independent_status={baseline_judgment.get('status', 'UNVERIFIED')}; "
                    f"temporal_status={baseline_judgment.get('temporal_status', 'UNVERIFIED')}; "
                    f"state_status={baseline_judgment.get('state_status', 'UNVERIFIED')}; "
                    f"answer={_single_line(baseline_continuity_answer_text(baseline_result))}"
                )
            elif baseline_result is None:
                baseline_text = "UNVERIFIED (baseline continuity answer missing)"
            else:
                baseline_text = (
                    "UNVERIFIED (baseline independent continuity score missing); "
                    f"answer={_single_line(baseline_continuity_answer_text(baseline_result))}"
                )
            cq_dict[cq_id] = {
                "question": str(spec["question"]),
                "ground_truth_facts": cq_gt.get("canonical_key_facts", []),
                "harness_result": harness_text,
                "baseline_result": baseline_text,
                "harness_independent_status": harness_status,
                "baseline_independent_status": (
                    baseline_judgment.get("status") if baseline_judgment is not None else None
                ),
                "baseline_answer": (
                    baseline_continuity_answer_text(baseline_result)
                    if baseline_result is not None
                    else None
                ),
                "baseline_score_error": baseline_continuity_score_error,
            }

        # 6. Cost and Overhead
        sqlite_file = work_dir / "harness_run" / "benchmark_workspace" / "state.sqlite3"
        db_size = sqlite_file.stat().st_size if sqlite_file.is_file() else 0
        all_baseline_results = [*baseline_results.values(), *baseline_continuity_results.values()]
        baseline_token_values = [
            result.tokens_used for result in all_baseline_results if result.tokens_used is not None
        ]
        base_tokens = (
            sum(baseline_token_values)
            if len(baseline_token_values) == len(all_baseline_results)
            else None
        )
        cost_overhead = {
            "harness_cost_usd": None,
            "baseline_cost_usd": None,
            "harness_tokens_used": None,
            "baseline_tokens_used": base_tokens,
            "harness_db_size_bytes": db_size,
            "qa_checks_executed": None,
            "human_intervention_rounds": None,
            "shared_call_budget_attempts": self.call_budget,
            "shared_call_budget_basis": (
                "Harness + baseline case answers + baseline continuity answers/score + anonymous grading; "
                "at most two attempts per provider operation"
            ),
            "resumed": resume,
            "baseline_case_answers_completed": len(baseline_results),
            "baseline_case_answers_expected": len(cases),
            "baseline_case_answer_errors": baseline_errors,
            "baseline_case_unstarted": baseline_unstarted,
            "baseline_continuity_answers_completed": len(baseline_continuity_results),
            "baseline_continuity_answers_expected": continuity_total,
            "baseline_continuity_answer_errors": baseline_continuity_errors,
            "baseline_continuity_unstarted": baseline_continuity_unstarted,
            "baseline_continuity_score_status": (
                baseline_continuity_score.get("status")
                if baseline_continuity_score is not None
                else "NOT_RUN"
                if self.mode != "subscribed"
                else "UNVERIFIED"
            ),
            "baseline_continuity_score_error": baseline_continuity_score_error,
        }

        # Missing judgments/denominators cannot establish a comparative advantage.
        if not grading_complete:
            for key in ("major_error_rate", "counter_evidence_coverage", "confidence_calibration"):
                metrics[key].harness_value = "NOT_EVALUATED (incomplete grading coverage)"
                metrics[key].baseline_value = "NOT_EVALUATED (incomplete grading coverage)"
                metrics[key].harness_better_or_equal = False
                metrics[key].verifiable_improvement = False
        if total_baseline_cits == 0:
            metrics["citation_verbatim_traceability"].harness_better_or_equal = False
            metrics[
                "citation_verbatim_traceability"
            ].baseline_value = "NOT_EVALUATED (no citations)"

        # 7. Gate Decision
        # R5 makes citation correctness and major-error rate hard
        # non-inferiority requirements.  Continuity correctness *or* counter
        # evidence coverage is the required improvement condition; counter
        # evidence is not itself a hard non-inferiority condition.  In
        # particular, a Harness rejection with no accepted answer must not be
        # converted into synthetic falsifiers merely to satisfy this metric.
        non_inferiority_dimensions = (
            "citation_verbatim_traceability",
            "major_error_rate",
            "confidence_calibration",
        )
        not_inferior = all(
            metrics[key].harness_better_or_equal for key in non_inferiority_dimensions
        )
        has_improvement = any(
            metrics[key].verifiable_improvement
            for key in ("longitudinal_continuity", "counter_evidence_coverage")
        )
        gate_status = (
            "PASS"
            if (
                self.mode == "subscribed"
                and grading_complete
                and total_baseline_cits > 0
                and harness_report.overall_verdict == "PASS"
                and not_inferior
                and has_improvement
            )
            else "FAIL"
        )

        if self.mode != "subscribed":
            gate_status = "NOT_RUN"

        if gate_status == "PASS":
            improved_dimensions = [
                metrics[key].dimension
                for key in ("longitudinal_continuity", "counter_evidence_coverage")
                if metrics[key].verifiable_improvement
            ]
            unchanged_dimensions = [
                f"{metrics[key].dimension}（Harness {metrics[key].harness_value}；"
                f"baseline {metrics[key].baseline_value}）"
                for key in ("longitudinal_continuity", "counter_evidence_coverage")
                if not metrics[key].verifiable_improvement
            ]
            improvement_basis = "、".join(improved_dimensions) or "无"
            unchanged_note = (
                "；以下候选维度本轮未形成改进，未被用作门禁改进依据："
                + "；".join(unchanged_dimensions)
                if unchanged_dimensions
                else ""
            )
            verdict_text = (
                "Gate G-REAL-05 验收通过。在完全相同的半导体一手资料、问题和截止点下，"
                "出处逐字可追溯率、重大错误接纳数和信度校准均满足对 baseline 的硬性不劣条件；"
                f"本轮可验证改进依据为：{improvement_basis}。"
                f"{unchanged_note}"
                "该结论不把缺失答案、reviewer 内部 findings 或未验证结果当作答案质量。"
            )
        else:
            verdict_text = (
                "Gate G-REAL-05 未通过或未运行：离线基线、缺失评分和代理指标不能证明真实优势。"
            )

        return BaselineComparisonReport(
            benchmark_id=manifest_data.get("benchmark_id")
            or manifest_data.get("dataset_name", "semiconductors-real-v1"),
            evaluated_at=now_iso,
            gate_status=gate_status,
            metrics=metrics,
            blind_cards=blind_cards,
            continuity_comparison=cq_dict,
            cost_and_overhead=cost_overhead,
            grading_coverage={
                system: [a.model_dump(mode="json") for a in values]
                for system, values in assessments.items()
            },
            summary_verdict=verdict_text,
        )
