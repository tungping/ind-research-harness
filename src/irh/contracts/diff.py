"""State diff operations, proposals and commit outcome contracts."""

from __future__ import annotations

import hashlib
import json
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from irh.contracts.canonical import CanonicalLink, CanonicalRevision


class DiffOperationKind(StrEnum):
    CREATE_REVISION = "create_revision"
    RETRACT = "retract"
    SUPERSEDE = "supersede"


class CreateRevisionOp(BaseModel):
    """Operation creating or updating a canonical revision with its explicit links."""

    model_config = ConfigDict(extra="forbid")

    op: Literal["create_revision"] = "create_revision"
    revision: CanonicalRevision
    links: list[CanonicalLink] = Field(default_factory=list)


class RetractOp(BaseModel):
    """Operation retracting an existing canonical object."""

    model_config = ConfigDict(extra="forbid")

    op: Literal["retract"] = "retract"
    object_id: str
    target_revision: int = Field(ge=1)
    reason: str
    justifying_evidence_id: str | None = None


class SupersedeOp(BaseModel):
    """Operation replacing an existing canonical object with another."""

    model_config = ConfigDict(extra="forbid")

    op: Literal["supersede"] = "supersede"
    object_id: str
    old_revision: int = Field(ge=1)
    new_object_id: str
    reason: str


DiffOperation = Annotated[
    CreateRevisionOp | RetractOp | SupersedeOp,
    Field(discriminator="op"),
]


class StateDiff(BaseModel):
    """Atomic proposal of state changes against a base state version."""

    model_config = ConfigDict(extra="forbid")

    diff_id: str
    topic_id: str
    base_state_version: int = Field(ge=0)
    policy_version: str
    idempotency_key: str
    operations: list[DiffOperation] = Field(default_factory=list)
    qa_record_digest: str | None = None
    reason: str = ""
    simulated: bool = False

    def canonical_hash(self) -> str:
        """Compute deterministic SHA-256 hash of the diff payload."""
        dumped = self.model_dump(mode="json")
        canonical_json = json.dumps(dumped, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()


class CommitDisposition(StrEnum):
    """Outcome disposition of a state commit attempt."""

    COMMITTED = "committed"
    NO_CHANGE = "no_change"
    REJECTED = "rejected"
    CONFLICT = "conflict"


class CommitOutcome(BaseModel):
    """Persistent outcome of a commit attempt."""

    model_config = ConfigDict(extra="forbid")

    idempotency_key: str
    diff_hash: str
    disposition: CommitDisposition
    commit_id: str | None = None
    resulting_state_version: int | None = None
    reason: str | None = None
    run_record_id: str | None = None
