"""Competing scenarios (Bull / Base / Bear) coexistence and cross-period metric matrix views.

Pure, deterministic read-only projections over Canonical State version snapshots:
1. ``classify_scenario_branch``: normalizes scenario role tags (BULL, BASE, BEAR, VARIANT).
2. ``build_competing_scenarios_view``: aggregates coexisting competing theses & scenario
   claims with supporting vs. contradicting evidence counts and falsifiers.
3. ``build_cross_period_metric_matrix``: builds an ``Entity × Metric × Period`` comparison
   table from committed Evidence and Claim numeric facts (with optional DomainPack fiscal
   quarter alignment).
4. ``diff_competing_scenarios``: compares scenario branch transitions between two versions.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import Any

from irh.contracts.canonical import ClaimType, LinkRelation, ObjectKind, ValidityStatus
from irh.domain.common import NumericFact
from irh.domain.domain_normalization import align_fiscal_period
from irh.domain.domain_pack import DomainPack

BRANCH_ROLE_ORDER: dict[str, int] = {
    "BULL": 0,
    "BASE": 1,
    "BEAR": 2,
    "PRIMARY_THESIS": 3,
    "VARIANT": 4,
}

_BULL_SCOPES = frozenset({"bull", "scenario:bull", "bull_case", "bull-case", "optimistic"})
_BASE_SCOPES = frozenset(
    {"base", "scenario:base", "base_case", "base-case", "baseline", "consensus"}
)
_BEAR_SCOPES = frozenset(
    {"bear", "scenario:bear", "bear_case", "bear-case", "pessimistic", "downside"}
)

_BULL_TEXT_RE = re.compile(
    r"(?:\[\s*bull(?:\s+case)?\s*\]|\bbull\s+case\b|\bbull\s+scenario\b|看多情景|看多假设|看多|乐观情景|牛市情景)",
    re.IGNORECASE,
)
_BASE_TEXT_RE = re.compile(
    r"(?:\[\s*base(?:\s+case)?\s*\]|\bbase\s+case\b|\bbase\s+scenario\b|基准情景|基准假设|中性情景)",
    re.IGNORECASE,
)
_BEAR_TEXT_RE = re.compile(
    r"(?:\[\s*bear(?:\s+case)?\s*\]|\bbear\s+case\b|\bbear\s+scenario\b|看空情景|看空假设|看空|悲观情景|熊市情景)",
    re.IGNORECASE,
)

_NUMBER_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_])[-+]?(?:\d[\d,]*(?:\.\d+)?|\.\d+)(?:[eE][-+]?\d+)?(?![A-Za-z0-9_])"
)


def classify_scenario_branch(obj: Mapping[str, Any]) -> str | None:
    """Classify a serialized THESIS or CLAIM snapshot dict into a scenario branch label.

    Returns ``"BULL"``, ``"BASE"``, ``"BEAR"``, ``"VARIANT"``, or ``None`` when the object
    is not a scenario branch.
    """
    kind = str(obj.get("kind") or "").lower()
    if kind not in {ObjectKind.THESIS.value, ObjectKind.CLAIM.value}:
        return None

    payload = obj.get("payload")
    payload_map: Mapping[str, Any] = payload if isinstance(payload, Mapping) else {}

    scope_raw = str(payload_map.get("applicable_scope") or "").strip().lower()
    if scope_raw in _BULL_SCOPES:
        return "BULL"
    if scope_raw in _BASE_SCOPES:
        return "BASE"
    if scope_raw in _BEAR_SCOPES:
        return "BEAR"

    oid_lower = str(obj.get("object_id") or "").lower()
    combined_text = " ".join(
        str(part)
        for part in (
            obj.get("summary") or "",
            payload_map.get("statement") or "",
            payload_map.get("hypothesis") or "",
            payload_map.get("subject") or "",
            oid_lower,
        )
        if part
    )

    if _BULL_TEXT_RE.search(combined_text) or oid_lower.endswith(("-bull", "_bull")):
        return "BULL"
    if _BASE_TEXT_RE.search(combined_text) or oid_lower.endswith(("-base", "_base")):
        return "BASE"
    if _BEAR_TEXT_RE.search(combined_text) or oid_lower.endswith(("-bear", "_bear")):
        return "BEAR"

    claim_type = str(payload_map.get("claim_type") or "").lower()
    if claim_type == ClaimType.SCENARIO.value:
        return "VARIANT"
    if scope_raw.startswith("scenario:") or scope_raw.startswith("hypothesis:"):
        return "VARIANT"
    if kind == ObjectKind.THESIS.value and payload_map.get("competing_hypotheses"):
        return "VARIANT"

    return None


def build_competing_scenarios_view(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    """Build a deterministic competing-scenarios (Bull / Base / Bear / Thesis) view."""
    state_version = int(snapshot.get("state_version", 0))
    raw_objects = snapshot.get("objects")
    objects: Mapping[str, Mapping[str, Any]] = (
        raw_objects if isinstance(raw_objects, Mapping) else {}
    )
    raw_links = snapshot.get("links")
    links: list[Mapping[str, Any]] = (
        [lnk for lnk in raw_links if isinstance(lnk, Mapping)]
        if isinstance(raw_links, list)
        else []
    )

    branches: list[dict[str, Any]] = []
    for oid in sorted(objects):
        obj = objects[oid]
        if not isinstance(obj, Mapping):
            continue
        kind = str(obj.get("kind") or "").lower()
        payload = obj.get("payload")
        payload_map: Mapping[str, Any] = payload if isinstance(payload, Mapping) else {}
        classified = classify_scenario_branch(obj)
        is_thesis = kind == ObjectKind.THESIS.value
        is_scenario_claim = kind == ObjectKind.CLAIM.value and (
            str(payload_map.get("claim_type") or "").lower() == ClaimType.SCENARIO.value
            or classified is not None
        )
        if not is_thesis and not is_scenario_claim:
            continue

        branch_role = classified if classified is not None else "PRIMARY_THESIS"

        by_relation: dict[str, set[str]] = {
            LinkRelation.SUPPORTS.value: set(),
            LinkRelation.CONTRADICTS.value: set(),
            LinkRelation.QUALIFIES.value: set(),
            LinkRelation.DEPENDS_ON.value: set(),
        }

        # Collect links owned by this branch OR targeting this branch
        for lnk in links:
            rel = str(lnk.get("relation") or "").lower()
            if rel not in by_relation:
                continue
            owner_id = str(lnk.get("owner_id") or "")
            target_id = str(lnk.get("target_id") or "")
            if owner_id == oid and target_id:
                by_relation[rel].add(target_id)
            elif target_id == oid and owner_id:
                by_relation[rel].add(owner_id)

        supporting_ids = sorted(by_relation[LinkRelation.SUPPORTS.value])
        contradicting_ids = sorted(by_relation[LinkRelation.CONTRADICTS.value])
        qualifying_ids = sorted(by_relation[LinkRelation.QUALIFIES.value])
        depends_on_ids = sorted(by_relation[LinkRelation.DEPENDS_ON.value])

        supports_count = len(supporting_ids)
        contradicts_count = len(contradicting_ids)
        qualifies_count = len(qualifying_ids)
        depends_on_count = len(depends_on_ids)

        competing_raw = payload_map.get("competing_hypotheses")
        competing_hypotheses = (
            [str(x) for x in competing_raw] if isinstance(competing_raw, list) else []
        )
        falsifiers_raw = payload_map.get("falsifiers")
        falsifiers = [str(x) for x in falsifiers_raw] if isinstance(falsifiers_raw, list) else []

        statement = str(payload_map.get("statement") or obj.get("summary") or oid)
        hypothesis = str(payload_map.get("hypothesis") or payload_map.get("subject") or statement)

        branches.append(
            {
                "object_id": oid,
                "kind": kind,
                "revision": int(obj.get("revision", 1)),
                "branch_role": branch_role,
                "validity": str(obj.get("validity") or ValidityStatus.ACTIVE.value),
                "confidence": str(obj.get("confidence") or "unknown"),
                "statement": statement,
                "hypothesis": hypothesis,
                "applicable_scope": str(payload_map.get("applicable_scope") or "general"),
                "competing_hypotheses": competing_hypotheses,
                "falsifiers": falsifiers,
                "retraction_reason": obj.get("retraction_reason"),
                "superseded_by": obj.get("superseded_by"),
                "supports_count": supports_count,
                "contradicts_count": contradicts_count,
                "qualifies_count": qualifies_count,
                "depends_on_count": depends_on_count,
                "supporting_object_ids": supporting_ids,
                "contradicting_object_ids": contradicting_ids,
                "qualifying_object_ids": qualifying_ids,
                "depends_on_object_ids": depends_on_ids,
                "net_support_score": supports_count - contradicts_count,
            }
        )

    branches.sort(
        key=lambda item: (
            BRANCH_ROLE_ORDER.get(item["branch_role"], 99),
            item["object_id"],
        )
    )

    active_branch_count = sum(1 for b in branches if b["validity"] == ValidityStatus.ACTIVE.value)
    retracted_branch_count = sum(
        1 for b in branches if b["validity"] != ValidityStatus.ACTIVE.value
    )

    return {
        "state_version": state_version,
        "active_branch_count": active_branch_count,
        "retracted_branch_count": retracted_branch_count,
        "coexisting_active_scenarios": bool(active_branch_count >= 2),
        "branches": branches,
    }


def diff_competing_scenarios(
    from_snapshot: Mapping[str, Any],
    to_snapshot: Mapping[str, Any],
) -> dict[str, Any]:
    """Compare scenario branch coexistence and net support shifts across two versions."""
    from_view = build_competing_scenarios_view(from_snapshot)
    to_view = build_competing_scenarios_view(to_snapshot)

    from_by_id = {b["object_id"]: b for b in from_view["branches"]}
    to_by_id = {b["object_id"]: b for b in to_view["branches"]}
    all_ids = sorted(set(from_by_id) | set(to_by_id))

    transitions: list[dict[str, Any]] = []
    for oid in all_ids:
        old_b = from_by_id.get(oid)
        new_b = to_by_id.get(oid)
        if old_b is None and new_b is not None:
            transitions.append(
                {
                    "object_id": oid,
                    "branch_role": new_b["branch_role"],
                    "transition": "added",
                    "from_validity": None,
                    "to_validity": new_b["validity"],
                    "from_net_support_score": 0,
                    "to_net_support_score": new_b["net_support_score"],
                }
            )
        elif old_b is not None and new_b is not None:
            if (
                old_b["validity"] != new_b["validity"]
                or old_b["revision"] != new_b["revision"]
                or old_b["net_support_score"] != new_b["net_support_score"]
            ):
                transition = (
                    "retracted"
                    if new_b["validity"] != ValidityStatus.ACTIVE.value
                    and old_b["validity"] == ValidityStatus.ACTIVE.value
                    else "updated"
                )
                transitions.append(
                    {
                        "object_id": oid,
                        "branch_role": new_b["branch_role"],
                        "transition": transition,
                        "from_validity": old_b["validity"],
                        "to_validity": new_b["validity"],
                        "from_net_support_score": old_b["net_support_score"],
                        "to_net_support_score": new_b["net_support_score"],
                    }
                )

    return {
        "from_version": from_view["state_version"],
        "to_version": to_view["state_version"],
        "from_active_branch_count": from_view["active_branch_count"],
        "to_active_branch_count": to_view["active_branch_count"],
        "coexisting_active_scenarios": to_view["coexisting_active_scenarios"],
        "transitions": transitions,
    }


def _normalize_metric_label(raw_text: str, fallback: str) -> str:
    cleaned = _NUMBER_TOKEN_RE.sub("", raw_text)
    cleaned = " ".join(cleaned.replace("%", " ").split()).strip(" -:;,.()")
    return cleaned if cleaned else fallback


def _extract_entity_and_metric(
    obj: Mapping[str, Any],
    nf_dict: Mapping[str, Any],
    linked_claim_subjects: list[str],
) -> tuple[str, str]:
    payload = obj.get("payload")
    payload_map: Mapping[str, Any] = payload if isinstance(payload, Mapping) else {}
    raw_text = str(nf_dict.get("raw_text") or "").strip()

    explicit_subject = str(payload_map.get("subject") or "").strip()
    subject = explicit_subject
    if not subject and linked_claim_subjects:
        subject = linked_claim_subjects[0]

    if ":" in raw_text:
        prefix, rest = raw_text.split(":", 1)
        if prefix.strip() and rest.strip():
            entity = explicit_subject or prefix.strip()
            metric = _normalize_metric_label(rest, fallback=subject or "Metric")
            return entity, metric

    if subject:
        parts = subject.split()
        if len(parts) >= 2:
            entity = parts[0]
            metric = _normalize_metric_label(raw_text, fallback=" ".join(parts[1:]))
            return entity, metric
        return subject, _normalize_metric_label(raw_text, fallback=subject)

    words = raw_text.split()
    if len(words) >= 2:
        entity = words[0].strip(",.:;()")
        metric = _normalize_metric_label(" ".join(words[1:]), fallback=raw_text)
        return (entity or "General"), metric

    return "General", _normalize_metric_label(
        raw_text, fallback=str(obj.get("object_id") or "metric")
    )


def _format_decimal(val: Decimal) -> str:
    if val == 0:
        return "0"
    text = format(val.normalize(), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


_YEAR_ONLY_RE = re.compile(r"^(?:CY|FY)?\s*(\d{4})$", re.IGNORECASE)
_YEAR_MONTH_RE = re.compile(r"^(\d{4})-(\d{1,2})$")
_YEAR_MONTH_DAY_RE = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})$")
_QUARTER_FIRST_RE = re.compile(
    r"^(?:Q([1-4])[\s\-/]*(?:CY|FY)?\s*(\d{2,4})|([1-4])Q\s*(?:CY|FY)?\s*(\d{2,4}))$",
    re.IGNORECASE,
)
_YEAR_QUARTER_RE = re.compile(
    r"^(?:CY|FY)?\s*(\d{2,4})[\s\-/]*Q([1-4])$",
    re.IGNORECASE,
)


def _expand_period_year(raw_year: str) -> int:
    yr = int(raw_year)
    return 2000 + yr if yr < 100 else yr


def _period_sort_key(period: str) -> tuple[int, int, int, str]:
    """Return a deterministic chronological sort key with ``UNSPECIFIED`` before dated periods."""
    text = (period or "").strip()
    if not text or text == "UNSPECIFIED":
        return (-1, 0, 0, period)

    m_ymd = _YEAR_MONTH_DAY_RE.fullmatch(text)
    if m_ymd is not None:
        return (int(m_ymd.group(1)), int(m_ymd.group(2)), int(m_ymd.group(3)), period)

    m_ym = _YEAR_MONTH_RE.fullmatch(text)
    if m_ym is not None:
        return (int(m_ym.group(1)), int(m_ym.group(2)), 0, period)

    m_yq = _YEAR_QUARTER_RE.fullmatch(text)
    if m_yq is not None:
        return (_expand_period_year(m_yq.group(1)), int(m_yq.group(2)) * 3, 0, period)

    m_qf = _QUARTER_FIRST_RE.fullmatch(text)
    if m_qf is not None:
        q_str = m_qf.group(1) or m_qf.group(3)
        yr_str = m_qf.group(2) or m_qf.group(4)
        if q_str and yr_str:
            return (_expand_period_year(yr_str), int(q_str) * 3, 0, period)

    m_y = _YEAR_ONLY_RE.fullmatch(text)
    if m_y is not None:
        return (int(m_y.group(1)), 0, 0, period)

    return (999999, 0, 0, period)


def _normalized_value_key(val_str: str) -> tuple[int, Decimal | str]:
    try:
        return (0, Decimal(val_str).normalize())
    except (InvalidOperation, ValueError):
        return (1, val_str)


def build_cross_period_metric_matrix(
    snapshot: Mapping[str, Any],
    *,
    domain_pack: DomainPack | None = None,
) -> dict[str, Any]:
    """Build a deterministic ``Entity × Metric × Period`` comparison matrix from a snapshot."""
    state_version = int(snapshot.get("state_version", 0))
    raw_objects = snapshot.get("objects")
    objects: Mapping[str, Mapping[str, Any]] = (
        raw_objects if isinstance(raw_objects, Mapping) else {}
    )
    raw_links = snapshot.get("links")
    links: list[Mapping[str, Any]] = (
        [lnk for lnk in raw_links if isinstance(lnk, Mapping)]
        if isinstance(raw_links, list)
        else []
    )

    # Map evidence object_id -> linked claim subjects for entity enrichment
    claim_subjects_by_evidence: dict[str, list[str]] = {}
    for lnk in links:
        owner_id = str(lnk.get("owner_id") or "")
        target_id = str(lnk.get("target_id") or "")
        owner_obj = objects.get(owner_id)
        target_obj = objects.get(target_id)
        if isinstance(owner_obj, Mapping) and isinstance(target_obj, Mapping):
            if (
                owner_obj.get("kind") == ObjectKind.CLAIM.value
                and target_obj.get("kind") == ObjectKind.EVIDENCE.value
            ):
                op = owner_obj.get("payload")
                subj = str(op.get("subject") or "").strip() if isinstance(op, Mapping) else ""
                if subj:
                    claim_subjects_by_evidence.setdefault(target_id, []).append(subj)
            elif (
                target_obj.get("kind") == ObjectKind.CLAIM.value
                and owner_obj.get("kind") == ObjectKind.EVIDENCE.value
            ):
                tp = target_obj.get("payload")
                subj = str(tp.get("subject") or "").strip() if isinstance(tp, Mapping) else ""
                if subj:
                    claim_subjects_by_evidence.setdefault(owner_id, []).append(subj)

    grouped_rows: dict[tuple[str, str, str, str], dict[str, dict[str, Any]]] = {}
    active_entries_by_cell: dict[tuple[tuple[str, str, str, str], str], list[tuple[str, str]]] = {}
    all_periods: set[str] = set()

    for oid in sorted(objects):
        obj = objects[oid]
        if not isinstance(obj, Mapping):
            continue
        kind = str(obj.get("kind") or "").lower()
        if kind not in {ObjectKind.EVIDENCE.value, ObjectKind.CLAIM.value}:
            continue
        payload = obj.get("payload")
        payload_map: Mapping[str, Any] = payload if isinstance(payload, Mapping) else {}
        nf_list = payload_map.get("numeric_facts")
        if not isinstance(nf_list, list) or not nf_list:
            continue

        linked_subjects = sorted(set(claim_subjects_by_evidence.get(oid, [])))
        for nf_raw in nf_list:
            if isinstance(nf_raw, NumericFact):
                nf_dict: Mapping[str, Any] = nf_raw.model_dump()
            elif isinstance(nf_raw, Mapping):
                nf_dict = nf_raw
            else:
                continue

            val_str = str(nf_dict.get("value") or "").strip()
            unit_str = str(nf_dict.get("unit") or "").strip()
            if not val_str or not unit_str:
                continue

            currency_str = str(nf_dict.get("currency") or "").strip()
            raw_period = str(nf_dict.get("period") or "").strip()
            if not raw_period:
                ts = payload_map.get("time_scope")
                if isinstance(ts, Mapping):
                    raw_period = str(ts.get("normalized_value") or ts.get("raw_text") or "").strip()
            if not raw_period:
                raw_period = "UNSPECIFIED"

            entity, metric = _extract_entity_and_metric(obj, nf_dict, linked_subjects)
            owner_hint = f"{entity} {metric} {nf_dict.get('raw_text', '')} {obj.get('summary', '')}"
            aligned_period = (
                align_fiscal_period(domain_pack, raw_period, owner_hint=owner_hint)
                if domain_pack is not None and raw_period != "UNSPECIFIED"
                else raw_period
            ) or raw_period

            all_periods.add(aligned_period)
            row_key = (entity, metric, unit_str, currency_str)
            row_cells = grouped_rows.setdefault(row_key, {})

            cell: dict[str, Any] = {
                "value": val_str,
                "unit": unit_str,
                "currency": currency_str or None,
                "raw_text": str(nf_dict.get("raw_text") or ""),
                "raw_period": raw_period,
                "aligned_period": aligned_period,
                "basis": nf_dict.get("basis"),
                "scale": nf_dict.get("scale"),
                "object_id": oid,
                "kind": kind,
                "revision": int(obj.get("revision", 1)),
                "validity": str(obj.get("validity") or ValidityStatus.ACTIVE.value),
                "snapshot_id": payload_map.get("snapshot_id"),
                "locator": nf_dict.get("source_locator") or payload_map.get("locator"),
                "has_conflict": False,
                "conflicting_values": [],
            }
            if cell["validity"] == ValidityStatus.ACTIVE.value:
                active_entries_by_cell.setdefault((row_key, aligned_period), []).append(
                    (oid, val_str)
                )
            existing = row_cells.get(aligned_period)
            if existing is None or (
                existing["validity"] != ValidityStatus.ACTIVE.value
                and cell["validity"] == ValidityStatus.ACTIVE.value
            ):
                row_cells[aligned_period] = cell

    sorted_periods = sorted(all_periods, key=_period_sort_key)
    rows: list[dict[str, Any]] = []

    for entity, metric, unit_str, currency_str in sorted(grouped_rows):
        row_key = (entity, metric, unit_str, currency_str)
        cells_by_period = grouped_rows[row_key]
        row_periods = sorted(cells_by_period, key=_period_sort_key)
        for p in row_periods:
            cell_obj = cells_by_period[p]
            active_entries = active_entries_by_cell.get((row_key, p), [])
            distinct_vals = {_normalized_value_key(v) for _, v in active_entries}
            if len(distinct_vals) > 1:
                cell_obj["has_conflict"] = True
                cell_obj["conflicting_values"] = [
                    {"object_id": entry_oid, "value": entry_val}
                    for entry_oid, entry_val in active_entries
                ]
            else:
                cell_obj["has_conflict"] = False
                cell_obj["conflicting_values"] = []

        dated_periods = [p for p in row_periods if p != "UNSPECIFIED"]
        period_candidates = dated_periods if dated_periods else row_periods
        latest_period = period_candidates[-1] if period_candidates else None
        latest_value = cells_by_period[latest_period]["value"] if latest_period else None
        prior_period = period_candidates[-2] if len(period_candidates) >= 2 else None
        prior_value = cells_by_period[prior_period]["value"] if prior_period else None

        delta_pct: str | None = None
        if (
            latest_value is not None
            and prior_value is not None
            and latest_period != "UNSPECIFIED"
            and prior_period != "UNSPECIFIED"
        ):
            try:
                d_latest = Decimal(latest_value)
                d_prior = Decimal(prior_value)
                if d_prior != 0:
                    pct = ((d_latest - d_prior) / abs(d_prior)) * Decimal("100")
                    delta_pct = _format_decimal(pct.quantize(Decimal("0.01")))
            except (InvalidOperation, ValueError):
                delta_pct = None

        rows.append(
            {
                "entity": entity,
                "metric": metric,
                "unit": unit_str,
                "currency": currency_str or None,
                "cells_by_period": {p: cells_by_period[p] for p in row_periods},
                "period_count": len(row_periods),
                "latest_period": latest_period,
                "latest_value": latest_value,
                "prior_period": prior_period,
                "prior_value": prior_value,
                "delta_pct": delta_pct,
            }
        )

    return {
        "state_version": state_version,
        "periods": sorted_periods,
        "row_count": len(rows),
        "multi_period_row_count": sum(1 for r in rows if r["period_count"] >= 2),
        "rows": rows,
    }
