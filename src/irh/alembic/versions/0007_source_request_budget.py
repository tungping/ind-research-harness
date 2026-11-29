"""Add durable per-source request budgets and reservation leases."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007_source_request_budget"
down_revision: str | None = "0006_recovery_incident_outbox"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _has_column(bind: sa.Connection, table_name: str, column_name: str) -> bool:
    return column_name in {
        str(row[1])
        for row in bind.execute(sa.text(f'PRAGMA table_info("{table_name}")')).fetchall()
    }


def _has_table(bind: sa.Connection, table_name: str) -> bool:
    return bool(
        bind.execute(
            sa.text("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = :table_name"),
            {"table_name": table_name},
        ).fetchone()
    )


def upgrade() -> None:
    bind = op.get_bind()
    additions = (
        ("max_concurrent_requests", sa.Integer(), "1"),
        ("minimum_request_interval_seconds", sa.Float(), "0"),
        ("daily_request_limit", sa.Integer(), "100"),
    )
    for name, column_type, default in additions:
        if not _has_column(bind, "source_definitions", name):
            op.add_column(
                "source_definitions",
                sa.Column(name, column_type, nullable=False, server_default=default),
            )

    if not _has_table(bind, "source_request_budgets"):
        op.create_table(
            "source_request_budgets",
            sa.Column(
                "source_id",
                sa.String(),
                sa.ForeignKey("source_definitions.source_id"),
                primary_key=True,
            ),
            sa.Column("budget_day", sa.String(), nullable=False),
            sa.Column("request_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("active_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("next_eligible_at", sa.String(), nullable=True),
            sa.Column("updated_at", sa.String(), nullable=False),
            sa.CheckConstraint("request_count >= 0", name="ck_source_budget_request_nonnegative"),
            sa.CheckConstraint("active_count >= 0", name="ck_source_budget_active_nonnegative"),
        )
        op.create_index(
            "ix_source_request_budgets_day",
            "source_request_budgets",
            ["budget_day"],
        )

    if not _has_table(bind, "source_request_leases"):
        op.create_table(
            "source_request_leases",
            sa.Column("reservation_id", sa.String(), primary_key=True),
            sa.Column(
                "source_id",
                sa.String(),
                sa.ForeignKey("source_definitions.source_id"),
                nullable=False,
            ),
            sa.Column("budget_day", sa.String(), nullable=False),
            sa.Column("acquired_at", sa.String(), nullable=False),
            sa.Column("lease_until", sa.String(), nullable=False),
            sa.Column("state", sa.String(), nullable=False, server_default="active"),
            sa.Column("released_at", sa.String(), nullable=True),
            sa.CheckConstraint(
                "state IN ('active', 'released', 'expired')",
                name="ck_source_request_lease_state_valid",
            ),
            sa.CheckConstraint(
                "julianday(lease_until) >= julianday(acquired_at)",
                name="ck_source_request_lease_time_order",
            ),
        )
        op.create_index(
            "ix_source_request_leases_active",
            "source_request_leases",
            ["source_id", "state", "lease_until"],
        )


def downgrade() -> None:
    bind = op.get_bind()
    for table_name in ("source_request_leases", "source_request_budgets"):
        if _has_table(bind, table_name) and int(
            bind.execute(sa.text(f'SELECT COUNT(*) FROM "{table_name}"')).scalar_one()
        ):
            raise RuntimeError(
                "Refusing lossy downgrade of source request budget state; "
                f"table '{table_name}' is not empty"
            )
    if _has_table(bind, "source_request_leases"):
        op.drop_index("ix_source_request_leases_active", table_name="source_request_leases")
        op.drop_table("source_request_leases")
    if _has_table(bind, "source_request_budgets"):
        op.drop_index("ix_source_request_budgets_day", table_name="source_request_budgets")
        op.drop_table("source_request_budgets")
    for name in (
        "daily_request_limit",
        "minimum_request_interval_seconds",
        "max_concurrent_requests",
    ):
        if _has_column(bind, "source_definitions", name):
            op.drop_column("source_definitions", name)
