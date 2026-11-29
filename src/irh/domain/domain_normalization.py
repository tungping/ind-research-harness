"""DomainPack-driven fiscal calendar alignment, unit conversion, and share conservation."""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

from irh.domain.common import NumericFact
from irh.domain.domain_pack import DomainPack, UnitSpec

_FISCAL_QUARTER_RE = re.compile(
    r"(?:(?P<prefix_q>[1-4])Q\s*FY\s*(?P<prefix_yr>\d{2,4})"
    r"|FY\s*(?P<yr>\d{2,4})[\s\-/]*Q(?P<q>[1-4]))",
    re.IGNORECASE,
)

_CALENDAR_QUARTER_RE = re.compile(
    r"(?:(?P<cy_tag>CY)\s*(?P<cy_yr>\d{2,4})[\s\-/]*Q(?P<cy_q>[1-4])"
    r"|(?P<iso_yr>\d{4})[\s\-/]*Q(?P<iso_q>[1-4])"
    r"|Q(?P<q_first>[1-4])[\s\-/]*(?:CY\s*)?(?P<yr_after>\d{4})"
    r"|(?P<q_short>[1-4])Q\s*(?:CY\s*)?(?P<yr_short>\d{2,4}))",
    re.IGNORECASE,
)


def _expand_year(raw_year: str) -> int:
    yr = int(raw_year)
    if yr < 100:
        return 2000 + yr
    return yr


def _resolve_fiscal_offset(
    pack: DomainPack,
    period_text: str,
    owner_hint: str | None,
) -> tuple[int, bool]:
    """Return (quarter_offset, matched_explicit_rule) for a fiscal period."""
    haystack = f"{period_text} {owner_hint or ''}".lower()
    offsets = pack.normalization.fiscal_quarter_offsets
    best_match: tuple[int, int] | None = None
    for key, offset in offsets.items():
        norm_key = key.strip().lower()
        if not norm_key:
            continue
        pattern = rf"(?<![a-z0-9]){re.escape(norm_key)}(?![a-z0-9])"
        if re.search(pattern, haystack):
            cand = (len(norm_key), int(offset))
            if best_match is None or cand[0] > best_match[0]:
                best_match = cand
    if best_match is not None:
        return best_match[1], True
    default_offset = int(pack.normalization.default_fiscal_quarter_offset)
    return default_offset, default_offset != 0


def align_fiscal_period(
    pack: DomainPack,
    period: str | None,
    *,
    owner_hint: str | None = None,
) -> str | None:
    """Normalize a calendar or fiscal quarter label into a canonical CY quarter.

    Examples (with Micron=-1, NVIDIA=-4 in ``semiconductor.toml``):
    - ``("FY26Q1", owner_hint="Micron")`` -> ``"CY2025Q4"``
    - ``("FY2026Q1", owner_hint="NVIDIA")`` -> ``"CY2025Q1"``
    - ``("2025-Q4", owner_hint=None)`` -> ``"CY2025Q4"``
    - ``("CY25Q4", owner_hint=None)`` -> ``"CY2025Q4"``
    """
    if period is None:
        return None
    raw = period.strip()
    if not raw:
        return raw

    fiscal_match = _FISCAL_QUARTER_RE.search(raw)
    if fiscal_match is not None:
        yr_str = fiscal_match.group("yr") or fiscal_match.group("prefix_yr")
        q_str = fiscal_match.group("q") or fiscal_match.group("prefix_q")
        year = _expand_year(yr_str)
        quarter = int(q_str)
        offset, matched = _resolve_fiscal_offset(pack, raw, owner_hint)
        if matched:
            total_quarters = year * 4 + (quarter - 1) + offset
            cy_year, cy_q_zero = divmod(total_quarters, 4)
            return f"CY{cy_year}Q{cy_q_zero + 1}"
        return f"FY{year}Q{quarter}"

    cal_match = _CALENDAR_QUARTER_RE.fullmatch(raw)
    if cal_match is not None:
        yr_str = (
            cal_match.group("cy_yr")
            or cal_match.group("iso_yr")
            or cal_match.group("yr_after")
            or cal_match.group("yr_short")
        )
        q_str = (
            cal_match.group("cy_q")
            or cal_match.group("iso_q")
            or cal_match.group("q_first")
            or cal_match.group("q_short")
        )
        year = _expand_year(yr_str)
        quarter = int(q_str)
        return f"CY{year}Q{quarter}"

    return raw


def _lookup_unit(pack: DomainPack, unit: str) -> UnitSpec | None:
    key = unit.strip().lower()
    for name, spec in pack.normalization.units.items():
        if name.strip().lower() == key:
            return spec
    return None


def are_units_compatible(pack: DomainPack, unit_a: str, unit_b: str) -> bool:
    """Return True if unit_a and unit_b are identical or belong to the same DomainPack unit group."""
    norm_a = unit_a.strip().lower()
    norm_b = unit_b.strip().lower()
    if norm_a == norm_b:
        return True
    spec_a = _lookup_unit(pack, norm_a)
    spec_b = _lookup_unit(pack, norm_b)
    return bool(spec_a is not None and spec_b is not None and spec_a.group == spec_b.group)


def convert_unit_value(
    pack: DomainPack,
    value: Decimal | str,
    from_unit: str,
    to_unit: str,
) -> Decimal | None:
    """Convert ``value`` from ``from_unit`` to ``to_unit`` using DomainPack unit scales.

    Returns ``None`` if the units are not in the same group or ``value`` is not a valid Decimal.
    """
    try:
        dec_val = value if isinstance(value, Decimal) else Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    if not dec_val.is_finite():
        return None

    norm_from = from_unit.strip().lower()
    norm_to = to_unit.strip().lower()
    if norm_from == norm_to:
        return dec_val

    spec_from = _lookup_unit(pack, norm_from)
    spec_to = _lookup_unit(pack, norm_to)
    if spec_from is None or spec_to is None or spec_from.group != spec_to.group:
        return None

    base_value = dec_val * Decimal(spec_from.scale)
    return base_value / Decimal(spec_to.scale)


def is_share_fact(
    pack: DomainPack,
    nf: NumericFact,
    *,
    claim_text: str = "",
) -> bool:
    """Check whether a NumericFact represents a mutually exclusive share metric."""
    share_spec = pack.normalization.share
    unit_lower = nf.unit.strip().lower()
    if unit_lower in ("market_share_%", "market_share_pct", "share_%"):
        return True
    if share_spec is None:
        return False

    allowed_units = {u.strip().lower() for u in share_spec.units}
    unit_ok = unit_lower in allowed_units or any(
        are_units_compatible(pack, unit_lower, u) for u in allowed_units
    )
    if not unit_ok:
        return False

    basis_lower = (nf.basis or "").lower()
    if (
        "market_share" in basis_lower
        or "market-share" in basis_lower
        or "metric:share" in basis_lower
    ):
        return True

    combined_text = f"{nf.raw_text} {claim_text}".lower()
    return any(marker.lower() in combined_text for marker in share_spec.markers if marker)


def normalize_share_percentage(pack: DomainPack, nf: NumericFact) -> Decimal | None:
    """Convert a share NumericFact's value into percentage points (0..100 scale)."""
    try:
        dec_val = Decimal(str(nf.value).strip())
    except (InvalidOperation, ValueError):
        return None
    if not dec_val.is_finite():
        return None

    unit_lower = nf.unit.strip().lower()
    if unit_lower in ("%", "pct", "percent", "market_share_%", "market_share_pct", "share_%"):
        return dec_val

    converted = convert_unit_value(pack, dec_val, nf.unit, "%")
    return converted
