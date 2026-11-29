"""Initial IRH persistence schema.

Revision ID: 0001_initial_schema
Revises: None
Create Date: 2026-09-05 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0001_initial_schema"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "workspace_meta",
        sa.Column("workspace_id", sa.String(), nullable=False),
        sa.Column("mode", sa.String(), nullable=False),
        sa.Column("state_version", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("active_policy_id", sa.String(), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id"),
    )

    op.create_table(
        "policy_versions",
        sa.Column("policy_id", sa.String(), nullable=False),
        sa.Column("version", sa.String(), nullable=False),
        sa.Column("canonical_hash", sa.String(), nullable=False),
        sa.Column("payload_json", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("policy_id", "version"),
    )

    op.create_table(
        "artifacts",
        sa.Column("sha256", sa.String(), nullable=False),
        sa.Column("relative_path", sa.String(), nullable=False),
        sa.Column("byte_size", sa.Integer(), nullable=False),
        sa.Column("media_type", sa.String(), nullable=False),
        sa.Column("synthetic", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.Column("created_at", sa.String(), nullable=False),
        sa.PrimaryKeyConstraint("sha256"),
    )

    op.create_table(
        "sources",
        sa.Column("source_id", sa.String(), nullable=False),
        sa.Column("canonical_locator", sa.String(), nullable=False),
        sa.Column("publisher", sa.String(), nullable=False),
        sa.Column("source_type", sa.String(), nullable=False),
        sa.Column("identity_key", sa.String(), nullable=False),
        sa.PrimaryKeyConstraint("source_id"),
        sa.UniqueConstraint("identity_key"),
    )

    op.create_table(
        "source_snapshots",
        sa.Column("snapshot_id", sa.String(), nullable=False),
        sa.Column("source_id", sa.String(), nullable=False),
        sa.Column("raw_hash", sa.String(), nullable=False),
        sa.Column("normalized_hash", sa.String(), nullable=False),
        sa.Column("published_at", sa.String(), nullable=False),
        sa.Column("event_time", sa.String(), nullable=True),
        sa.Column("data_period", sa.String(), nullable=True),
        sa.Column("acquired_at", sa.String(), nullable=False),
        sa.Column("available_at", sa.String(), nullable=True),
        sa.Column("provenance", sa.String(), nullable=False),
        sa.Column("synthetic", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.ForeignKeyConstraint(["source_id"], ["sources.source_id"]),
        sa.ForeignKeyConstraint(["raw_hash"], ["artifacts.sha256"]),
        sa.ForeignKeyConstraint(["normalized_hash"], ["artifacts.sha256"]),
        sa.PrimaryKeyConstraint("snapshot_id"),
    )

    op.create_table(
        "observations",
        sa.Column("observation_id", sa.String(), nullable=False),
        sa.Column("snapshot_id", sa.String(), nullable=False),
        sa.Column("locator", sa.String(), nullable=False),
        sa.Column("text_hash", sa.String(), nullable=False),
        sa.Column("candidate_event_key", sa.String(), nullable=True),
        sa.Column("created_at", sa.String(), nullable=False),
        sa.Column("identity_key", sa.String(), nullable=False),
        sa.ForeignKeyConstraint(["snapshot_id"], ["source_snapshots.snapshot_id"]),
        sa.PrimaryKeyConstraint("observation_id"),
        sa.UniqueConstraint("identity_key"),
    )

    op.create_table(
        "runs",
        sa.Column("run_id", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("topic_id", sa.String(), nullable=False),
        sa.Column("lifecycle", sa.String(), nullable=False),
        sa.Column("stage", sa.String(), nullable=False),
        sa.Column("wait_reason", sa.String(), nullable=True),
        sa.Column("completeness", sa.String(), nullable=True),
        sa.Column("resolution", sa.String(), nullable=True),
        sa.Column("commit_disposition", sa.String(), nullable=True),
        sa.Column("checkpoint_version", sa.Integer(), nullable=False, server_default="0"),
        sa.PrimaryKeyConstraint("run_id"),
    )

    op.create_table(
        "run_records",
        sa.Column("record_id", sa.String(), nullable=False),
        sa.Column("run_id", sa.String(), nullable=False),
        sa.Column("record_kind", sa.String(), nullable=False),
        sa.Column("stage", sa.String(), nullable=False),
        sa.Column("attempt_no", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("input_digest", sa.String(), nullable=False),
        sa.Column("artifact_hash", sa.String(), nullable=True),
        sa.Column("payload_json", sa.Text(), nullable=False),
        sa.Column("created_at", sa.String(), nullable=False),
        sa.ForeignKeyConstraint(["run_id"], ["runs.run_id"]),
        sa.ForeignKeyConstraint(["artifact_hash"], ["artifacts.sha256"]),
        sa.PrimaryKeyConstraint("record_id"),
    )

    op.create_table(
        "contracts",
        sa.Column("contract_id", sa.String(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("run_id", sa.String(), nullable=False),
        sa.Column("base_state_version", sa.Integer(), nullable=False),
        sa.Column("policy_id", sa.String(), nullable=False),
        sa.Column("payload_hash", sa.String(), nullable=False),
        sa.Column("schema_version", sa.String(), nullable=False),
        sa.ForeignKeyConstraint(["run_id"], ["runs.run_id"]),
        sa.PrimaryKeyConstraint("contract_id", "version"),
    )

    op.create_table(
        "proposals",
        sa.Column("proposal_id", sa.String(), nullable=False),
        sa.Column("contract_id", sa.String(), nullable=False),
        sa.Column("contract_version", sa.Integer(), nullable=False),
        sa.Column("base_state_version", sa.Integer(), nullable=False),
        sa.Column("diff_hash", sa.String(), nullable=False),
        sa.Column("payload_json", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("proposal_id"),
    )

    op.create_table(
        "commit_outcomes",
        sa.Column("idempotency_key", sa.String(), nullable=False),
        sa.Column("diff_hash", sa.String(), nullable=False),
        sa.Column("disposition", sa.String(), nullable=False),
        sa.Column("commit_id", sa.String(), nullable=True),
        sa.Column("resulting_state_version", sa.Integer(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("idempotency_key"),
    )

    op.create_table(
        "commits",
        sa.Column("commit_id", sa.String(), nullable=False),
        sa.Column("state_version", sa.Integer(), nullable=False),
        sa.Column("parent_version", sa.Integer(), nullable=False),
        sa.Column("proposal_id", sa.String(), nullable=True),
        sa.Column("run_id", sa.String(), nullable=True),
        sa.Column("policy_id", sa.String(), nullable=False),
        sa.Column("committed_at", sa.String(), nullable=False),
        sa.PrimaryKeyConstraint("commit_id"),
        sa.UniqueConstraint("state_version"),
    )

    op.create_table(
        "canonical_revisions",
        sa.Column("object_id", sa.String(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("topic_id", sa.String(), nullable=False),
        sa.Column("commit_id", sa.String(), nullable=False),
        sa.Column("validity", sa.String(), nullable=False),
        sa.Column("assessment_status", sa.String(), nullable=False, server_default="unassessed"),
        sa.Column("confidence", sa.String(), nullable=False),
        sa.Column("superseded_by", sa.String(), nullable=True),
        sa.Column("retraction_reason", sa.Text(), nullable=True),
        sa.Column("payload_json", sa.Text(), nullable=False),
        sa.Column("search_text", sa.Text(), nullable=False, server_default=""),
        sa.ForeignKeyConstraint(["commit_id"], ["commits.commit_id"]),
        sa.PrimaryKeyConstraint("object_id", "revision"),
    )

    op.create_table(
        "canonical_links",
        sa.Column("owner_id", sa.String(), nullable=False),
        sa.Column("owner_revision", sa.Integer(), nullable=False),
        sa.Column("target_id", sa.String(), nullable=False),
        sa.Column("target_revision", sa.Integer(), nullable=False),
        sa.Column("relation", sa.String(), nullable=False),
        sa.Column("rationale", sa.Text(), nullable=False),
        sa.Column("qa_record_id", sa.String(), nullable=True),
        sa.ForeignKeyConstraint(
            ["owner_id", "owner_revision"],
            ["canonical_revisions.object_id", "canonical_revisions.revision"],
        ),
        sa.ForeignKeyConstraint(
            ["target_id", "target_revision"],
            ["canonical_revisions.object_id", "canonical_revisions.revision"],
        ),
        sa.PrimaryKeyConstraint(
            "owner_id", "owner_revision", "target_id", "target_revision", "relation"
        ),
    )

    op.create_table(
        "budget_ledger",
        sa.Column("reservation_id", sa.String(), nullable=False),
        sa.Column("run_id", sa.String(), nullable=False),
        sa.Column("attempt_key", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("reserved", sa.String(), nullable=False),
        sa.Column("actual", sa.String(), nullable=False),
        sa.Column("unit", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.ForeignKeyConstraint(["run_id"], ["runs.run_id"]),
        sa.PrimaryKeyConstraint("reservation_id"),
        sa.UniqueConstraint("attempt_key"),
    )

    op.create_table(
        "report_builds",
        sa.Column("build_id", sa.String(), nullable=False),
        sa.Column("run_id", sa.String(), nullable=True),
        sa.Column("topic_id", sa.String(), nullable=False),
        sa.Column("window", sa.String(), nullable=False),
        sa.Column("state_version", sa.Integer(), nullable=False),
        sa.Column("input_hash", sa.String(), nullable=False),
        sa.Column("template_version", sa.String(), nullable=False),
        sa.Column("artifact_hash", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.PrimaryKeyConstraint("build_id"),
    )


def downgrade() -> None:
    op.drop_table("report_builds")
    op.drop_table("budget_ledger")
    op.drop_table("canonical_links")
    op.drop_table("canonical_revisions")
    op.drop_table("commits")
    op.drop_table("commit_outcomes")
    op.drop_table("proposals")
    op.drop_table("contracts")
    op.drop_table("run_records")
    op.drop_table("runs")
    op.drop_table("observations")
    op.drop_table("source_snapshots")
    op.drop_table("sources")
    op.drop_table("artifacts")
    op.drop_table("policy_versions")
    op.drop_table("workspace_meta")
