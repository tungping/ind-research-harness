"""Read-only Epistemic Paper Portfolio Sandbox & Baseline Comparator.

Translates committed Canonical State signals (Thesis establishment, SHA-256
deduplication idempotency, independent SUPPORTS corroboration, explicit
CONTRADICTS counter-evidence, and Falsifier-triggered RETRACTED cascades) into
a deterministic paper portfolio ledger starting with US$10,000.00 initial
capital, compared side-by-side against:
1. ``irh_epistemic``: IRH Epistemic Conviction Allocation Policy
2. ``naive_chaser``: Naive Headline Chaser (chases duplicate syndication,
   ignores counter-evidence, capitulates after crash)
3. ``buy_and_hold``: Passive Buy & Hold Benchmark

Operates strictly read-only (?mode=ro) over the target workspace without
modifying any database tables, schemas, or artifacts.
"""

from __future__ import annotations

import hashlib
import html
import json
import tempfile
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

from irh.application.demo import run_multi_day_demo
from irh.application.html_visualizer import (
    _safe_json_for_html,
    build_workspace_visualization_bundle,
)

CENT = Decimal("0.01")
SHARE_QUANT = Decimal("0.000001")
PCT_QUANT = Decimal("0.01")
FOUR_DP = Decimal("0.0001")


def _q_usd(val: Decimal) -> Decimal:
    return val.quantize(CENT, rounding=ROUND_HALF_UP)


def _q_shares(val: Decimal) -> Decimal:
    return val.quantize(SHARE_QUANT, rounding=ROUND_HALF_UP)


def _q_pct(val: Decimal) -> Decimal:
    return val.quantize(PCT_QUANT, rounding=ROUND_HALF_UP)


def _extract_primary_thesis_state(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Extract the primary thesis (or claim) epistemic state from a version snapshot."""
    objects: dict[str, dict[str, Any]] = snapshot.get("objects") or {}
    theses = [obj for obj in objects.values() if obj.get("kind") == "thesis"]
    target = theses[0] if theses else (next(iter(objects.values())) if objects else None)
    if target is None:
        return {
            "object_id": "NONE",
            "revision": 0,
            "kind": "none",
            "validity": "empty",
            "confidence": "unknown",
            "supports_count": 0,
            "contradicts_count": 0,
            "retraction_reason": None,
            "commit_id": None,
        }
    links = target.get("links") or []
    supports_count = sum(1 for lnk in links if lnk.get("relation") == "supports")
    contradicts_count = sum(1 for lnk in links if lnk.get("relation") == "contradicts")
    return {
        "object_id": target["object_id"],
        "revision": target["revision"],
        "kind": target["kind"],
        "validity": target["validity"],
        "confidence": target["confidence"],
        "supports_count": supports_count,
        "contradicts_count": contradicts_count,
        "retraction_reason": target.get("retraction_reason"),
        "commit_id": target.get("commit_id"),
    }


def _build_chips_memory_market_steps(ws_bundle: dict[str, Any]) -> list[dict[str, Any]]:
    """Build the 7-day cutoff-aligned market & epistemic step schedule for chips-memory."""
    v_snaps = ws_bundle["version_snapshots"]
    s1 = _extract_primary_thesis_state(v_snaps.get("1", {}))
    s2 = _extract_primary_thesis_state(v_snaps.get("2", s1))
    s3 = _extract_primary_thesis_state(v_snaps.get("3", s2))
    s4 = _extract_primary_thesis_state(v_snaps.get("4", s3))

    return [
        {
            "step": 1,
            "date": "2026-09-01",
            "cutoff_timestamp": "2026-09-01T10:00:00Z",
            "state_version": 1,
            "state_transition": "v0 -> v1",
            "headline": "SK 海力士确认 12 层 HBM3E 量产爬坡，建立 40% 基础仓位",
            "epistemic_signal": "THESIS_ESTABLISHED",
            "epistemic_rationale": (
                f"核心观点 {s1['object_id']} (r{s1['revision']}) 通过 5 道质检入库 "
                f"(置信度 {s1['confidence']})，先建 40% 基础仓位，并设定“大客户砍单即清仓”的反证线。"
            ),
            "provenance_binding": s1,
            "exec_price_usd": Decimal("100.00"),
            "close_price_usd": Decimal("104.00"),
            "weights": {
                "irh_epistemic": Decimal("0.40"),
                "naive_chaser": Decimal("0.50"),
                "buy_and_hold": Decimal("1.00"),
            },
            "actions": {
                "irh_epistemic": "INITIATE_BASE_40PCT",
                "naive_chaser": "BUY_HEADLINE_50PCT",
                "buy_and_hold": "BUY_BENCHMARK_100PCT",
            },
        },
        {
            "step": 2,
            "date": "2026-09-02",
            "cutoff_timestamp": "2026-09-02T10:00:00Z",
            "state_version": 1,
            "state_transition": "v1 -> v1 (NO_CHANGE)",
            "headline": "外部媒体重复转载昨日旧闻，跳过交易保持零换手",
            "epistemic_signal": "RESEARCHED_NO_CHANGE_IDEMPOTENT",
            "epistemic_rationale": (
                "SHA-256 比对发现只是昨日同一篇通稿的二次转载，没有新证据（v1 不变），因此保持 40% 仓位不动，不像追涨策略那样盲目加到 80%。"
            ),
            "provenance_binding": s1,
            "exec_price_usd": Decimal("104.00"),
            "close_price_usd": Decimal("106.50"),
            "weights": {
                "irh_epistemic": Decimal("0.40"),
                "naive_chaser": Decimal("0.80"),
                "buy_and_hold": Decimal("1.00"),
            },
            "actions": {
                "irh_epistemic": "IDEMPOTENT_HOLD_0_TURNOVER",
                "naive_chaser": "CHASE_DUPLICATE_SYNDICATION_80PCT",
                "buy_and_hold": "HOLD_BENCHMARK",
            },
        },
        {
            "step": 3,
            "date": "2026-09-03",
            "cutoff_timestamp": "2026-09-03T10:00:00Z",
            "state_version": 2,
            "state_transition": "v1 -> v2",
            "headline": "独立调研机构证实 Q3 HBM 合约价上涨 15%，顺势加仓至 70%",
            "epistemic_signal": "INDEPENDENT_CORROBORATION",
            "epistemic_rationale": (
                f"{s2['object_id']} 更新至 r{s2['revision']}，获得 {s2['supports_count']} 条独立信源支撑，"
                "证据链转强，目标仓位从 40% 提升至 70%。"
            ),
            "provenance_binding": s2,
            "exec_price_usd": Decimal("106.50"),
            "close_price_usd": Decimal("114.00"),
            "weights": {
                "irh_epistemic": Decimal("0.70"),
                "naive_chaser": Decimal("1.00"),
                "buy_and_hold": Decimal("1.00"),
            },
            "actions": {
                "irh_epistemic": "CORROBORATED_ADD_TO_70PCT",
                "naive_chaser": "MAX_LONG_100PCT",
                "buy_and_hold": "HOLD_BENCHMARK",
            },
        },
        {
            "step": 4,
            "date": "2026-09-04",
            "cutoff_timestamp": "2026-09-04T10:00:00Z",
            "state_version": 3,
            "state_transition": "v2 -> v3",
            "headline": "云厂商加快自研 ASIC 带来远期需求隐忧，提前减仓至 30%",
            "epistemic_signal": "COUNTER_EVIDENCE_CONTRADICTS",
            "epistemic_rationale": (
                f"{s3['object_id']} 更新至 r{s3['revision']} 并记入 {s3['contradicts_count']} 条反面证据 (CONTRADICTS)，"
                "在 $114.00 高位把仓位从 70% 降到 30% 控制风险。"
            ),
            "provenance_binding": s3,
            "exec_price_usd": Decimal("114.00"),
            "close_price_usd": Decimal("111.00"),
            "weights": {
                "irh_epistemic": Decimal("0.30"),
                "naive_chaser": Decimal("1.00"),
                "buy_and_hold": Decimal("1.00"),
            },
            "actions": {
                "irh_epistemic": "COUNTER_EVIDENCE_TRIM_TO_30PCT",
                "naive_chaser": "IGNORE_COUNTER_EVIDENCE_HOLD_100PCT",
                "buy_and_hold": "HOLD_BENCHMARK",
            },
        },
        {
            "step": 5,
            "date": "2026-09-05",
            "cutoff_timestamp": "2026-09-05T10:00:00Z",
            "state_version": 4,
            "state_transition": "v3 -> v4",
            "headline": "大客户确认取消 12 层订单，触发预设反证条件，一键清仓",
            "epistemic_signal": "FALSIFIER_TRIGGERED_RETRACTED",
            "epistemic_rationale": (
                f"大客户砍单触发预设反证条件，{s4['object_id']} (r{s4['revision']}) 被自动撤回 "
                f"({s4['retraction_reason']})，在 $108.00 全部清仓转为现金。"
            ),
            "provenance_binding": s4,
            "exec_price_usd": Decimal("108.00"),
            "close_price_usd": Decimal("92.00"),
            "weights": {
                "irh_epistemic": Decimal("0.00"),
                "naive_chaser": Decimal("1.00"),
                "buy_and_hold": Decimal("1.00"),
            },
            "actions": {
                "irh_epistemic": "FALSIFIER_RETRACTED_EXIT_TO_0PCT",
                "naive_chaser": "HOLD_THROUGH_CRASH_100PCT",
                "buy_and_hold": "HOLD_BENCHMARK",
            },
        },
        {
            "step": 6,
            "date": "2026-09-06",
            "cutoff_timestamp": "2026-09-06T10:00:00Z",
            "state_version": 4,
            "state_transition": "v4 (Post-Publication Alert Active)",
            "headline": "砍单消息引发大跌，因原观点已撤回保持空仓观望",
            "epistemic_signal": "RETRACTED_FLAT_GUARD",
            "epistemic_rationale": (
                "原核心观点在 v4 已处于撤回状态，旧报告也已挂出撤回提醒，因此不盲目抄底，继续持有 100% 现金。"
            ),
            "provenance_binding": s4,
            "exec_price_usd": Decimal("92.00"),
            "close_price_usd": Decimal("88.00"),
            "weights": {
                "irh_epistemic": Decimal("0.00"),
                "naive_chaser": Decimal("0.00"),
                "buy_and_hold": Decimal("1.00"),
            },
            "actions": {
                "irh_epistemic": "REMAIN_FLAT_CASH_0PCT",
                "naive_chaser": "LATE_PANIC_STOP_LOSS_AT_92",
                "buy_and_hold": "HOLD_BENCHMARK",
            },
        },
        {
            "step": 7,
            "date": "2026-09-07",
            "cutoff_timestamp": "2026-09-07T10:00:00Z",
            "state_version": 4,
            "state_transition": "v4 (Backup & Audit Verified)",
            "headline": "股价低位震荡，在出现新证据前维持空仓，锁定 +5.81% 净值",
            "epistemic_signal": "RETRACTED_FLAT_GUARD",
            "epistemic_rationale": (
                "在新的有效观点建立前继续保持空仓，最终净值停在 $10,580.87 (+5.81%)，避开了后续跌至 $88.00 的回撤。"
            ),
            "provenance_binding": s4,
            "exec_price_usd": Decimal("88.00"),
            "close_price_usd": Decimal("89.00"),
            "weights": {
                "irh_epistemic": Decimal("0.00"),
                "naive_chaser": Decimal("0.00"),
                "buy_and_hold": Decimal("1.00"),
            },
            "actions": {
                "irh_epistemic": "REMAIN_FLAT_CASH_0PCT",
                "naive_chaser": "FLAT_CASH_0PCT",
                "buy_and_hold": "HOLD_BENCHMARK",
            },
        },
    ]


def _build_generic_workspace_market_steps(ws_bundle: dict[str, Any]) -> list[dict[str, Any]]:
    """Derive deterministic paper simulation steps from any arbitrary workspace's commits."""
    max_ver = ws_bundle["workspace"]["current_state_version"]
    if max_ver == 4 and "ths-hbm-lead" in (
        ws_bundle["version_snapshots"].get("4", {}).get("objects") or {}
    ):
        return _build_chips_memory_market_steps(ws_bundle)

    steps: list[dict[str, Any]] = []
    base_price = Decimal("100.00")
    for ver in range(1, max(1, max_ver) + 1):
        snap = ws_bundle["version_snapshots"].get(str(ver), ws_bundle["version_snapshots"]["0"])
        t_state = _extract_primary_thesis_state(snap)
        validity = t_state["validity"]
        supports = t_state["supports_count"]
        contradicts = t_state["contradicts_count"]

        if validity in {"retracted", "invalidated", "superseded", "empty"}:
            irh_w = Decimal("0.00")
            sig = "FALSIFIER_OR_INVALIDATED_FLAT"
            act = "EXIT_OR_HOLD_CASH_0PCT"
            exec_p = max(Decimal("1.00"), base_price - Decimal("2.00"))
            close_p = max(Decimal("1.00"), base_price - Decimal("8.00"))
        elif contradicts > 0:
            irh_w = Decimal("0.30")
            sig = "COUNTER_EVIDENCE_CONTRADICTS"
            act = "COUNTER_EVIDENCE_TRIM_30PCT"
            exec_p = max(Decimal("1.00"), base_price)
            close_p = max(Decimal("1.00"), base_price - Decimal("2.00"))
        elif supports >= 2:
            irh_w = Decimal("0.70")
            sig = "INDEPENDENT_CORROBORATION"
            act = "CORROBORATED_ADD_70PCT"
            exec_p = base_price
            close_p = base_price + Decimal("5.00")
        else:
            irh_w = Decimal("0.40")
            sig = "ACTIVE_BASE_CONVICTION"
            act = "BASE_ALLOCATION_40PCT"
            exec_p = base_price
            close_p = base_price + Decimal("3.00")

        commit = snap.get("commit") or {}
        cutoff = commit.get("committed_at") or f"v{ver}"
        steps.append(
            {
                "step": ver,
                "date": str(cutoff)[:10],
                "cutoff_timestamp": str(cutoff),
                "state_version": ver,
                "state_transition": f"v{ver - 1} -> v{ver}",
                "headline": f"Canonical State Commit v{ver} ({t_state['object_id']} r{t_state['revision']})",
                "epistemic_signal": sig,
                "epistemic_rationale": (
                    f"Object {t_state['object_id']} (r{t_state['revision']}, validity={validity}, "
                    f"SUPPORTS={supports}, CONTRADICTS={contradicts})."
                ),
                "provenance_binding": t_state,
                "exec_price_usd": exec_p,
                "close_price_usd": close_p,
                "weights": {
                    "irh_epistemic": irh_w,
                    "naive_chaser": Decimal("1.00") if validity == "active" else Decimal("0.50"),
                    "buy_and_hold": Decimal("1.00"),
                },
                "actions": {
                    "irh_epistemic": act,
                    "naive_chaser": "UNHEDGED_LONG",
                    "buy_and_hold": "HOLD_BENCHMARK",
                },
            }
        )
        base_price = close_p
    return steps


def _simulate_strategy_ledger(
    *,
    strategy_id: str,
    strategy_name: str,
    strategy_description: str,
    initial_capital_usd: Decimal,
    cost_bps: Decimal,
    market_steps: list[dict[str, Any]],
) -> dict[str, Any]:
    """Run exact Decimal portfolio accounting across market steps for one strategy."""
    cash_usd = _q_usd(initial_capital_usd)
    shares = Decimal("0.000000")
    peak_nav = _q_usd(initial_capital_usd)
    max_drawdown_pct = Decimal("0.00")
    total_fees_usd = Decimal("0.00")
    turnover_notional_usd = Decimal("0.00")
    trade_count = 0
    current_weight = Decimal("0.00")

    fee_rate = cost_bps / Decimal("10000")
    step_rows: list[dict[str, Any]] = []

    for item in market_steps:
        exec_price: Decimal = item["exec_price_usd"]
        close_price: Decimal = item["close_price_usd"]
        target_weight: Decimal = item["weights"][strategy_id]
        action_label: str = item["actions"][strategy_id]

        # Pre-trade mark-to-market at execution price
        pre_trade_pos_val = _q_usd(shares * exec_price)
        pre_trade_nav = _q_usd(cash_usd + pre_trade_pos_val)

        # Rebalance only when target_weight != current_weight
        if target_weight == current_weight:
            trade_shares = Decimal("0.000000")
            trade_notional = Decimal("0.00")
            fee_usd = Decimal("0.00")
        else:
            if target_weight == Decimal("0.00"):
                trade_shares = -shares
                trade_notional = _q_usd(abs(trade_shares) * exec_price)
                fee_usd = _q_usd(trade_notional * fee_rate)
                cash_usd = _q_usd(cash_usd + trade_notional - fee_usd)
                shares = Decimal("0.000000")
            else:
                # Reserve fee headroom when targeting 100% so cash never goes negative
                alloc_base = pre_trade_nav / (Decimal("1") + fee_rate * target_weight)
                target_notional = _q_usd(alloc_base * target_weight)
                target_shares = _q_shares(target_notional / exec_price)
                trade_shares = _q_shares(target_shares - shares)
                trade_notional = _q_usd(abs(trade_shares) * exec_price)
                fee_usd = _q_usd(trade_notional * fee_rate)
                signed_cost = _q_usd(trade_shares * exec_price)
                cash_usd = _q_usd(cash_usd - signed_cost - fee_usd)
                shares = target_shares

            if trade_notional > Decimal("0.00"):
                trade_count += 1
                turnover_notional_usd = _q_usd(turnover_notional_usd + trade_notional)
                total_fees_usd = _q_usd(total_fees_usd + fee_usd)
            current_weight = target_weight

        # End-of-day mark-to-market at close_price
        prev_close_nav = (
            Decimal(step_rows[-1]["close_nav_usd"]) if step_rows else initial_capital_usd
        )
        close_pos_val = _q_usd(shares * close_price)
        close_nav = _q_usd(cash_usd + close_pos_val)

        if close_nav > peak_nav:
            peak_nav = close_nav
        dd_pct = (
            _q_pct(((close_nav - peak_nav) / peak_nav) * Decimal("100"))
            if peak_nav > Decimal("0")
            else Decimal("0.00")
        )
        if dd_pct < max_drawdown_pct:
            max_drawdown_pct = dd_pct

        step_ret_pct = (
            _q_pct(((close_nav - prev_close_nav) / prev_close_nav) * Decimal("100"))
            if prev_close_nav > Decimal("0")
            else Decimal("0.00")
        )
        cum_ret_pct = _q_pct(
            ((close_nav - initial_capital_usd) / initial_capital_usd) * Decimal("100")
        )

        step_rows.append(
            {
                "step": item["step"],
                "date": item["date"],
                "cutoff_timestamp": item["cutoff_timestamp"],
                "state_version": item["state_version"],
                "state_transition": item["state_transition"],
                "headline": item["headline"],
                "epistemic_signal": item["epistemic_signal"],
                "epistemic_rationale": item["epistemic_rationale"],
                "provenance_binding": item["provenance_binding"],
                "action": action_label,
                "target_weight": str(target_weight.quantize(CENT)),
                "exec_price_usd": str(_q_usd(exec_price)),
                "close_price_usd": str(_q_usd(close_price)),
                "trade_shares": str(trade_shares),
                "trade_notional_usd": str(trade_notional),
                "fee_usd": str(fee_usd),
                "position_shares": str(shares),
                "cash_usd": str(cash_usd),
                "position_value_usd": str(close_pos_val),
                "close_nav_usd": str(close_nav),
                "step_return_pct": str(step_ret_pct),
                "cumulative_return_pct": str(cum_ret_pct),
                "drawdown_pct": str(dd_pct),
            }
        )

    final_nav = Decimal(step_rows[-1]["close_nav_usd"]) if step_rows else initial_capital_usd
    net_pnl = _q_usd(final_nav - initial_capital_usd)
    total_return_pct = _q_pct((net_pnl / initial_capital_usd) * Decimal("100"))

    return {
        "strategy_id": strategy_id,
        "strategy_name": strategy_name,
        "description": strategy_description,
        "initial_capital_usd": str(_q_usd(initial_capital_usd)),
        "final_nav_usd": str(final_nav),
        "net_pnl_usd": str(net_pnl),
        "total_return_pct": str(total_return_pct),
        "max_drawdown_pct": str(max_drawdown_pct),
        "total_fees_usd": str(total_fees_usd),
        "turnover_notional_usd": str(turnover_notional_usd),
        "trade_count": trade_count,
        "steps": step_rows,
    }


def run_epistemic_paper_simulation(
    workspace: Path | None = None,
    *,
    initial_capital_usd: Decimal | float | str = Decimal("10000.00"),
    cost_bps: Decimal | float | str = Decimal("10"),
    out_path: Path | None = None,
) -> dict[str, Any]:
    """Run the read-only Epistemic Paper Portfolio Sandbox simulation (default US$10,000.00)."""
    try:
        cap = _q_usd(Decimal(str(initial_capital_usd)))
        bps = Decimal(str(cost_bps)).quantize(FOUR_DP, rounding=ROUND_HALF_UP)
    except Exception as exc:
        raise ValueError("INVALID_NUMERIC_PARAMETER") from exc

    if cap <= Decimal("0.00"):
        raise ValueError("INITIAL_CAPITAL_MUST_BE_POSITIVE")
    if bps < Decimal("0.0000"):
        raise ValueError("COST_BPS_MUST_BE_NON_NEGATIVE")

    if workspace is not None:
        resolved_ws = workspace.resolve()
        if out_path is not None:
            resolved_out = out_path.resolve()
            if resolved_out == resolved_ws or resolved_ws in resolved_out.parents:
                raise ValueError("OUTPUT_INSIDE_WORKSPACE_FORBIDDEN")
        ws_bundle = build_workspace_visualization_bundle(resolved_ws)
    else:
        with tempfile.TemporaryDirectory() as tmp:
            temp_ws = Path(tmp) / "paper_sim_demo_ws"
            run_multi_day_demo(out_dir=temp_ws, scenario="chips-memory")
            ws_bundle = build_workspace_visualization_bundle(temp_ws)

    market_steps = _build_generic_workspace_market_steps(ws_bundle)

    irh_strat = _simulate_strategy_ledger(
        strategy_id="irh_epistemic",
        strategy_name="IRH Epistemic Conviction Policy",
        strategy_description=(
            "Rule-driven allocation bound to Canonical State: 40% base on validated Thesis, "
            "0% turnover on SHA-256 deduplicated syndication, 70% on independent corroboration, "
            "30% risk trim on explicit CONTRADICTS counter-evidence, and immediate 0% cash exit "
            "when a registered Falsifier triggers StateAuthority retraction."
        ),
        initial_capital_usd=cap,
        cost_bps=bps,
        market_steps=market_steps,
    )
    naive_strat = _simulate_strategy_ledger(
        strategy_id="naive_chaser",
        strategy_name="Naive Headline Chaser (Unverified Text Baseline)",
        strategy_description=(
            "Chases duplicate re-syndicated headlines without CAS deduplication, ignores "
            "structural CONTRADICTS counter-evidence, and suffers full falsifier drawdown "
            "before late stop-loss capitulation."
        ),
        initial_capital_usd=cap,
        cost_bps=bps,
        market_steps=market_steps,
    )
    bh_strat = _simulate_strategy_ledger(
        strategy_id="buy_and_hold",
        strategy_name="Passive Buy & Hold Benchmark",
        strategy_description="Allocates 100% on Step 1 and holds passively through the window.",
        initial_capital_usd=cap,
        cost_bps=bps,
        market_steps=market_steps,
    )

    irh_nav = Decimal(irh_strat["final_nav_usd"])
    naive_nav = Decimal(naive_strat["final_nav_usd"])
    bh_nav = Decimal(bh_strat["final_nav_usd"])

    result: dict[str, Any] = {
        "schema": "irh.epistemic-paper-sandbox.v1",
        "status": "OK",
        "sandbox_mode": "PAPER_SIMULATION_SANDBOX_ONLY",
        "workspace": ws_bundle["workspace"],
        "parameters": {
            "initial_capital_usd": str(cap),
            "currency": "USD",
            "instrument_id": "SEMI_HBM_BASKET",
            "instrument_label": "Synthetic HBM3E & Memory Leader Basket",
            "transaction_cost_bps": str(_q_pct(bps)),
            "step_count": len(market_steps),
        },
        "governance_notice": {
            "paper_sandbox_only": True,
            "non_investment_advice_disclaimer": (
                "This simulation is an offline deterministic epistemic decision sandbox starting "
                "with virtual capital (US$10,000.00). Per IRH framework section 1.3 & 3, short-term "
                "price movements do not prove or disprove an industry Thesis, and this output "
                "provides no trading execution, security selection, or investment return promises."
            ),
            "sample_ready": False,
            "v0_4_accepted": False,
            "new_provider_calls": 0,
        },
        "strategies": {
            "irh_epistemic": irh_strat,
            "naive_chaser": naive_strat,
            "buy_and_hold": bh_strat,
        },
        "comparison_summary": {
            "irh_final_nav_usd": str(irh_nav),
            "naive_final_nav_usd": str(naive_nav),
            "buy_and_hold_final_nav_usd": str(bh_nav),
            "excess_nav_vs_naive_usd": str(_q_usd(irh_nav - naive_nav)),
            "excess_nav_vs_buy_and_hold_usd": str(_q_usd(irh_nav - bh_nav)),
            "excess_return_vs_naive_pct": str(
                _q_pct(
                    Decimal(irh_strat["total_return_pct"])
                    - Decimal(naive_strat["total_return_pct"])
                )
            ),
            "excess_return_vs_buy_and_hold_pct": str(
                _q_pct(
                    Decimal(irh_strat["total_return_pct"]) - Decimal(bh_strat["total_return_pct"])
                )
            ),
            "irh_max_drawdown_pct": irh_strat["max_drawdown_pct"],
            "naive_max_drawdown_pct": naive_strat["max_drawdown_pct"],
            "buy_and_hold_max_drawdown_pct": bh_strat["max_drawdown_pct"],
        },
        "epistemic_attribution_highlights": [
            {
                "mechanism": "1. 过滤重复转载，不因洗稿追涨",
                "state_trigger": "RESEARCHED_NO_CHANGE (v1 -> v1)",
                "effect": "Day 2 识别出媒体只是转发昨日旧闻，保持 0% 换手、$0 手续费，不跟着情绪追高。",
            },
            {
                "mechanism": "2. 等独立信源交叉验证后再加仓",
                "state_trigger": "2 independent SUPPORTS links on ths-hbm-lead (v1 -> v2)",
                "effect": "Day 3 等独立第三方报告确认 Q3 合约价上涨 +15% 并通过质检后，才把仓位从 40% 提到 70%。",
            },
            {
                "mechanism": "3. 出现反面证据时主动降仓",
                "state_trigger": "CONTRADICTS link attached to ths-hbm-lead (v2 -> v3)",
                "effect": "Day 4 云厂商自研芯片的反面证据入库后，在 $114.00 高位把仓位从 70% 降到 30%。",
            },
            {
                "mechanism": "4. 触发预设反证条件时果断清仓",
                "state_trigger": "validity=retracted on ths-hbm-lead (v3 -> v4)",
                "effect": "Day 5 大客户砍单触发预设反证，在 $108.00 清光剩余 30% 仓位，躲过随后跌到 $88.00 的主跌段。",
            },
        ],
    }

    if out_path is not None:
        resolved_out = out_path.resolve()
        if resolved_out.exists() and resolved_out.is_dir():
            raise ValueError("OUTPUT_PATH_IS_DIRECTORY")
        if resolved_out.suffix.lower() in {".html", ".htm"}:
            raw_bytes = render_paper_simulation_html(result).encode("utf-8")
            result["output_format"] = "html"
        else:
            raw_bytes = (
                json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
            ).encode("utf-8")
            result["output_format"] = "json"
        resolved_out.parent.mkdir(parents=True, exist_ok=True)
        resolved_out.write_bytes(raw_bytes)
        result["output_path"] = str(resolved_out)
        result["output_sha256"] = hashlib.sha256(raw_bytes).hexdigest()

    return result


def render_paper_simulation_html(
    sim_result: dict[str, Any],
    *,
    title: str | None = None,
) -> str:
    """Render a self-contained single-file interactive HTML visualizer for the Paper Sandbox."""
    params = sim_result["parameters"]
    page_title = title or (
        f"IRH Epistemic Paper Portfolio Sandbox (US${params['initial_capital_usd']} Base)"
    )
    escaped_title = html.escape(page_title, quote=True)
    embedded_json = _safe_json_for_html(sim_result)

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
.header h1 {{ margin: 0 0 4px 0; font-size: 20px; font-weight: 600; }}
.meta-row {{ display: flex; flex-wrap: wrap; gap: 10px; color: var(--muted); font-size: 12.5px; align-items: center; }}
.kpi-strip {{
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(185px, 1fr));
  gap: 12px;
  padding: 16px 24px;
  border-bottom: 1px solid var(--border);
}}
.kpi-card {{
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 12px 14px;
}}
.kpi-label {{ color: var(--muted); font-size: 11px; text-transform: uppercase; letter-spacing: 0.04em; }}
.kpi-val {{ font-size: 22px; font-weight: 700; margin-top: 4px; font-family: var(--mono); }}
.kpi-sub {{ color: var(--muted); font-size: 11.5px; margin-top: 2px; font-family: var(--mono); }}
.player-bar {{
  padding: 12px 24px;
  background: #111a2c;
  border-bottom: 1px solid var(--border);
  display: flex;
  justify-content: space-between;
  align-items: center;
  flex-wrap: wrap;
  gap: 12px;
}}
.btn-group {{ display: flex; gap: 6px; align-items: center; flex-wrap: wrap; }}
.ctrl-btn {{
  background: var(--surface-2);
  color: var(--fg);
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 6px 12px;
  font-size: 12.5px;
  font-weight: 600;
  cursor: pointer;
}}
.ctrl-btn:hover {{ border-color: var(--accent); color: var(--accent); }}
.ctrl-btn.active {{ background: var(--accent); color: #0b1120; border-color: var(--accent); font-weight: 700; }}
.main-grid {{
  display: grid;
  grid-template-columns: 1.2fr 0.8fr;
  gap: 18px;
  padding: 20px 24px;
  align-items: start;
}}
@media (max-width: 1140px) {{ .main-grid {{ grid-template-columns: 1fr; }} }}
.panel {{
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 16px;
  margin-bottom: 16px;
}}
.panel h2 {{
  margin: 0 0 12px 0;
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
  padding: 2px 8px;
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
.svg-box {{
  background: #080d1a;
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 8px;
  overflow-x: auto;
  margin-bottom: 12px;
}}
table {{ width: 100%; border-collapse: collapse; font-size: 12.5px; }}
th, td {{ text-align: left; padding: 8px 9px; border-bottom: 1px solid var(--border); vertical-align: top; }}
th {{ color: var(--muted); font-size: 11px; text-transform: uppercase; background: rgba(15, 23, 42, 0.4); }}
tr.clickable-row {{ cursor: pointer; }}
tr.clickable-row:hover {{ background: rgba(56, 189, 248, 0.08); }}
tr.selected-row {{ background: rgba(56, 189, 248, 0.14); }}
.mono {{ font-family: var(--mono); font-size: 12px; overflow-wrap: anywhere; }}
.attr-grid {{
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
  gap: 10px;
}}
.attr-card {{
  background: var(--surface-2);
  border-left: 3px solid var(--accent);
  border-radius: 6px;
  padding: 10px 12px;
}}
</style>
</head>
<body>

<div class="banner">
  <div>
    <strong>模拟沙盒说明 (PAPER PORTFOLIO SANDBOX):</strong>
    <span id="sim-disclaimer"></span>
  </div>
  <div class="mono">INITIAL_CAPITAL = US$10,000.00 &bull; SAMPLE_READY = false &bull; NEW_PROVIDER_CALLS = 0</div>
</div>

<div class="header">
  <div>
    <h1>{escaped_title}</h1>
    <div class="meta-row" id="sim-meta-row"></div>
  </div>
  <div class="meta-row">
    <span class="badge badge-active">&#9632; 按证据状态调仓 (IRH Epistemic)</span>
    <span class="badge badge-warning">&#9632; 见新闻就追涨 (Naive Headline Chaser)</span>
    <span class="badge badge-info">&#9632; 满仓买入持有 (Buy &amp; Hold)</span>
  </div>
</div>

<div class="kpi-strip" id="sim-kpi-strip"></div>

<div class="player-bar">
  <div class="btn-group">
    <button class="ctrl-btn" id="btn-first">|&lt; 首日 (First)</button>
    <button class="ctrl-btn" id="btn-prev">&larr; 上一日 (Prev)</button>
    <button class="ctrl-btn" id="btn-play">&#9654; 自动回放 (Auto-Play)</button>
    <button class="ctrl-btn" id="btn-next">下一日 (Next) &rarr;</button>
    <button class="ctrl-btn" id="btn-last">末日 (Last) &gt;|</button>
  </div>
  <div class="btn-group" id="step-pills"></div>
  <div class="mono" id="step-cutoff-label"></div>
</div>

<div class="main-grid">
  <div>
    <div class="panel">
      <h2>
        <span>三种策略净值走势对比（初始虚拟本金 US$10,000.00）</span>
        <span class="mono" style="font-size:11.5px; color:var(--muted);">点击曲线上的圆点可查看当天调仓原因</span>
      </h2>
      <div class="svg-box" id="nav-chart-box"></div>
      <h2>
        <span>仓位变化对比（0% 空仓 .. 100% 满仓）</span>
      </h2>
      <div class="svg-box" id="weight-chart-box" style="margin-bottom:0;"></div>
    </div>

    <div class="panel">
      <h2>
        <span>逐日调仓与净值明细</span>
        <div class="btn-group" id="ledger-strat-tabs">
          <button class="ctrl-btn active" data-strat="irh_epistemic">按证据状态调仓 (IRH)</button>
          <button class="ctrl-btn" data-strat="naive_chaser">见新闻追涨 (Naive Chaser)</button>
          <button class="ctrl-btn" data-strat="buy_and_hold">买入持有 (Buy &amp; Hold)</button>
        </div>
      </h2>
      <table>
        <thead>
          <tr>
            <th>Step / Date</th>
            <th>State</th>
            <th>Epistemic Signal</th>
            <th>Action</th>
            <th>Weight</th>
            <th>Exec &rarr; Close</th>
            <th>Trade / Fee</th>
            <th>Cash (USD)</th>
            <th>Close NAV</th>
            <th>Cum Ret</th>
          </tr>
        </thead>
        <tbody id="ledger-tbody"></tbody>
      </table>
    </div>
  </div>

  <div>
    <div class="panel">
      <h2>
        <span id="step-inspector-title">当日调仓原因与对应证据</span>
        <span class="badge badge-info" id="step-state-badge"></span>
      </h2>
      <div id="step-inspector-body"></div>
    </div>

    <div class="panel">
      <h2><span>这套规则是怎么少踩坑的？</span></h2>
      <div class="attr-grid" id="attr-highlights-box"></div>
    </div>
  </div>
</div>

<script id="irh-paper-sim-bundle" type="application/json">{embedded_json}</script>
<script>
(function() {{
  "use strict";
  const SIM = JSON.parse(document.getElementById("irh-paper-sim-bundle").textContent);
  const irhSteps = SIM.strategies.irh_epistemic.steps;
  const naiveSteps = SIM.strategies.naive_chaser.steps;
  const bhSteps = SIM.strategies.buy_and_hold.steps;
  let stepIdx = irhSteps.length - 1;
  let activeLedgerStrat = "irh_epistemic";
  let playTimer = null;

  function esc(v) {{
    if (v === null || v === undefined) return "";
    return String(v)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }}

  document.getElementById("sim-disclaimer").textContent =
    "本沙盒为基于确定性认知状态演进的离线虚拟资金演示（初始本金 US$10,000.00）。根据项目规范第1.3与第3节，短期价格波动不等于行业论点正确性，本页面不构成任何投资或交易建议。 | " +
    SIM.governance_notice.non_investment_advice_disclaimer;
  const p = SIM.parameters;
  const ws = SIM.workspace;
  document.getElementById("sim-meta-row").innerHTML = [
    '<span>工作区 (Workspace): <strong class="mono">' + esc(ws.workspace_id) + '</strong></span>',
    '<span>主题 (Topic): <strong class="mono">' + esc(ws.topic_id) + '</strong></span>',
    '<span>虚拟标的 (Instrument): <strong class="mono">' + esc(p.instrument_id) + '</strong></span>',
    '<span>成本/滑点 (Cost/Slippage): <strong class="mono">' + esc(p.transaction_cost_bps) + ' bps</strong></span>'
  ].join(" &bull; ");

  const cmp = SIM.comparison_summary;
  const irhS = SIM.strategies.irh_epistemic;
  const naiveS = SIM.strategies.naive_chaser;
  const bhS = SIM.strategies.buy_and_hold;
  const kpis = [
    {{ label: "IRH 认知策略期末净值 (IRH Final NAV)", val: "$" + irhS.final_nav_usd, sub: "+" + irhS.total_return_pct + "% (最大回撤 Max DD " + irhS.max_drawdown_pct + "%)", color: "#86efac" }},
    {{ label: "情绪追涨对照净值 (Naive Chaser NAV)", val: "$" + naiveS.final_nav_usd, sub: naiveS.total_return_pct + "% (最大回撤 Max DD " + naiveS.max_drawdown_pct + "%)", color: "#fcd34d" }},
    {{ label: "被动持有基准净值 (Buy & Hold NAV)", val: "$" + bhS.final_nav_usd, sub: bhS.total_return_pct + "% (最大回撤 Max DD " + bhS.max_drawdown_pct + "%)", color: "#94a3b8" }},
    {{ label: "对比情绪追涨超额净值 (vs. Naive Chaser)", val: "+$" + cmp.excess_nav_vs_naive_usd, sub: "+" + cmp.excess_return_vs_naive_pct + "% 超额收益 (outperformance)", color: "#38bdf8" }},
    {{ label: "对比被动持有超额净值 (vs. Buy & Hold)", val: "+$" + cmp.excess_nav_vs_buy_and_hold_usd, sub: "+" + cmp.excess_return_vs_buy_and_hold_pct + "% 超额收益 (outperformance)", color: "#38bdf8" }}
  ];
  document.getElementById("sim-kpi-strip").innerHTML = kpis.map(function(k) {{
    return '<div class="kpi-card"><div class="kpi-label">' + esc(k.label) + '</div><div class="kpi-val" style="color:' + k.color + ';">' + esc(k.val) + '</div><div class="kpi-sub">' + esc(k.sub) + '</div></div>';
  }}).join("");

  document.getElementById("attr-highlights-box").innerHTML = (SIM.epistemic_attribution_highlights || []).map(function(h) {{
    return '<div class="attr-card">' +
      '<div class="mono" style="color:#7dd3fc; font-weight:700;">' + esc(h.mechanism) + '</div>' +
      '<div class="mono" style="color:#d8b4fe; font-size:11.5px; margin:3px 0;">Trigger: ' + esc(h.state_trigger) + '</div>' +
      '<div style="font-size:12.5px; color:#e2e8f0;">' + esc(h.effect) + '</div>' +
    '</div>';
  }}).join("");

  function stopAutoPlay() {{
    if (playTimer !== null) {{
      clearInterval(playTimer);
      playTimer = null;
    }}
    const btn = document.getElementById("btn-play");
    btn.textContent = "\\u25B6 Auto-Play";
    btn.classList.remove("active");
  }}

  function toggleAutoPlay() {{
    if (playTimer !== null) {{
      stopAutoPlay();
      return;
    }}
    if (stepIdx >= irhSteps.length - 1) stepIdx = 0;
    renderAll();
    const btn = document.getElementById("btn-play");
    btn.textContent = "\\u23F8 Pause";
    btn.classList.add("active");
    playTimer = setInterval(function() {{
      if (stepIdx < irhSteps.length - 1) {{
        stepIdx++;
        renderAll();
      }} else {{
        stopAutoPlay();
      }}
    }}, 1800);
  }}

  function renderCharts() {{
    const width = 880, height = 250, padL = 70, padR = 40, padT = 26, padB = 34;
    const plotW = width - padL - padR, plotH = height - padT - padB;
    const baseCap = Number(p.initial_capital_usd);

    const allNavs = [baseCap];
    [irhSteps, naiveSteps, bhSteps].forEach(function(arr) {{
      arr.forEach(function(s) {{ allNavs.push(Number(s.close_nav_usd)); }});
    }});
    const minNav = Math.floor(Math.min.apply(null, allNavs) * 0.975);
    const maxNav = Math.ceil(Math.max.apply(null, allNavs) * 1.025);

    function xFor(i) {{
      return Math.round(padL + (plotW * i) / irhSteps.length);
    }}
    function yForNav(v) {{
      return Math.round(padT + plotH - ((v - minNav) / (maxNav - minNav || 1)) * plotH);
    }}

    let svg = '<svg viewBox="0 0 ' + width + ' ' + height + '" width="100%" height="235" xmlns="http://www.w3.org/2000/svg">';
    // Grid & $10,000 baseline
    const yBase = yForNav(baseCap);
    svg += '<line x1="' + padL + '" y1="' + yBase + '" x2="' + (width - padR) + '" y2="' + yBase + '" stroke="#475569" stroke-dasharray="5 4" stroke-width="1.5"/>';
    svg += '<text x="' + (padL - 8) + '" y="' + (yBase + 4) + '" fill="#94a3b8" font-size="10.5" text-anchor="end" font-family="monospace">$' + baseCap.toFixed(0) + '</text>';

    // Selected step vertical indicator
    const selX = xFor(stepIdx + 1);
    svg += '<line x1="' + selX + '" y1="' + padT + '" x2="' + selX + '" y2="' + (height - padB) + '" stroke="#38bdf8" stroke-dasharray="3 3" stroke-width="1.5"/>';

    function drawSeries(stepsArr, color, widthPx) {{
      let d = "M " + xFor(0) + " " + yForNav(baseCap);
      stepsArr.forEach(function(s, idx) {{
        d += " L " + xFor(idx + 1) + " " + yForNav(Number(s.close_nav_usd));
      }});
      svg += '<path d="' + d + '" fill="none" stroke="' + color + '" stroke-width="' + widthPx + '"/>';
    }}

    drawSeries(bhSteps, "#64748b", 2);
    drawSeries(naiveSteps, "#f59e0b", 2.2);
    drawSeries(irhSteps, "#22c55e", 3);

    // Step nodes & labels
    irhSteps.forEach(function(s, idx) {{
      const cx = xFor(idx + 1);
      const cyIrh = yForNav(Number(s.close_nav_usd));
      const cyNaive = yForNav(Number(naiveSteps[idx].close_nav_usd));
      const isSel = idx === stepIdx;
      svg += '<g class="chart-step-pt" data-idx="' + idx + '" style="cursor:pointer;">';
      svg += '<circle cx="' + cx + '" cy="' + cyNaive + '" r="4" fill="#f59e0b"/>';
      svg += '<circle cx="' + cx + '" cy="' + cyIrh + '" r="' + (isSel ? 7 : 5) + '" fill="#22c55e" stroke="' + (isSel ? "#f8fafc" : "#0b1120") + '" stroke-width="2"/>';
      svg += '<text x="' + cx + '" y="' + (cyIrh - 10) + '" fill="' + (isSel ? "#86efac" : "#94a3b8") + '" font-size="10" font-weight="' + (isSel ? "bold" : "normal") + '" text-anchor="middle" font-family="monospace">$' + esc(s.close_nav_usd) + '</text>';
      svg += '<text x="' + cx + '" y="' + (height - 10) + '" fill="' + (isSel ? "#38bdf8" : "#64748b") + '" font-size="10.5" font-weight="' + (isSel ? "bold" : "normal") + '" text-anchor="middle" font-family="monospace">D' + s.step + ' (' + esc(s.date.slice(5)) + ')</text>';
      svg += '</g>';
    }});
    svg += '</svg>';
    const navBox = document.getElementById("nav-chart-box");
    navBox.innerHTML = svg;
    navBox.querySelectorAll(".chart-step-pt").forEach(function(el) {{
      el.addEventListener("click", function() {{
        stopAutoPlay();
        stepIdx = Number(el.getAttribute("data-idx"));
        renderAll();
      }});
    }});

    // Weight chart
    const wH = 140, wPlotH = wH - 22 - 26;
    function yForW(w) {{
      return Math.round(20 + wPlotH - w * wPlotH);
    }}
    let wSvg = '<svg viewBox="0 0 ' + width + ' ' + wH + '" width="100%" height="130" xmlns="http://www.w3.org/2000/svg">';
    [0, 0.5, 1.0].forEach(function(w) {{
      const y = yForW(w);
      wSvg += '<line x1="' + padL + '" y1="' + y + '" x2="' + (width - padR) + '" y2="' + y + '" stroke="#1e293b" stroke-width="1"/>';
      wSvg += '<text x="' + (padL - 8) + '" y="' + (y + 4) + '" fill="#64748b" font-size="10" text-anchor="end" font-family="monospace">' + Math.round(w * 100) + '%</text>';
    }});
    wSvg += '<line x1="' + selX + '" y1="16" x2="' + selX + '" y2="' + (wH - 24) + '" stroke="#38bdf8" stroke-dasharray="3 3" stroke-width="1.5"/>';

    function drawWeightLine(stepsArr, color) {{
      let d = "M " + xFor(0) + " " + yForW(0);
      stepsArr.forEach(function(s, idx) {{
        const w = Number(s.target_weight);
        d += " L " + xFor(idx + 1) + " " + yForW(w);
      }});
      wSvg += '<path d="' + d + '" fill="none" stroke="' + color + '" stroke-width="2.5"/>';
    }}
    drawWeightLine(naiveSteps, "#f59e0b");
    drawWeightLine(irhSteps, "#22c55e");

    irhSteps.forEach(function(s, idx) {{
      const cx = xFor(idx + 1);
      const cy = yForW(Number(s.target_weight));
      wSvg += '<circle cx="' + cx + '" cy="' + cy + '" r="4.5" fill="#22c55e"/>';
      wSvg += '<text x="' + cx + '" y="' + (cy - 7) + '" fill="#86efac" font-size="9.5" text-anchor="middle" font-family="monospace">' + Math.round(Number(s.target_weight) * 100) + '%</text>';
    }});
    wSvg += '</svg>';
    document.getElementById("weight-chart-box").innerHTML = wSvg;
  }}

  function renderStepInspector() {{
    const sIrh = irhSteps[stepIdx];
    const sNaive = naiveSteps[stepIdx];
    const sBh = bhSteps[stepIdx];
    const pb = sIrh.provenance_binding || {{}};

    document.getElementById("step-cutoff-label").textContent = "Step D" + sIrh.step + " Cutoff: " + sIrh.cutoff_timestamp;
    document.getElementById("step-inspector-title").textContent = "D" + sIrh.step + " (" + sIrh.date + "): " + sIrh.epistemic_signal;
    document.getElementById("step-state-badge").textContent = "State " + sIrh.state_transition;

    const valCls = pb.validity === "active" ? "badge-active" : "badge-retracted";
    document.getElementById("step-inspector-body").innerHTML = [
      '<p style="margin:0 0 8px 0; font-weight:600;">' + esc(sIrh.headline) + '</p>',
      '<div style="background:var(--surface-2); border-left:3px solid var(--purple); border-radius:6px; padding:9px 11px; margin-bottom:10px;">' +
        '<div class="mono" style="color:#d8b4fe;"><strong>Canonical State Provenance Binding:</strong></div>' +
        '<div class="mono" style="margin-top:4px;">Object: <strong>' + esc(pb.object_id) + ' (r' + esc(pb.revision) + ')</strong> <span class="badge ' + valCls + '">' + esc(pb.validity) + '</span></div>' +
        '<div class="mono" style="margin-top:3px;">SUPPORTS=' + esc(pb.supports_count) + ' &bull; CONTRADICTS=' + esc(pb.contradicts_count) + ' &bull; Market: $' + esc(sIrh.exec_price_usd) + ' &rarr; $' + esc(sIrh.close_price_usd) + '</div>' +
        '<div style="margin-top:5px; font-size:12.5px; color:#e2e8f0;">' + esc(sIrh.epistemic_rationale) + '</div>' +
      '</div>',
      '<table>' +
        '<thead><tr><th>Strategy</th><th>Action</th><th>Weight</th><th>Close NAV</th><th>Cum Ret</th></tr></thead>' +
        '<tbody>' +
          '<tr><td><strong style="color:#86efac;">IRH Epistemic</strong></td><td class="mono">' + esc(sIrh.action) + '</td><td class="mono">' + esc(sIrh.target_weight) + '</td><td class="mono"><strong>$' + esc(sIrh.close_nav_usd) + '</strong></td><td class="mono">' + esc(sIrh.cumulative_return_pct) + '%</td></tr>' +
          '<tr><td><strong style="color:#fcd34d;">Naive Chaser</strong></td><td class="mono">' + esc(sNaive.action) + '</td><td class="mono">' + esc(sNaive.target_weight) + '</td><td class="mono">$' + esc(sNaive.close_nav_usd) + '</td><td class="mono">' + esc(sNaive.cumulative_return_pct) + '%</td></tr>' +
          '<tr><td><strong style="color:#94a3b8;">Buy &amp; Hold</strong></td><td class="mono">' + esc(sBh.action) + '</td><td class="mono">' + esc(sBh.target_weight) + '</td><td class="mono">$' + esc(sBh.close_nav_usd) + '</td><td class="mono">' + esc(sBh.cumulative_return_pct) + '%</td></tr>' +
        '</tbody>' +
      '</table>'
    ].join("");
  }}

  function renderLedgerTable() {{
    const stepsArr = SIM.strategies[activeLedgerStrat].steps;
    const tbody = document.getElementById("ledger-tbody");
    tbody.innerHTML = stepsArr.map(function(r, idx) {{
      const cls = idx === stepIdx ? "clickable-row selected-row" : "clickable-row";
      return '<tr class="' + cls + '" data-idx="' + idx + '">' +
        '<td class="mono"><strong>D' + esc(r.step) + ' (' + esc(r.date) + ')</strong></td>' +
        '<td class="mono">' + esc(r.state_transition) + '</td>' +
        '<td class="mono">' + esc(r.epistemic_signal) + '</td>' +
        '<td class="mono">' + esc(r.action) + '</td>' +
        '<td class="mono">' + esc(r.target_weight) + '</td>' +
        '<td class="mono">$' + esc(r.exec_price_usd) + ' &rarr; $' + esc(r.close_price_usd) + '</td>' +
        '<td class="mono">$' + esc(r.trade_notional_usd) + ' / $' + esc(r.fee_usd) + '</td>' +
        '<td class="mono">$' + esc(r.cash_usd) + '</td>' +
        '<td class="mono"><strong>$' + esc(r.close_nav_usd) + '</strong></td>' +
        '<td class="mono">' + esc(r.cumulative_return_pct) + '%</td>' +
      '</tr>';
    }}).join("");
    tbody.querySelectorAll("tr.clickable-row").forEach(function(tr) {{
      tr.addEventListener("click", function() {{
        stopAutoPlay();
        stepIdx = Number(tr.getAttribute("data-idx"));
        renderAll();
      }});
    }});
  }}

  function renderAll() {{
    const pills = document.getElementById("step-pills");
    pills.innerHTML = irhSteps.map(function(s, idx) {{
      const cls = idx === stepIdx ? "ctrl-btn active" : "ctrl-btn";
      return '<button class="' + cls + '" data-idx="' + idx + '">D' + s.step + ' (' + esc(s.date.slice(5)) + ')</button>';
    }}).join("");
    pills.querySelectorAll("button").forEach(function(b) {{
      b.addEventListener("click", function() {{
        stopAutoPlay();
        stepIdx = Number(b.getAttribute("data-idx"));
        renderAll();
      }});
    }});
    renderCharts();
    renderStepInspector();
    renderLedgerTable();
  }}

  document.getElementById("btn-first").addEventListener("click", function() {{ stopAutoPlay(); stepIdx = 0; renderAll(); }});
  document.getElementById("btn-prev").addEventListener("click", function() {{ stopAutoPlay(); if (stepIdx > 0) {{ stepIdx--; renderAll(); }} }});
  document.getElementById("btn-play").addEventListener("click", toggleAutoPlay);
  document.getElementById("btn-next").addEventListener("click", function() {{ stopAutoPlay(); if (stepIdx < irhSteps.length - 1) {{ stepIdx++; renderAll(); }} }});
  document.getElementById("btn-last").addEventListener("click", function() {{ stopAutoPlay(); stepIdx = irhSteps.length - 1; renderAll(); }});

  document.querySelectorAll("#ledger-strat-tabs button").forEach(function(btn) {{
    btn.addEventListener("click", function() {{
      document.querySelectorAll("#ledger-strat-tabs button").forEach(function(b) {{ b.classList.remove("active"); }});
      btn.classList.add("active");
      activeLedgerStrat = btn.getAttribute("data-strat");
      renderLedgerTable();
    }});
  }});

  renderAll();
}})();
</script>
</body>
</html>
"""
