"""phase three delivery operations and pull request subscriptions

Revision ID: 0008_phase3_delivery
Revises: 0007_evidence_status_width
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0008_phase3_delivery"
down_revision: str | None = "0007_evidence_status_width"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "evidence",
        sa.Column("candidate_patch", postgresql.JSONB()),
    )
    op.add_column(
        "operation",
        sa.Column(
            "sequence",
            sa.Integer(),
            nullable=False,
            server_default="1",
        ),
    )
    op.add_column("operation", sa.Column("external_id", sa.String(length=128)))
    op.add_column("operation", sa.Column("input_digest", sa.String(length=64)))
    op.add_column("operation", sa.Column("result", postgresql.JSONB()))
    op.add_column(
        "operation",
        sa.Column("verified_at", sa.DateTime(timezone=True)),
    )
    op.add_column(
        "operation",
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_index(
        "uq_operation_expected",
        "operation",
        ["ticket_id", "kind", "sequence"],
        unique=True,
        postgresql_where=sa.text("NOT simulation"),
    )
    op.create_table(
        "subscription",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "ticket_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("ticket.id"),
            nullable=False,
        ),
        sa.Column("repository_id", sa.BigInteger(), nullable=False),
        sa.Column("issue_number", sa.BigInteger(), nullable=False),
        sa.Column("pr_number", sa.BigInteger(), nullable=False),
        sa.Column("branch", sa.String(length=255), nullable=False),
        sa.Column("base_sha", sa.String(length=64)),
        sa.Column("head_sha", sa.String(length=64)),
        sa.Column(
            "state",
            sa.String(length=24),
            nullable=False,
            server_default="open",
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint("repository_id", "pr_number", name="uq_subscription_pr"),
        sa.CheckConstraint(
            "state IN ('open', 'closed', 'merged')",
            name="ck_subscription_state",
        ),
    )
    op.create_index("ix_subscription_ticket", "subscription", ["ticket_id"])


def downgrade() -> None:
    has_phase3_data = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT EXISTS (SELECT 1 FROM subscription) "
                "OR EXISTS (SELECT 1 FROM operation WHERE NOT simulation "
                "AND (status <> 'planned' OR external_id IS NOT NULL))"
            )
        )
        .scalar_one()
    )
    if has_phase3_data:
        raise RuntimeError("refusing to downgrade while phase-three records exist")

    op.drop_index("ix_subscription_ticket", table_name="subscription")
    op.drop_table("subscription")
    op.drop_index("uq_operation_expected", table_name="operation")
    for name in (
        "created_at",
        "verified_at",
        "result",
        "input_digest",
        "external_id",
        "sequence",
    ):
        op.drop_column("operation", name)
    op.drop_column("evidence", "candidate_patch")
