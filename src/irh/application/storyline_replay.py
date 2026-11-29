"""Read-only Storyline & Conviction / Preregistered Forecast Replay HTML generator (Direction 3).

Builds a self-contained, zero-network-dependency interactive HTML step-by-step
replay player covering two canonical end-to-end storylines:
1. ``chips-memory``: 7-Day Semiconductor HBM3E Conviction & Falsifier Retraction
   Replay (strict cutoff isolation, idempotency, corroborating evidence,
   CONTRADICTS counter-evidence, falsifier-triggered retraction cascade, and
   post-publication report correction alerts).
2. ``bea-pce-2026-08``: v0.4 August 2026 BEA PCE Preregistered Forecast ->
   Official Release Outcome Adjudication -> WP3/WP4/WP6 Single-Sample Closure
   (verified against the sealed workspace & 18-artifact closure manifest in
   strict read-only mode).
"""

from __future__ import annotations

import hashlib
import html
import json
import tempfile
from pathlib import Path
from typing import Any

from irh.application.demo import run_multi_day_demo
from irh.application.html_visualizer import (
    _safe_json_for_html,
    build_workspace_visualization_bundle,
)

VALID_SCENARIOS = frozenset({"all", "chips-memory", "bea-pce-2026-08"})

DEFAULT_BEA_WORKSPACE_REL = Path("workspace/wp0-bea-pce-api-20260930-repair-02-run")
DEFAULT_BEA_CLOSURE_REL = Path(
    "docs/verification/evidence/v0.4/WP0-WP4-WP6/2026-10-17-bea-pce-single-sample-closure-01"
)
EXPECTED_BEA_DB_SHA256 = "7cc437a890768db7324e274e5450d4340c7dc612ecd03b891aa84b0c1e2d2d1e"
EXPECTED_BEA_CALL_LEDGER_SHA256 = "0c1d7b7f9b4111d431363c785177eae834784c064362fa7c423ff9b3d7903bb1"


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _build_chips_memory_storyline(demo_workspace: Path | None = None) -> dict[str, Any]:
    """Build the 7-day semiconductor conviction & retraction storyline read-only."""
    ws_bundle: dict[str, Any] | None = None
    if demo_workspace is not None:
        candidate = build_workspace_visualization_bundle(demo_workspace)
        if candidate["workspace"][
            "topic_id"
        ] == "semiconductors-chips-memory" and "ths-hbm-lead" in candidate.get(
            "object_histories", {}
        ):
            ws_bundle = candidate
    if ws_bundle is None:
        with tempfile.TemporaryDirectory() as tmp:
            temp_ws = Path(tmp) / "chips_demo_ws"
            run_multi_day_demo(out_dir=temp_ws, scenario="chips-memory")
            ws_bundle = build_workspace_visualization_bundle(temp_ws)
    all_materials: list[dict[str, Any]] = [
        {
            "day": 1,
            "published_at": "2026-09-01",
            "publisher": "Semiconductor Daily",
            "locator": "https://semi.example.com/hbm3e-ramp",
            "quote": "SK Hynix confirms volume mass production ramp of 12-layer HBM3E memory.",
        },
        {
            "day": 3,
            "published_at": "2026-09-03",
            "publisher": "Memory Intelligence Review",
            "locator": "https://mem.example.com/pricing-q3",
            "quote": "Q3 contract pricing for high-bandwidth memory increases 15%.",
        },
        {
            "day": 4,
            "published_at": "2026-09-04",
            "publisher": "Tech In-Depth",
            "locator": "https://tech.example.com/asic-cannibalization",
            "quote": "Hyperscalers develop internal ASICs reducing commercial HBM intensity.",
        },
        {
            "day": 5,
            "published_at": "2026-09-05",
            "publisher": "Server OEM Supply Chain Alert",
            "locator": "internal://falsifier-trigger/oem-12high-cancellation",
            "quote": "Major server OEM order cancellation confirmed for 12-high HBM3E allocations.",
        },
    ]

    def _split_materials(day_cutoff: int) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        visible = [m for m in all_materials if m["day"] <= day_cutoff]
        sealed = [m for m in all_materials if m["day"] > day_cutoff]
        return visible, sealed

    steps_spec: list[dict[str, Any]] = [
        {
            "step_index": 1,
            "day": 1,
            "phase_badge": "Day 1: 建立初始观点 (2026-09-01)",
            "cutoff_timestamp": "2026-09-01T10:00:00Z",
            "state_transition": "v0 -> v1",
            "state_version": 1,
            "headline": "入库首份量产报道，建立初始观点并写明反证条件",
            "narrative": (
                "导入 Day 1《Semiconductor Daily》报道，通过 5 道质检核对原文引文后，入库具体判断 "
                "'clm-hbm-vol' (r1) 与核心观点 'ths-hbm-lead' (r1, 置信度 medium)，同时提前登记反证条件："
                "一旦有大型服务器 OEM 取消 12 层 HBM3E 订单，该观点即告失效。"
            ),
            "conviction": {
                "target_id": "ths-hbm-lead",
                "revision": "r1",
                "validity": "active",
                "confidence_or_probability": "medium (1 supporting claim)",
                "status_label": "ESTABLISHED",
                "score_level": 60,
            },
            "key_records": [
                {
                    "kind": "StateDiff Commit (v1)",
                    "detail": "Added clm-hbm-vol (r1, active) and ths-hbm-lead (r1, active, SUPPORTS -> clm-hbm-vol).",
                },
                {
                    "kind": "Registered Falsifier",
                    "detail": "Major server OEM cancels 12-high allocations",
                },
            ],
        },
        {
            "step_index": 2,
            "day": 2,
            "phase_badge": "Day 2: 识别重复转载 (2026-09-02)",
            "cutoff_timestamp": "2026-09-02T10:00:00Z",
            "state_transition": "v1 -> v1 (NO_CHANGE)",
            "state_version": 1,
            "headline": "识别并跳过媒体重复转载，不重复记账",
            "narrative": (
                "Day 2 收到外部媒体的二次转载报道。系统通过 SHA-256 内容比对发现正文与 Day 1 完全一致，"
                "没有产生新证据，状态版本维持在 v1 不变，避免把同一篇通稿的多次转载误判为多方验证。"
            ),
            "conviction": {
                "target_id": "ths-hbm-lead",
                "revision": "r1",
                "validity": "active",
                "confidence_or_probability": "medium (idempotent hold)",
                "status_label": "IDEMPOTENT_HOLD",
                "score_level": 60,
            },
            "key_records": [
                {
                    "kind": "Idempotency & Scan Guard (A02/A15)",
                    "detail": "RESEARCHED_NO_CHANGE: duplicate normalized artifact hash detected; 0 new revisions committed.",
                }
            ],
        },
        {
            "step_index": 3,
            "day": 3,
            "phase_badge": "Day 3: 独立信源佐证 (2026-09-03)",
            "cutoff_timestamp": "2026-09-03T10:00:00Z",
            "state_transition": "v1 -> v2",
            "state_version": 2,
            "headline": "独立调研机构确认 Q3 合约价上涨 15%，补强原有观点",
            "narrative": (
                "《Memory Intelligence Review》独立报道 Q3 HBM 合约价上涨 15%。新增证据 'evi-pricing-up' (r1) "
                "与判断 'clm-pricing-up' (r1)，将核心观点 'ths-hbm-lead' 更新至 r2，由两条独立信源共同支撑。"
            ),
            "conviction": {
                "target_id": "ths-hbm-lead",
                "revision": "r2",
                "validity": "active",
                "confidence_or_probability": "medium (2 independent SUPPORTS)",
                "status_label": "CORROBORATED",
                "score_level": 78,
            },
            "key_records": [
                {
                    "kind": "StateDiff Commit (v2)",
                    "detail": "Added evi-pricing-up (r1), clm-pricing-up (r1); advanced ths-hbm-lead -> r2 with 2 SUPPORTS links.",
                }
            ],
        },
        {
            "step_index": 4,
            "day": 4,
            "phase_badge": "Day 4: 记入反面证据 (2026-09-04)",
            "cutoff_timestamp": "2026-09-04T10:00:00Z",
            "state_transition": "v2 -> v3",
            "state_version": 3,
            "headline": "云厂商加快自研 ASIC 芯片，记入反面证据 (CONTRADICTS)",
            "narrative": (
                "《Tech In-Depth》报道大型云厂商正加快自研 ASIC，可能降低对通用 HBM 的采购强度。系统入库判断 'clm-asic-threat' (r1)，"
                "将 'ths-hbm-lead' 更新至 r3 并挂上反驳关系（CONTRADICTS），把正反两方面证据摆在同一张图上供评估。"
            ),
            "conviction": {
                "target_id": "ths-hbm-lead",
                "revision": "r3",
                "validity": "active",
                "confidence_or_probability": "medium (2 SUPPORTS, 1 CONTRADICTS)",
                "status_label": "CHALLENGED",
                "score_level": 45,
            },
            "key_records": [
                {
                    "kind": "Counter-Evidence Link (A07)",
                    "detail": "ths-hbm-lead (r3) --[CONTRADICTS]--> clm-asic-threat (r1): 'ASIC adoption challenges memory demand growth'.",
                }
            ],
        },
        {
            "step_index": 5,
            "day": 5,
            "phase_badge": "Day 5: 触发反证撤回 (2026-09-05)",
            "cutoff_timestamp": "2026-09-05T10:00:00Z",
            "state_transition": "v3 -> v4",
            "state_version": 4,
            "headline": "大客户确认砍单，触发预设反证条件并自动撤回原观点",
            "narrative": (
                "供应链确认某大型服务器 OEM 取消了 12 层 HBM3E 订单，正好命中 Day 1 预设的反证条件。"
                "系统自动计算受影响范围，提交 v4 版本将 'ths-hbm-lead' 更新为 r4（状态改为 retracted 已撤回）。"
            ),
            "conviction": {
                "target_id": "ths-hbm-lead",
                "revision": "r4",
                "validity": "retracted",
                "confidence_or_probability": "unknown (RETRACTED)",
                "status_label": "FALSIFIED_RETRACTED",
                "score_level": 8,
            },
            "key_records": [
                {
                    "kind": "Retraction Closure Commit (v4)",
                    "detail": "ths-hbm-lead advanced r3 -> r4 (validity=retracted, reason='Major server OEM order cancellation confirmed').",
                }
            ],
        },
        {
            "step_index": 6,
            "day": 6,
            "phase_badge": "Day 6: 旧报告自动提醒 (2026-09-06)",
            "cutoff_timestamp": "2026-09-06T10:00:00Z",
            "state_transition": "v4 (Audit View)",
            "state_version": 4,
            "headline": "回看 Day 1–4 的旧报告时，自动提示文中引用的观点已撤回",
            "narrative": (
                "当重新打开 Day 1 生成的简报时，系统会自动比对简报生成时的版本 (v1) 与当前最新版本 (v4)，"
                "在不改动历史报告原文的前提下，在顶部弹出撤回提醒（POST-PUBLICATION RETRACTION ALERT）。"
            ),
            "conviction": {
                "target_id": "ths-hbm-lead",
                "revision": "r4",
                "validity": "retracted",
                "confidence_or_probability": "unknown (4 historical reports flagged)",
                "status_label": "POST_PUB_ALERT",
                "score_level": 8,
            },
            "key_records": [
                {
                    "kind": "Dynamic Report Correction Notice (A20)",
                    "detail": "4 historical Daily Pulse reports (2026-09-01..2026-09-04) flagged because ths-hbm-lead was active at publication and is now retracted at v4.",
                }
            ],
        },
        {
            "step_index": 7,
            "day": 7,
            "phase_badge": "Day 7: 备份与完整性校验 (2026-09-07)",
            "cutoff_timestamp": "2026-09-07T10:00:00Z",
            "state_transition": "v4 (Verified Backup)",
            "state_version": 4,
            "headline": "完成工作区热备份与独立目录恢复校验",
            "narrative": (
                "跑完 7 天完整流程后，对 SQLite 状态库与全部 9 个原文快照执行一键备份，并在临时目录完成恢复与 SHA-256 逐一核对。"
            ),
            "conviction": {
                "target_id": "ths-hbm-lead",
                "revision": "r4",
                "validity": "retracted",
                "confidence_or_probability": "unknown (Audit Complete)",
                "status_label": "CHECKPOINT_VERIFIED",
                "score_level": 8,
            },
            "key_records": [
                {
                    "kind": "Backup & Restore Integrity (A19)",
                    "detail": "SQLite integrity_check='ok', 9 CAS artifacts restored and SHA-256 verified.",
                }
            ],
        },
    ]

    steps: list[dict[str, Any]] = []
    for item in steps_spec:
        vis, sealed = _split_materials(item["day"])
        steps.append(
            {
                **item,
                "visible_materials": vis,
                "sealed_future_materials": sealed,
            }
        )

    return {
        "storyline_id": "chips-memory",
        "title": "故事线 A：7 天半导体 HBM3E 观点演进与反证撤回全过程",
        "subtitle": "建立初始观点 -> 跳过重复转载 -> 独立信源佐证 -> 记入反面证据 -> 触发反证自动撤回 (v0..v4)",
        "topic_id": ws_bundle["workspace"]["topic_id"],
        "mode": ws_bundle["workspace"]["mode"],
        "target_label": "跟踪观点：ths-hbm-lead（HBM3E 量产与份额优势）",
        "steps": steps,
        "version_snapshots": ws_bundle["version_snapshots"],
        "step_diffs": ws_bundle["step_diffs"],
        "object_histories": ws_bundle["object_histories"],
        "report_builds": ws_bundle["report_builds"],
    }


def _build_bea_pce_storyline(repository_root: Path) -> dict[str, Any]:
    """Build the v0.4 August 2026 BEA PCE single-sample closure replay read-only."""
    root = repository_root.resolve()
    ws_path = root / DEFAULT_BEA_WORKSPACE_REL
    closure_dir = root / DEFAULT_BEA_CLOSURE_REL

    db_path = ws_path / "state.sqlite3"
    ledger_path = ws_path / ".irh_call_ledger.json"
    manifest_path = closure_dir / "MANIFEST.sha256"

    if not db_path.is_file() or not ledger_path.is_file() or not manifest_path.is_file():
        raise ValueError("BEA_PCE_CLOSURE_ARTIFACTS_NOT_FOUND")

    if _sha256_file(db_path) != EXPECTED_BEA_DB_SHA256:
        raise ValueError("BEA_PCE_WORKSPACE_DB_SHA256_MISMATCH")
    if _sha256_file(ledger_path) != EXPECTED_BEA_CALL_LEDGER_SHA256:
        raise ValueError("BEA_PCE_CALL_LEDGER_SHA256_MISMATCH")

    # Verify all 18 files in MANIFEST.sha256
    manifest_entries: dict[str, str] = {}
    for line in manifest_path.read_text(encoding="utf-8").strip().splitlines():
        digest, name = line.split("  ", maxsplit=1)
        f_path = closure_dir / name
        if not f_path.is_file() or _sha256_file(f_path) != digest:
            raise ValueError(f"BEA_PCE_CLOSURE_MANIFEST_MISMATCH:{name}")
        manifest_entries[name] = digest

    closure_summary = json.loads((closure_dir / "closure-summary.json").read_text(encoding="utf-8"))
    forecast_label = json.loads(
        (closure_dir / "forecast-label-wp0-np-bea-pce-2026-08-mom-01.json").read_text(
            encoding="utf-8"
        )
    )
    wp3_record = json.loads(
        (closure_dir / "wp3-failure-attribution-record.json").read_text(encoding="utf-8")
    )
    retrospective = json.loads((closure_dir / "retrospective.json").read_text(encoding="utf-8"))
    decision_history = json.loads(
        (closure_dir / "decision-history.json").read_text(encoding="utf-8")
    )

    ws_bundle = build_workspace_visualization_bundle(ws_path)

    # Confirm DB & Call Ledger hashes are untouched after read
    if _sha256_file(db_path) != EXPECTED_BEA_DB_SHA256:
        raise ValueError("BEA_PCE_WORKSPACE_MUTATED_AFTER_READ")

    terms = forecast_label["forecast"]["payload"]["forecast_ledger"]["terms"]
    adj = forecast_label["adjudication"]
    brier = closure_summary["wp4_brier_metric"]

    pre_cutoff_materials = [
        {
            "published_at": s["published_at"],
            "publisher": s["publisher"],
            "locator": s["canonical_locator"],
            "quote": (s["preview"] or "")[:240] + ("…" if len(s["preview"] or "") > 240 else ""),
        }
        for s in ws_bundle["materials"]["snapshots"]
    ]
    post_release_material = {
        "published_at": "2026-09-30T08:30:00-04:00 (2026-09-30T20:30:00+08:00)",
        "publisher": "U.S. Bureau of Economic Analysis (BEA 26-43)",
        "locator": adj["evidence"][0]["locator"],
        "quote": adj["rationale"],
    }

    steps = [
        {
            "step_index": 1,
            "phase_badge": "阶段 1: 锁死数据截止线",
            "cutoff_timestamp": terms["as_of_cutoff"],
            "state_transition": "v0 -> v1",
            "state_version": 1,
            "headline": "在官方数据公布前锁死输入截止时间，仅入库前期公开数据",
            "narrative": (
                "在 2026-09-29 23:59:59+08:00 截止线前，导入 3 份前期公开数据（7 月 BEA PCE 报告及 BLS 公布的 PPI、CPI 序列），"
                "提交为状态 v1。定于次日晚间 20:30 才公布的 8 月 BEA PCE 报告此时处于未来封存状态，模型无法偷看。"
            ),
            "conviction": {
                "target_id": "wp0-np-bea-pce-2026-08-mom-01",
                "revision": "pre-commit",
                "validity": "active",
                "confidence_or_probability": "Preregistered binary question (> 0.0% MoM)",
                "status_label": "CUTOFF_FROZEN",
                "score_level": 35,
            },
            "visible_materials": pre_cutoff_materials,
            "sealed_future_materials": [post_release_material],
            "key_records": [
                {
                    "kind": "Preregistered Question & Resolution Rule",
                    "detail": f"{forecast_label['forecast']['payload']['statement']} | Rule: {terms['resolution_rule']}",
                },
                {
                    "kind": "Input Cutoff & Horizon",
                    "detail": f"as_of_cutoff={terms['as_of_cutoff']} | horizon_start={terms['horizon_start']} | horizon_end={terms['horizon_end']}",
                },
            ],
        },
        {
            "step_index": 2,
            "phase_badge": "阶段 2: 公布前预测与解析记录",
            "cutoff_timestamp": "2026-09-30T20:12:17.448+08:00",
            "state_transition": "v1 (Call Ledger Sealed)",
            "state_version": 1,
            "headline": "在官方数据公布前 18 分钟产出预测 (p=0.95)，并记录 CLI 输出格式问题",
            "narrative": (
                "在当晚 20:30 官方数据公布前，模型于 20:12 给出 8 月核心 PCE 环比大于 0% 的预测概率 p=0.95。"
                "由于命令行工具在 JSON 外多包了一层终端控制字符，自动入库被严格解析器拦下，系统如实记入 WP3 故障归因账本。"
            ),
            "conviction": {
                "target_id": "wp0-np-bea-pce-2026-08-mom-01",
                "revision": "captured",
                "validity": "active",
                "confidence_or_probability": "p(YES > 0.0% MoM) = 0.95",
                "status_label": "WP3_PARTIAL_SUCCESS",
                "score_level": 75,
            },
            "visible_materials": pre_cutoff_materials,
            "sealed_future_materials": [post_release_material],
            "key_records": [
                {
                    "kind": f"WP3 Failure Attribution ({wp3_record['record_id']})",
                    "detail": f"Category: {wp3_record['primary_cause']['category']} | Event: {wp3_record['event_kind']} | {wp3_record['primary_cause']['rationale']}",
                },
                {
                    "kind": "Immutable Call Ledger SHA-256",
                    "detail": EXPECTED_BEA_CALL_LEDGER_SHA256,
                },
            ],
        },
        {
            "step_index": 3,
            "phase_badge": "阶段 3: 原样写入预测账本 (v4)",
            "cutoff_timestamp": "2026-09-30T20:49:42+08:00",
            "state_transition": "v1 -> v2 -> v3 -> v4",
            "state_version": 4,
            "headline": "经人工核对调用账本哈希后，将公布前的原始预测原封不动写入账本",
            "narrative": (
                "核对调用账本哈希确认该预测确实产出于官方公布前且未作任何改动后，将其写入预测账本："
                "v2 初次写入 r1，v3 修正绑定关系，v4 正式提交有效记录 r3（状态 open，关联 3 份前期宏观证据）。"
            ),
            "conviction": {
                "target_id": "wp0-np-bea-pce-2026-08-mom-01",
                "revision": "r3",
                "validity": "active",
                "confidence_or_probability": "p(YES) = 0.95 (status=open)",
                "status_label": "PERSISTED_OPEN",
                "score_level": 95,
            },
            "visible_materials": pre_cutoff_materials,
            "sealed_future_materials": [post_release_material],
            "key_records": [
                {
                    "kind": "Canonical Forecast Claim (v4, r3)",
                    "detail": "wp0-np-bea-pce-2026-08-mom-01 (r3, active, status=open, probability=0.95, 3 SUPPORTS links to pre-cutoff BEA evidence).",
                }
            ],
        },
        {
            "step_index": 4,
            "phase_badge": "阶段 4: 观察窗口到期 (v5)",
            "cutoff_timestamp": "2026-10-17T07:59:42.818138Z",
            "state_transition": "v4 -> v5",
            "state_version": 5,
            "headline": "观察窗口到期，预测状态流转为待核对结果 (due)",
            "narrative": (
                "观察期截止时间（2026-10-01 11:59:59+08:00）过后，预测账本在状态 v5 将该条预测从 open 更新为 due（待对照官方数据裁定）。"
            ),
            "conviction": {
                "target_id": "wp0-np-bea-pce-2026-08-mom-01",
                "revision": "r4",
                "validity": "active",
                "confidence_or_probability": "p(YES) = 0.95 (status=due)",
                "status_label": "MARKED_DUE",
                "score_level": 95,
            },
            "visible_materials": pre_cutoff_materials + [post_release_material],
            "sealed_future_materials": [],
            "key_records": [
                {
                    "kind": "Forecast Ledger Transition (v5, r4)",
                    "detail": forecast_label["forecast"]["payload"]["forecast_ledger"][
                        "event_reason"
                    ],
                }
            ],
        },
        {
            "step_index": 5,
            "phase_badge": "阶段 5: 对照官方终值裁定 (HIT)",
            "cutoff_timestamp": adj["adjudicated_at"],
            "state_transition": "v5 (Outcome Label v1)",
            "state_version": 5,
            "headline": "对照美国经济分析局 (BEA) 官方公布值 (+0.3% > 0.0%)，裁定预测命中",
            "narrative": (
                "对照 BEA 26-43 官方公报：2026 年 8 月季调后 PCE 环比实际增长 +0.3%（大于 0.0%），"
                "预测结果裁定为命中（hit），单样本 Brier 误差为 (0.95 - 1.0)^2 = 0.0025。"
            ),
            "conviction": {
                "target_id": "wp0-np-bea-pce-2026-08-mom-01",
                "revision": "r4 + label v1",
                "validity": "active",
                "confidence_or_probability": "p(YES)=0.95 vs Actual=+0.3% (HIT, Brier=0.0025)",
                "status_label": "ADJUDICATED_HIT",
                "score_level": 98,
            },
            "visible_materials": pre_cutoff_materials + [post_release_material],
            "sealed_future_materials": [],
            "key_records": [
                {
                    "kind": f"ForecastAdjudication (label_id={adj['label_id']})",
                    "detail": f"label={adj['label']} (v{adj['label_version']}) | {adj['rationale']}",
                },
                {
                    "kind": "Ground-Truth Artifact Binding",
                    "detail": f"snapshot_id={adj['evidence'][0]['snapshot_id']} | raw_sha256={adj['evidence'][0]['raw_artifact_sha256'][:16]}… | normalized_sha256={adj['evidence'][0]['normalized_artifact_sha256'][:16]}…",
                },
            ],
        },
        {
            "step_index": 6,
            "phase_badge": "阶段 6: 样本量门槛检查与复盘",
            "cutoff_timestamp": "2026-10-17T08:35:00+08:00",
            "state_transition": "v5 (18-Artifact Closure Verified)",
            "state_version": 5,
            "headline": "跑通校准与复盘流程，同时因样本量仅 1 条保持 SAMPLE_READY=false",
            "narrative": (
                "校准模块（WP4）与复盘模块（WP6）完成全流程核算，但由于当前仅有 1 条成熟预测样本（N=1），"
                "系统按规则拒绝把单次命中夸大为统计显著结论，保持 SAMPLE_READY=false。"
            ),
            "conviction": {
                "target_id": "wp0-np-bea-pce-2026-08-mom-01",
                "revision": "r4 (WP3->WP4->WP6 Closed)",
                "validity": "active",
                "confidence_or_probability": "N=1 Closure PASS (SAMPLE_READY=false)",
                "status_label": "WP4_WP6_CLOSED",
                "score_level": 98,
            },
            "visible_materials": pre_cutoff_materials + [post_release_material],
            "sealed_future_materials": [],
            "key_records": [
                {
                    "kind": "WP4 Calibration Gate Verdict",
                    "detail": (
                        f"flow_verdict={closure_summary['wp4_flow_verdict']} | "
                        f"calibration_verdict={closure_summary['wp4_calibration_verdict']} | "
                        f"metric_status={brier['status']} (denominator={brier['denominator']}, "
                        f"report_only_brier={closure_summary['report_only_brier_score']}, "
                        f"prospective_sample_ready={closure_summary['prospective_sample_ready']})"
                    ),
                },
                {
                    "kind": f"WP6 Retrospective ({retrospective['report_id']})",
                    "detail": f"status={retrospective['status']} | suggestions={len(retrospective['suggestions'])} | selected_decisions={len(decision_history['suggestions'])} (application_status={decision_history['application_status']})",
                },
                {
                    "kind": "18-Artifact Manifest Verification",
                    "detail": f"Verified {len(manifest_entries)} sealed artifacts in MANIFEST.sha256 and DB SHA-256 {EXPECTED_BEA_DB_SHA256[:16]}… with 0 new provider calls.",
                },
            ],
        },
    ]

    return {
        "storyline_id": "bea-pce-2026-08",
        "title": "故事线 B：2026 年 8 月美国 PCE 通胀预测从登记到官方数据核对全过程",
        "subtitle": "锁死公布前截止线 -> 公布前给出 p=0.95 预测 -> 官方公布 +0.3% 核对命中 -> 样本量门槛校验",
        "topic_id": ws_bundle["workspace"]["topic_id"],
        "mode": ws_bundle["workspace"]["mode"],
        "target_label": "跟踪预测：wp0-np-bea-pce-2026-08-mom-01（8 月美国 PCE 环比 > 0.0%）",
        "closure_summary": closure_summary,
        "steps": steps,
        "version_snapshots": ws_bundle["version_snapshots"],
        "step_diffs": ws_bundle["step_diffs"],
        "object_histories": ws_bundle["object_histories"],
        "report_builds": ws_bundle["report_builds"],
    }


def build_storyline_replay_bundle(
    *,
    repository_root: Path | None = None,
    demo_workspace: Path | None = None,
    scenario: str = "all",
) -> dict[str, Any]:
    """Build a read-only storyline replay bundle for chips-memory, bea-pce-2026-08, or both."""
    if scenario not in VALID_SCENARIOS:
        raise ValueError(f"UNSUPPORTED_REPLAY_SCENARIO:{scenario}")
    root = (repository_root or Path(__file__).resolve().parents[3]).resolve()

    storylines: list[dict[str, Any]] = []
    if scenario in {"all", "chips-memory"}:
        storylines.append(_build_chips_memory_storyline(demo_workspace=demo_workspace))
    if scenario in {"all", "bea-pce-2026-08"}:
        storylines.append(_build_bea_pce_storyline(repository_root=root))

    return {
        "schema": "irh.storyline-forecast-replay.v1",
        "status": "OK",
        "scenario": scenario,
        "governance_notice": {
            "view_only": True,
            "non_trading_disclaimer": (
                "Storyline & Forecast Replay is a read-only epistemic view over historical cutoffs "
                "and sealed evidence packages. It provides no trading execution, position sizing, "
                "security selection, or investment return promises."
            ),
            "sample_ready": False,
            "v0_4_accepted": False,
            "new_provider_calls": 0,
        },
        "storyline_count": len(storylines),
        "storylines": storylines,
    }


def render_storyline_replay_html(
    bundle: dict[str, Any],
    *,
    title: str | None = None,
) -> str:
    """Render a self-contained single-file interactive Storyline & Forecast Replay HTML player."""
    page_title = title or "IRH Storyline & Conviction / Preregistered Forecast Replay"
    escaped_title = html.escape(page_title, quote=True)
    embedded_json = _safe_json_for_html(bundle)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data:;">
<title>{escaped_title}</title>
<style>
:root {{
  --bg: #0b1120;
  --surface: #162032;
  --surface-2: #1f2d46;
  --border: #334155;
  --fg: #f8fafc;
  --muted: #94a3b8;
  --accent: #38bdf8;
  --success: #22c55e;
  --warning: #f59e0b;
  --danger: #ef4444;
  --purple: #a855f7;
  --font: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
  --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
}}
* {{ box-sizing: border-box; }}
body {{
  margin: 0;
  background: var(--bg);
  color: var(--fg);
  font-family: var(--font);
  font-size: 14px;
  line-height: 1.5;
}}
.banner {{
  background: rgba(245, 158, 11, 0.14);
  border-bottom: 1px solid rgba(245, 158, 11, 0.45);
  padding: 9px 24px;
  font-size: 12.5px;
  color: #fde68a;
  display: flex;
  justify-content: space-between;
  align-items: center;
  flex-wrap: wrap;
  gap: 12px;
}}
.header {{
  padding: 16px 24px;
  background: var(--surface);
  border-bottom: 1px solid var(--border);
  display: flex;
  justify-content: space-between;
  align-items: center;
  flex-wrap: wrap;
  gap: 16px;
}}
.header h1 {{
  margin: 0 0 4px 0;
  font-size: 20px;
  font-weight: 600;
}}
.scenario-tabs {{
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
}}
.scenario-btn {{
  background: var(--surface-2);
  color: var(--muted);
  border: 1px solid var(--border);
  border-radius: 7px;
  padding: 8px 14px;
  font-size: 13px;
  font-weight: 600;
  cursor: pointer;
}}
.scenario-btn.active {{
  background: rgba(56, 189, 248, 0.16);
  color: var(--accent);
  border-color: var(--accent);
}}
.player-bar {{
  padding: 14px 24px;
  background: #111a2c;
  border-bottom: 1px solid var(--border);
  display: flex;
  flex-direction: column;
  gap: 12px;
}}
.player-controls {{
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 12px;
}}
.btn-group {{
  display: flex;
  gap: 6px;
  align-items: center;
}}
.ctrl-btn {{
  background: var(--surface-2);
  color: var(--fg);
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 6px 12px;
  font-size: 13px;
  font-weight: 600;
  cursor: pointer;
}}
.ctrl-btn:hover {{ border-color: var(--accent); color: var(--accent); }}
.ctrl-btn.playing {{ background: rgba(34, 197, 94, 0.2); border-color: var(--success); color: #86efac; }}
.step-pills {{
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
}}
.step-pill {{
  background: var(--surface);
  color: var(--muted);
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 6px 10px;
  font-size: 12px;
  font-family: var(--mono);
  cursor: pointer;
}}
.step-pill.active {{
  background: var(--accent);
  color: #0b1120;
  border-color: var(--accent);
  font-weight: 700;
}}
.main-grid {{
  display: grid;
  grid-template-columns: 1.15fr 0.85fr;
  gap: 18px;
  padding: 20px 24px;
  align-items: start;
}}
@media (max-width: 1120px) {{
  .main-grid {{ grid-template-columns: 1fr; }}
}}
.panel {{
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 16px;
  margin-bottom: 16px;
}}
.panel h2 {{
  margin: 0 0 10px 0;
  font-size: 15.5px;
  font-weight: 600;
  display: flex;
  justify-content: space-between;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}}
.badge {{
  display: inline-flex;
  align-items: center;
  padding: 2px 9px;
  border-radius: 999px;
  font-size: 11.5px;
  font-weight: 600;
  font-family: var(--mono);
  border: 1px solid transparent;
}}
.badge-active {{ background: rgba(34, 197, 94, 0.16); color: #86efac; border-color: rgba(34, 197, 94, 0.4); }}
.badge-retracted {{ background: rgba(239, 68, 68, 0.16); color: #fca5a5; border-color: rgba(239, 68, 68, 0.45); }}
.badge-warning {{ background: rgba(245, 158, 11, 0.16); color: #fcd34d; border-color: rgba(245, 158, 11, 0.45); }}
.badge-info {{ background: rgba(56, 189, 248, 0.16); color: #7dd3fc; border-color: rgba(56, 189, 248, 0.4); }}
.badge-purple {{ background: rgba(168, 85, 247, 0.16); color: #d8b4fe; border-color: rgba(168, 85, 247, 0.4); }}
.mono {{ font-family: var(--mono); font-size: 12px; }}
.svg-box {{
  background: #080d1a;
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 8px;
  overflow-x: auto;
}}
.record-card {{
  background: var(--surface-2);
  border-left: 3px solid var(--accent);
  border-radius: 6px;
  padding: 10px 12px;
  margin-bottom: 8px;
}}
.material-card {{
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 9px 12px;
  margin-bottom: 8px;
  background: rgba(15, 23, 42, 0.5);
}}
.material-card.sealed {{
  border-style: dashed;
  border-color: rgba(245, 158, 11, 0.45);
  opacity: 0.78;
}}
</style>
</head>
<body>

<div class="banner">
  <div>
    <strong data-zh="回放说明：" data-en="REPLAY BOUNDARY:">回放说明：</strong>
    <span id="replay-disclaimer"></span>
  </div>
  <div class="mono">SAMPLE_READY = false &bull; V0_4_ACCEPTED = false &bull; NEW_PROVIDER_CALLS = 0</div>
</div>

<div class="header">
  <div>
    <h1 id="storyline-title">{escaped_title}</h1>
    <div id="storyline-subtitle" style="color:var(--muted); font-size:13px;"></div>
  </div>
  <div class="scenario-tabs" id="scenario-tabs" role="tablist"></div>
</div>

<div class="player-bar">
  <div class="player-controls">
    <div class="btn-group">
      <button class="ctrl-btn" id="btn-first" title="First Step">|&lt; 首步 (First)</button>
      <button class="ctrl-btn" id="btn-prev" title="Previous Step">&larr; 上一步 (Prev)</button>
      <button class="ctrl-btn" id="btn-play" title="Auto-Play / Pause">&#9654; 自动播放 (Auto-Play)</button>
      <button class="ctrl-btn" id="btn-next" title="Next Step">下一步 (Next) &rarr;</button>
      <button class="ctrl-btn" id="btn-last" title="Last Step">末步 (Last) &gt;|</button>
    </div>
    <div class="step-pills" id="step-pills"></div>
    <div class="mono" id="step-cutoff-indicator"></div>
  </div>
  <div class="svg-box" id="trajectory-svg-box"></div>
</div>

<div class="main-grid">
  <div>
    <div class="panel">
      <h2>
        <span id="step-headline"></span>
        <span id="step-state-badge" class="badge badge-info"></span>
      </h2>
      <p id="step-narrative" style="margin:0 0 12px 0; color:#e2e8f0;"></p>
      <div id="step-conviction-box" class="record-card"></div>
      <div id="step-records-container"></div>
    </div>

    <div class="panel">
      <h2>
        <span>当前步骤的证据关系图 (<span id="step-graph-ver">v1</span>)</span>
        <span class="mono" style="font-size:11.5px; color:var(--muted);">点击图中节点可查看历史修订明细</span>
      </h2>
      <div class="svg-box" id="step-graph-svg"></div>
    </div>
  </div>

  <div>
    <div class="panel">
      <h2>
        <span>按时间点隔离未来信息（防上帝视角）</span>
        <span class="badge badge-warning" id="cutoff-badge"></span>
      </h2>
      <div style="margin-bottom:10px;">
        <strong style="color:#86efac; font-size:12.5px;">&#10003; 截至当前步骤已公开的资料：</strong>
        <div id="visible-materials-list" style="margin-top:6px;"></div>
      </div>
      <div>
        <strong style="color:#fcd34d; font-size:12.5px;">&#128274; 尚未发生/未公布的信息（当前时点对模型不可见）：</strong>
        <div id="sealed-materials-list" style="margin-top:6px;"></div>
      </div>
    </div>

    <div class="panel">
      <h2>
        <span>节点详情与历次修订记录</span>
        <span class="badge badge-purple" id="selected-node-badge"></span>
      </h2>
      <div id="node-inspector-body"></div>
    </div>
  </div>
</div>

<script id="irh-storyline-replay-bundle" type="application/json">{embedded_json}</script>
<script>
(function() {{
  "use strict";
  const BUNDLE = JSON.parse(document.getElementById("irh-storyline-replay-bundle").textContent);
  document.getElementById("replay-disclaimer").textContent =
    "本页面按历史时间点回放研究状态与预测核对过程，仅供演示证据链运作方式，不构成任何投资建议。 | " +
    BUNDLE.governance_notice.non_trading_disclaimer;

  let storylineIdx = 0;
  let stepIdx = 0;
  let playTimer = null;
  let selectedNodeId = null;

  function esc(val) {{
    if (val === null || val === undefined) return "";
    return String(val)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }}

  function currentStoryline() {{
    return BUNDLE.storylines[storylineIdx];
  }}

  function stopAutoPlay() {{
    if (playTimer !== null) {{
      clearInterval(playTimer);
      playTimer = null;
    }}
    const btn = document.getElementById("btn-play");
    btn.textContent = "\\u25B6 Auto-Play";
    btn.classList.remove("playing");
  }}

  function toggleAutoPlay() {{
    if (playTimer !== null) {{
      stopAutoPlay();
      return;
    }}
    const btn = document.getElementById("btn-play");
    btn.textContent = "\\u23F8 Pause";
    btn.classList.add("playing");
    playTimer = setInterval(function() {{
      const st = currentStoryline();
      if (stepIdx < st.steps.length - 1) {{
        stepIdx++;
        renderStep();
      }} else {{
        stopAutoPlay();
      }}
    }}, 2200);
  }}

  function renderScenarioTabs() {{
    const tabsEl = document.getElementById("scenario-tabs");
    tabsEl.innerHTML = BUNDLE.storylines.map(function(s, idx) {{
      const activeCls = idx === storylineIdx ? "scenario-btn active" : "scenario-btn";
      return '<button class="' + activeCls + '" data-idx="' + idx + '" role="tab">' + esc(s.title) + '</button>';
    }}).join("");
    tabsEl.querySelectorAll(".scenario-btn").forEach(function(btn) {{
      btn.addEventListener("click", function() {{
        stopAutoPlay();
        storylineIdx = Number(btn.getAttribute("data-idx"));
        stepIdx = 0;
        selectedNodeId = null;
        renderScenarioTabs();
        renderStep();
      }});
    }});
  }}

  function renderTrajectorySvg(st, activeIdx) {{
    const steps = st.steps;
    const width = 920;
    const height = 132;
    const padX = 75;
    const usableW = width - padX * 2;
    const pts = steps.map(function(s, i) {{
      const x = steps.length === 1 ? width / 2 : Math.round(padX + (usableW * i) / (steps.length - 1));
      const lvl = s.conviction.score_level;
      const y = Math.round(98 - (lvl / 100) * 48);
      return {{ x: x, y: y, step: s, idx: i }};
    }});

    let svg = '<svg viewBox="0 0 ' + width + ' ' + height + '" width="100%" height="122" xmlns="http://www.w3.org/2000/svg">';
    svg += '<text x="14" y="16" fill="#94a3b8" font-size="10.5" font-family="monospace">' + esc(st.target_label) + ' — Step-by-Step Epistemic Trajectory</text>';

    for (let i = 1; i < pts.length; i++) {{
      const p0 = pts[i - 1];
      const p1 = pts[i];
      const stroke = i <= activeIdx ? "#38bdf8" : "#334155";
      svg += '<line x1="' + p0.x + '" y1="' + p0.y + '" x2="' + p1.x + '" y2="' + p1.y + '" stroke="' + stroke + '" stroke-width="2.5"/>';
    }}

    pts.forEach(function(p) {{
      const isCurrent = p.idx === activeIdx;
      const status = p.step.conviction.status_label;
      let fill = "#38bdf8";
      if (status.indexOf("RETRACT") !== -1 || status.indexOf("ALERT") !== -1) fill = "#ef4444";
      else if (status.indexOf("CHALLENGED") !== -1 || status.indexOf("PARTIAL") !== -1) fill = "#f59e0b";
      else if (status.indexOf("HIT") !== -1 || status.indexOf("CORROBORATED") !== -1 || status.indexOf("CLOSED") !== -1) fill = "#22c55e";

      const r = isCurrent ? 8 : 5.5;
      const stroke = isCurrent ? "#f8fafc" : "#0b1120";
      svg += '<g class="traj-point" data-step="' + p.idx + '" style="cursor:pointer;">';
      svg += '<circle cx="' + p.x + '" cy="' + p.y + '" r="' + r + '" fill="' + fill + '" stroke="' + stroke + '" stroke-width="2"/>';
      svg += '<text x="' + p.x + '" y="' + (p.y - 11) + '" fill="' + (isCurrent ? "#f8fafc" : "#94a3b8") + '" font-size="9.5" font-weight="' + (isCurrent ? "bold" : "normal") + '" text-anchor="middle" font-family="monospace">' + esc(status) + '</text>';
      svg += '<text x="' + p.x + '" y="120" fill="' + (isCurrent ? "#38bdf8" : "#64748b") + '" font-size="10" text-anchor="middle" font-family="monospace">Step ' + (p.idx + 1) + '</text>';
      svg += '</g>';
    }});

    svg += '</svg>';
    const box = document.getElementById("trajectory-svg-box");
    box.innerHTML = svg;
    box.querySelectorAll(".traj-point").forEach(function(el) {{
      el.addEventListener("click", function() {{
        stopAutoPlay();
        stepIdx = Number(el.getAttribute("data-step"));
        renderStep();
      }});
    }});
  }}

  function renderStepGraph(st, ver) {{
    document.getElementById("step-graph-ver").textContent = "v" + ver;
    const snap = st.version_snapshots[String(ver)];
    const container = document.getElementById("step-graph-svg");
    if (!snap || !snap.graph || !snap.graph.nodes.length) {{
      container.innerHTML = '<div style="padding:24px; color:var(--muted); text-align:center;">Empty state at v' + esc(ver) + '.</div>';
      return;
    }}
    const g = snap.graph;
    const nodeMap = {{}};
    g.nodes.forEach(function(n) {{ nodeMap[n.node_id] = n; }});

    let svg = '<svg viewBox="0 0 920 500" width="100%" height="410" xmlns="http://www.w3.org/2000/svg">';
    svg += '<defs>';
    svg += '<marker id="arr-sup" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M 0 1 L 10 5 L 0 9 z" fill="#22c55e"/></marker>';
    svg += '<marker id="arr-con" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M 0 1 L 10 5 L 0 9 z" fill="#ef4444"/></marker>';
    svg += '<marker id="arr-prv" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M 0 1 L 10 5 L 0 9 z" fill="#94a3b8"/></marker>';
    svg += '</defs>';

    g.edges.forEach(function(e) {{
      const src = nodeMap[e.owner_id];
      const tgt = nodeMap[e.target_id];
      if (!src || !tgt) return;
      let stroke = "#22c55e", dash = "", marker = "url(#arr-sup)";
      if (e.relation === "contradicts") {{
        stroke = "#ef4444";
        dash = 'stroke-dasharray="6 4"';
        marker = "url(#arr-con)";
      }} else if (e.is_provenance) {{
        stroke = "#64748b";
        dash = 'stroke-dasharray="3 3"';
        marker = "url(#arr-prv)";
      }}
      const x1 = src.x, y1 = src.y + 22, x2 = tgt.x, y2 = tgt.y - 24;
      const midX = (x1 + x2) / 2, midY = (y1 + y2) / 2;
      svg += '<path d="M ' + x1 + ' ' + y1 + ' C ' + x1 + ' ' + midY + ', ' + x2 + ' ' + midY + ', ' + x2 + ' ' + y2 + '" fill="none" stroke="' + stroke + '" stroke-width="2" ' + dash + ' marker-end="' + marker + '"/>';
      svg += '<text x="' + midX + '" y="' + (midY - 4) + '" fill="' + stroke + '" font-size="10" text-anchor="middle" font-family="monospace">' + esc(e.relation) + '</text>';
    }});

    g.nodes.forEach(function(n) {{
      let fill = "#1e293b", stroke = "#38bdf8";
      if (n.validity === "retracted" || n.validity === "invalidated") {{ fill = "#3b181e"; stroke = "#ef4444"; }}
      else if (n.kind === "thesis") {{ stroke = "#a855f7"; }}
      else if (n.kind === "evidence") {{ stroke = "#22c55e"; }}
      else if (n.kind === "source_snapshot" || n.kind === "source") {{ stroke = "#f59e0b"; }}
      if (selectedNodeId === n.node_id) stroke = "#f8fafc";

      const w = 180, h = 44, rx = n.x - w / 2, ry = n.y - h / 2;
      const shortLabel = n.label.length > 18 ? n.label.slice(0, 8) + "…" + n.label.slice(-6) : n.label;
      const shortSum = n.summary.length > 26 ? n.summary.slice(0, 25) + "…" : n.summary;
      svg += '<g class="replay-node" data-id="' + esc(n.node_id) + '" style="cursor:pointer;">';
      svg += '<rect x="' + rx + '" y="' + ry + '" width="' + w + '" height="' + h + '" rx="7" fill="' + fill + '" stroke="' + stroke + '" stroke-width="2"/>';
      svg += '<text x="' + n.x + '" y="' + (ry + 16) + '" fill="#f8fafc" font-size="11" font-weight="bold" text-anchor="middle" font-family="monospace">' + esc(shortLabel) + ' (r' + esc(n.revision) + ')</text>';
      svg += '<text x="' + n.x + '" y="' + (ry + 33) + '" fill="#94a3b8" font-size="10" text-anchor="middle">' + esc(shortSum) + '</text>';
      svg += '</g>';
    }});

    svg += '</svg>';
    container.innerHTML = svg;
    container.querySelectorAll(".replay-node").forEach(function(el) {{
      el.addEventListener("click", function() {{
        inspectNode(st, el.getAttribute("data-id"));
      }});
    }});
  }}

  function inspectNode(st, nodeId) {{
    selectedNodeId = nodeId;
    document.getElementById("selected-node-badge").textContent = nodeId;
    const hist = st.object_histories[nodeId] || [];
    const body = document.getElementById("node-inspector-body");
    if (!hist.length) {{
      body.innerHTML = '<p class="mono" style="color:var(--muted);">Provenance node: ' + esc(nodeId) + '</p>';
      renderStepGraph(st, st.steps[stepIdx].state_version);
      return;
    }}
    const latest = hist[hist.length - 1];
    body.innerHTML = hist.map(function(r) {{
      const valCls = r.validity === "active" ? "badge-active" : "badge-retracted";
      const retHtml = r.retraction_reason ? '<div style="color:#fca5a5; font-size:12px; margin-top:3px;">Retraction: ' + esc(r.retraction_reason) + '</div>' : '';
      return '<div style="border-bottom:1px solid var(--border); padding:8px 0;">' +
        '<div class="mono"><strong>r' + esc(r.revision) + '</strong> @ State v' + esc(r.state_version) + ' <span class="badge ' + valCls + '">' + esc(r.validity) + '</span> (conf: ' + esc(r.confidence) + ')</div>' +
        '<div style="margin-top:4px;">' + esc(r.summary) + '</div>' +
        retHtml +
      '</div>';
    }}).join("");
    renderStepGraph(st, st.steps[stepIdx].state_version);
  }}

  function renderStep() {{
    const st = currentStoryline();
    const step = st.steps[stepIdx];

    document.getElementById("storyline-title").textContent = st.title;
    document.getElementById("storyline-subtitle").textContent = st.subtitle;

    // Step pills
    const pillsEl = document.getElementById("step-pills");
    pillsEl.innerHTML = st.steps.map(function(s, idx) {{
      const cls = idx === stepIdx ? "step-pill active" : "step-pill";
      return '<button class="' + cls + '" data-step="' + idx + '">' + esc(s.phase_badge) + '</button>';
    }}).join("");
    pillsEl.querySelectorAll(".step-pill").forEach(function(btn) {{
      btn.addEventListener("click", function() {{
        stopAutoPlay();
        stepIdx = Number(btn.getAttribute("data-step"));
        renderStep();
      }});
    }});

    document.getElementById("step-cutoff-indicator").textContent = "Cutoff: " + step.cutoff_timestamp;
    document.getElementById("step-headline").textContent = "Step " + step.step_index + ": " + step.headline;
    document.getElementById("step-state-badge").textContent = "State " + step.state_transition;
    document.getElementById("step-narrative").textContent = step.narrative;

    const c = step.conviction;
    const cValCls = c.validity === "active" ? "badge-active" : "badge-retracted";
    document.getElementById("step-conviction-box").innerHTML =
      '<div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px;">' +
        '<span class="mono"><strong>Target: ' + esc(c.target_id) + ' (' + esc(c.revision) + ')</strong></span>' +
        '<span><span class="badge ' + cValCls + '">' + esc(c.validity) + '</span> <span class="badge badge-info">' + esc(c.status_label) + '</span></span>' +
      '</div>' +
      '<div class="mono" style="margin-top:6px; color:#7dd3fc;">Conviction / Forecast State: ' + esc(c.confidence_or_probability) + '</div>';

    document.getElementById("step-records-container").innerHTML = (step.key_records || []).map(function(r) {{
      return '<div class="record-card" style="border-left-color:var(--purple);">' +
        '<div class="mono" style="color:#d8b4fe;"><strong>' + esc(r.kind) + '</strong></div>' +
        '<div style="margin-top:3px; font-size:13px;">' + esc(r.detail) + '</div>' +
      '</div>';
    }}).join("");

    // Cutoff materials
    document.getElementById("cutoff-badge").textContent = "as_of <= " + step.cutoff_timestamp;
    const visList = step.visible_materials || [];
    document.getElementById("visible-materials-list").innerHTML = visList.map(function(m) {{
      return '<div class="material-card">' +
        '<div class="mono"><strong>' + esc(m.publisher) + '</strong> (' + esc(m.published_at) + ')</div>' +
        '<div class="mono" style="color:var(--muted);">' + esc(m.locator) + '</div>' +
        '<div style="margin-top:4px;">' + esc(m.quote) + '</div>' +
      '</div>';
    }}).join("");

    const sealedList = step.sealed_future_materials || [];
    document.getElementById("sealed-materials-list").innerHTML = sealedList.length ? sealedList.map(function(m) {{
      return '<div class="material-card sealed">' +
        '<div class="mono"><span class="badge badge-warning">FUTURE_SEALED</span> <strong>' + esc(m.publisher) + '</strong> (' + esc(m.published_at) + ')</div>' +
        '<div style="margin-top:4px; color:var(--muted);">' + esc(m.quote) + '</div>' +
      '</div>';
    }}).join("") : '<div class="material-card"><span class="badge badge-active">ALL_CUTOFFS_REACHED</span> No remaining future materials sealed at this step.</div>';

    renderTrajectorySvg(st, stepIdx);
    inspectNode(st, selectedNodeId || c.target_id);
  }}

  document.getElementById("btn-first").addEventListener("click", function() {{
    stopAutoPlay();
    stepIdx = 0;
    renderStep();
  }});
  document.getElementById("btn-prev").addEventListener("click", function() {{
    stopAutoPlay();
    if (stepIdx > 0) {{ stepIdx--; renderStep(); }}
  }});
  document.getElementById("btn-play").addEventListener("click", toggleAutoPlay);
  document.getElementById("btn-next").addEventListener("click", function() {{
    stopAutoPlay();
    const st = currentStoryline();
    if (stepIdx < st.steps.length - 1) {{ stepIdx++; renderStep(); }}
  }});
  document.getElementById("btn-last").addEventListener("click", function() {{
    stopAutoPlay();
    const st = currentStoryline();
    stepIdx = st.steps.length - 1;
    renderStep();
  }});

  renderScenarioTabs();
  renderStep();
}})();
</script>
</body>
</html>
"""


def export_storyline_replay_html(
    *,
    out_path: Path,
    scenario: str = "all",
    demo_workspace: Path | None = None,
    repository_root: Path | None = None,
    title: str | None = None,
) -> dict[str, Any]:
    """Build and write the single-file offline Storyline & Forecast Replay HTML player."""
    resolved_out = out_path.resolve()
    if resolved_out.exists() and resolved_out.is_dir():
        raise ValueError("OUTPUT_PATH_IS_DIRECTORY")
    if demo_workspace is not None:
        resolved_ws = demo_workspace.resolve()
        if resolved_out == resolved_ws or resolved_ws in resolved_out.parents:
            raise ValueError("OUTPUT_INSIDE_WORKSPACE_FORBIDDEN")

    root = (repository_root or Path(__file__).resolve().parents[3]).resolve()
    bea_ws = (root / DEFAULT_BEA_WORKSPACE_REL).resolve()
    bea_closure = (root / DEFAULT_BEA_CLOSURE_REL).resolve()
    for protected in (bea_ws, bea_closure):
        if resolved_out == protected or protected in resolved_out.parents:
            raise ValueError("OUTPUT_INSIDE_SEALED_PACKAGE_FORBIDDEN")

    bundle = build_storyline_replay_bundle(
        repository_root=root,
        demo_workspace=demo_workspace,
        scenario=scenario,
    )
    html_text = render_storyline_replay_html(bundle, title=title)
    html_bytes = html_text.encode("utf-8")
    digest = hashlib.sha256(html_bytes).hexdigest()

    resolved_out.parent.mkdir(parents=True, exist_ok=True)
    resolved_out.write_bytes(html_bytes)

    return {
        "operation": "report_replay",
        "status": "OK",
        "scenario": scenario,
        "storyline_count": bundle["storyline_count"],
        "storyline_ids": [s["storyline_id"] for s in bundle["storylines"]],
        "output_path": str(resolved_out),
        "output_sha256": digest,
        "byte_length": len(html_bytes),
        "governance_notice": bundle["governance_notice"],
    }
