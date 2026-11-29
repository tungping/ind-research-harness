"""Contracts for versioned, explicit domain research checklists."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, field_validator

from irh.contracts.canonical import ObjectKind
from irh.contracts.watch import WatchQueryReason, WatchResearchMode


class DomainCheckCategory(StrEnum):
    """Stable categories in a domain research checklist."""

    SUBJECT_IDENTITY = "subject_identity"
    PRODUCT_PROCESS_NODE = "product_process_node"
    # Cross-industry alias: serialized value stays "product_process_node".
    CORE_SPECIFICATION = "product_process_node"
    TIME_BASIS = "time_basis"
    METRIC_UNITS = "metric_units"
    FIRST_PARTY_PRIORITY = "first_party_priority"

    @classmethod
    def __get_pydantic_json_schema__(
        cls, core_schema: object, handler: object
    ) -> dict[str, object]:
        json_schema: dict[str, object] = handler(core_schema)  # type: ignore[operator]
        enum_vals = json_schema.get("enum")
        if isinstance(enum_vals, list):
            json_schema["enum"] = list(dict.fromkeys(enum_vals))
        return json_schema


class DomainPlaybookCheck(BaseModel):
    """One explicit domain check and its required completion evidence."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    check_id: str = Field(pattern=r"^[a-z0-9]+-[a-z0-9-]+$")
    category: DomainCheckCategory

    @field_validator("category", mode="before")
    @classmethod
    def _normalize_category_alias(cls, value: object) -> object:
        if isinstance(value, str) and value.strip().lower() == "core_specification":
            return DomainCheckCategory.CORE_SPECIFICATION.value
        return value

    instruction: str = Field(min_length=1)
    completion_evidence: str = Field(min_length=1)


class DomainPlaybookItem(BaseModel):
    """A domain checklist attached to one F2 work item."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    work_item_id: str = Field(pattern=r"^watch-item-[0-9a-f]{24}$")
    query: str = Field(min_length=1)
    reason: WatchQueryReason
    source_object_type: ObjectKind
    source_object_id: str = Field(min_length=1)
    priority: int = Field(ge=1)
    sort_key: str = Field(min_length=1)
    research_mode: WatchResearchMode
    verification_steps: list[str] = Field(min_length=1)
    completion_evidence: list[str] = Field(min_length=1)
    playbook_id: str = Field(pattern=r"^[a-z0-9]+-[a-z0-9-]+$")
    playbook_version: str = Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*-v[0-9]+\.[0-9]+\.[0-9]+$")
    checks: list[DomainPlaybookCheck] = Field(min_length=1)


class DomainPlaybookResult(BaseModel):
    """Stable JSON envelope for the domain-playbook CLI."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: str = Field(pattern="^(ok|empty|unsupported)$")
    domain: str = Field(min_length=1)
    topic_id: str = Field(min_length=1)
    state_version: int = Field(ge=0)
    playbook_id: str = Field(min_length=1)
    playbook_version: str = Field(min_length=1)
    items: list[DomainPlaybookItem] = Field(default_factory=list)
    explanation: str = Field(min_length=1)
