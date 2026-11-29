"""Declarative domain research packs (DomainPack): per-industry rule bundles.

A DomainPack replaces the semiconductor defaults that used to be hardcoded in the
application layer. The built-in ``semiconductor`` pack reproduces the exact
historical defaults, so workspaces that never set ``--domain`` behave
byte-for-byte the same as before. Third-party packs only need a TOML file that
follows this module's schema; no application code change is required.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Mapping, Sequence
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from irh.contracts.domain_playbook import DomainCheckCategory
from irh.resources import DOMAINS_DIR

DOMAIN_PACK_SCHEMA_VERSION = "irh-domain-pack.v1"

DOMAIN_ID_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
CHECK_SLUG_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
ID_WITH_SUFFIX_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)+$")
VERSION_WITH_SUFFIX_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*-v[0-9]+\.[0-9]+\.[0-9]+$")
THRESHOLD_DECIMAL_PATTERN = re.compile(r"^0\.[0-9]+$")

BASE_DOMAIN_ID = "semiconductor"


class DomainPackError(ValueError):
    """Raised when a domain pack cannot be resolved or validated."""


class DomainPackNotFoundError(DomainPackError, FileNotFoundError):
    """Raised when no TOML file exists for the requested domain id."""


def _clean_keyword_list(values: Sequence[str], *, field_name: str) -> tuple[str, ...]:
    cleaned: list[str] = []
    for raw in values:
        if not isinstance(raw, str):
            raise ValueError(f"'{field_name}' entries must be strings, got {type(raw).__name__}.")
        text = raw.strip()
        if not text:
            raise ValueError(f"'{field_name}' entries must be non-empty strings.")
        cleaned.append(text)
    return tuple(cleaned)


class TriageKeywordSpec(BaseModel):
    """Ordered keyword lists backing the falsifier/analyze/record triage rules."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    falsifier: tuple[str, ...] = ()
    analyze: tuple[str, ...] = ()
    record: tuple[str, ...] = ()

    @field_validator("falsifier", "analyze", "record", mode="before")
    @classmethod
    def _clean_triage_lists(cls, value: Any) -> tuple[str, ...]:
        if value is None:
            return ()
        return _clean_keyword_list(value, field_name="triage keywords")


class UnitSpec(BaseModel):
    """One convertible unit: its equivalence group and scale against the group base."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    group: str
    scale: str = "1"

    @field_validator("group")
    @classmethod
    def _check_group(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("Unit group must be a non-empty string.")
        return text

    @field_validator("scale")
    @classmethod
    def _check_scale(cls, value: str) -> str:
        try:
            scale = Decimal(str(value).strip())
        except (InvalidOperation, ValueError) as exc:
            raise ValueError(f"Unit scale '{value}' is not a decimal number.") from exc
        if not scale.is_finite() or scale <= 0:
            raise ValueError(f"Unit scale '{value}' must be a positive finite decimal.")
        return str(value).strip()


class ShareSpec(BaseModel):
    """Rules for mutually exclusive share indicators (e.g. market share in %)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    max_total: str = "100.5"
    markers: tuple[str, ...] = ()
    units: tuple[str, ...] = ("%",)

    @field_validator("markers", mode="before")
    @classmethod
    def _clean_markers(cls, value: Any) -> tuple[str, ...]:
        if value is None:
            return ()
        return _clean_keyword_list(value, field_name="share markers")

    @field_validator("units", mode="before")
    @classmethod
    def _clean_units(cls, value: Any) -> tuple[str, ...]:
        if value is None:
            return ()
        return _clean_keyword_list(value, field_name="share units")

    @field_validator("max_total")
    @classmethod
    def _check_max_total(cls, value: str) -> str:
        try:
            total = Decimal(str(value).strip())
        except (InvalidOperation, ValueError) as exc:
            raise ValueError(f"Share max_total '{value}' is not a decimal number.") from exc
        if not total.is_finite() or total <= 0:
            raise ValueError(f"Share max_total '{value}' must be a positive finite decimal.")
        return str(value).strip()


class NormalizationSpec(BaseModel):
    """Calendar alignment, unit conversion, and share-conservation rules."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    default_fiscal_quarter_offset: int = 0
    fiscal_quarter_offsets: dict[str, int] = Field(default_factory=dict)
    units: dict[str, UnitSpec] = Field(default_factory=dict)
    share: ShareSpec | None = None


class AnomalySpec(BaseModel):
    """Versioned detector threshold with optional per-metric overrides."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    threshold_id: str
    threshold_version: str
    comparison: str = "absolute_relative_change"
    minimum_relative_change: str = "0.10"
    label_thresholds: dict[str, str] = Field(default_factory=dict)

    @field_validator("threshold_id")
    @classmethod
    def _check_threshold_id(cls, value: str) -> str:
        if not ID_WITH_SUFFIX_PATTERN.fullmatch(value):
            raise ValueError(
                f"threshold_id '{value}' must look like '<domain>-<name>' in lowercase."
            )
        return value

    @field_validator("threshold_version")
    @classmethod
    def _check_threshold_version(cls, value: str) -> str:
        if not VERSION_WITH_SUFFIX_PATTERN.fullmatch(value):
            raise ValueError(
                f"threshold_version '{value}' must look like '<domain>-v<major>.<minor>.<patch>'."
            )
        return value

    @field_validator("comparison")
    @classmethod
    def _check_comparison(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("Anomaly comparison must be a non-empty string.")
        return text

    @field_validator("minimum_relative_change")
    @classmethod
    def _check_minimum(cls, value: str) -> str:
        if not THRESHOLD_DECIMAL_PATTERN.fullmatch(str(value).strip()):
            raise ValueError(
                f"minimum_relative_change '{value}' must be a decimal in (0, 1) like '0.10'."
            )
        return str(value).strip()

    @field_validator("label_thresholds", mode="before")
    @classmethod
    def _check_label_thresholds(cls, value: Mapping[str, str] | None) -> dict[str, str]:
        if value is None:
            return {}
        if not isinstance(value, Mapping):
            raise ValueError("label_thresholds must be a mapping of label text to threshold.")
        cleaned: dict[str, str] = {}
        for marker, threshold in value.items():
            text = str(marker).strip().lower()
            if not text:
                raise ValueError("label_threshold keys must be non-empty strings.")
            if not THRESHOLD_DECIMAL_PATTERN.fullmatch(str(threshold).strip()):
                raise ValueError(
                    f"label threshold '{threshold}' for '{marker}' must be a decimal "
                    "in (0, 1) like '0.05'."
                )
            cleaned[text] = str(threshold).strip()
        return cleaned


class DomainPackCheckSpec(BaseModel):
    """One reusable domain check; check ids are prefixed with the domain id."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    check_slug: str
    category: DomainCheckCategory
    instruction: str = Field(min_length=1)
    completion_evidence: str = Field(min_length=1)

    @field_validator("category", mode="before")
    @classmethod
    def _normalize_category_alias(cls, value: Any) -> Any:
        if isinstance(value, str) and value.strip().lower() == "core_specification":
            return DomainCheckCategory.CORE_SPECIFICATION.value
        return value

    @field_validator("check_slug")
    @classmethod
    def _check_slug(cls, value: str) -> str:
        text = value.strip().lower()
        if not CHECK_SLUG_PATTERN.fullmatch(text):
            raise ValueError(
                f"check_slug '{value}' must be lowercase alphanumeric words joined by '-'."
            )
        return text


class DomainPack(BaseModel):
    """Validated in-memory view of one domain pack TOML file."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: str = DOMAIN_PACK_SCHEMA_VERSION
    domain_id: str
    playbook_id: str
    playbook_version: str
    name: str = Field(min_length=1)
    analyst_role: str = Field(min_length=1)
    triage: TriageKeywordSpec = Field(default_factory=TriageKeywordSpec)
    normalization: NormalizationSpec = Field(default_factory=NormalizationSpec)
    anomaly: AnomalySpec
    checks: tuple[DomainPackCheckSpec, ...] = Field(min_length=1)

    @field_validator("domain_id")
    @classmethod
    def _check_domain_id(cls, value: str) -> str:
        text = value.strip().lower()
        if not DOMAIN_ID_PATTERN.fullmatch(text):
            raise ValueError(
                f"domain_id '{value}' must be lowercase alphanumeric words joined by '-'."
            )
        return text

    @field_validator("schema_version")
    @classmethod
    def _check_schema_version(cls, value: str) -> str:
        if value != DOMAIN_PACK_SCHEMA_VERSION:
            raise ValueError(
                f"Unsupported domain pack schema_version '{value}'; "
                f"expected '{DOMAIN_PACK_SCHEMA_VERSION}'."
            )
        return value

    @model_validator(mode="after")
    def _check_id_prefixes(self) -> DomainPack:
        domain = self.domain_id
        for field_name, pattern, kind in (
            ("playbook_id", ID_WITH_SUFFIX_PATTERN, "like '<domain>-<name>'"),
            (
                "playbook_version",
                VERSION_WITH_SUFFIX_PATTERN,
                "like '<domain>-v<major>.<minor>.<patch>'",
            ),
        ):
            value = getattr(self, field_name)
            if not pattern.fullmatch(value) or not value.startswith(f"{domain}-"):
                raise ValueError(
                    f"{field_name} '{value}' must start with '{domain}-' and look {kind}."
                )
        anomaly = self.anomaly
        if not anomaly.threshold_id.startswith(f"{domain}-"):
            raise ValueError(f"threshold_id '{anomaly.threshold_id}' must start with '{domain}-'.")
        if not anomaly.threshold_version.startswith(f"{domain}-v"):
            raise ValueError(
                f"threshold_version '{anomaly.threshold_version}' must start with '{domain}-v'."
            )
        slugs = [check.check_slug for check in self.checks]
        if len(set(slugs)) != len(slugs):
            raise ValueError(f"Duplicate check_slug entries in domain pack '{domain}'.")
        return self

    def threshold_for_measurement(self, measurement_key: str) -> Decimal:
        """Resolve the applicable relative-change threshold for one measurement key.

        The longest matching label marker wins; unmatched measurements use the pack
        default. Matching is case-insensitive and restricted to the label portion
        of the key (``label=<masked text>|...``).
        """
        label = measurement_key.split("|", 1)[0]
        if label.startswith("label="):
            label = label.removeprefix("label=")
        lowered = label.lower()
        best: tuple[int, Decimal] | None = None
        for marker, threshold in self.anomaly.label_thresholds.items():
            if marker and marker in lowered:
                candidate = (len(marker), Decimal(threshold))
                if best is None or candidate[0] > best[0]:
                    best = candidate
        return best[1] if best is not None else Decimal(self.anomaly.minimum_relative_change)


def merge_keywords(pack_values: Sequence[str], base_values: Sequence[str]) -> tuple[str, ...]:
    """Merge pack keywords in front of sector-neutral base keywords.

    Dedupes case-insensitively so the built-in semiconductor pack (which records
    the historical keyword lists verbatim) produces exactly the old rule order.
    """
    merged: list[str] = []
    seen: set[str] = set()
    for keyword in (*pack_values, *base_values):
        key = keyword.casefold()
        if not key or key in seen:
            continue
        seen.add(key)
        merged.append(keyword)
    return tuple(merged)


def available_domain_ids(*, domains_dir: Path = DOMAINS_DIR) -> list[str]:
    """List domain ids that have a built-in TOML pack."""
    if not domains_dir.is_dir():
        return []
    return sorted(path.stem for path in domains_dir.glob("*.toml"))


def normalize_domain_id(domain_id: str) -> str:
    """Normalize and validate a domain id; raises DomainPackError when illegal."""
    text = (domain_id or "").strip().lower()
    if not DOMAIN_ID_PATTERN.fullmatch(text):
        raise DomainPackError(
            f"Invalid domain_id '{domain_id}'. Use lowercase alphanumeric words joined by '-'."
        )
    return text


def load_domain_pack(domain_id: str, *, domains_dir: Path = DOMAINS_DIR) -> DomainPack:
    """Load and validate the built-in TOML pack for one domain id."""
    normalized = normalize_domain_id(domain_id)
    candidate = domains_dir / f"{normalized}.toml"
    if not candidate.is_file():
        known = ", ".join(available_domain_ids(domains_dir=domains_dir)) or "<none>"
        raise DomainPackNotFoundError(
            f"No domain pack found for '{normalized}'. Available packs: {known}."
        )
    return load_domain_pack_from_file(candidate)


def load_domain_pack_from_file(path: Path) -> DomainPack:
    """Load and validate a domain pack from an explicit TOML file path."""
    try:
        data: Any = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise DomainPackError(f"Cannot read domain pack file '{path}': {exc}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise DomainPackError(f"Invalid TOML in domain pack file '{path}': {exc}") from exc
    if not isinstance(data, dict):
        raise DomainPackError(f"Domain pack file '{path}' must decode to a TOML table.")
    try:
        return DomainPack.model_validate(data)
    except ValueError as exc:
        raise DomainPackError(f"Invalid domain pack file '{path}': {exc}") from exc


def load_workspace_domain_pack(workspace_path: Path) -> DomainPack:
    """Load the pack bound to a workspace (local copy wins, built-in fallback).

    ``irh init`` copies the selected built-in pack into ``config/domain.toml`` so
    operators can read and version the exact rules in force. Editing that copy is
    supported; it must keep the workspace-declared ``domain_id``.
    """
    from irh.application.workspace import load_workspace_config

    ws = Path(workspace_path)
    config = load_workspace_config(ws)
    local_copy = ws / "config" / "domain.toml"
    if local_copy.is_file():
        pack = load_domain_pack_from_file(local_copy)
        if pack.domain_id != config.domain:
            raise DomainPackError(
                f"Workspace domain is '{config.domain}' but config/domain.toml "
                f"declares '{pack.domain_id}'. Re-run 'irh init --domain' or fix the copy."
            )
        return pack
    return load_domain_pack(config.domain)
