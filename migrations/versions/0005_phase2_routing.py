"""isolate profiles and persist read-only authorization claims

Revision ID: 0005_phase2_routing
Revises: 0004_permission_source
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0005_phase2_routing"
down_revision: str | None = "0004_permission_source"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_PROFILE = "execution_profile IN ('phase1_simulation', 'phase2_real_shadow')"


def upgrade() -> None:
    for table in ("event_inbox", "event_fingerprint", "issue_guard", "ticket"):
        op.add_column(
            table,
            sa.Column(
                "execution_profile",
                sa.String(length=32),
                nullable=False,
                server_default="phase1_simulation",
            ),
        )
    op.add_column(
        "ticket",
        sa.Column(
            "source_id",
            sa.String(length=64),
            nullable=False,
            server_default="local-github",
        ),
    )
    op.execute(
        "UPDATE ticket SET source_id = event_inbox.source_id "
        "FROM mandate JOIN event_inbox ON mandate.event_id = event_inbox.id "
        "WHERE mandate.ticket_id = ticket.id"
    )
    op.create_check_constraint("ck_event_profile", "event_inbox", _PROFILE)
    op.create_check_constraint(
        "ck_event_fingerprint_profile", "event_fingerprint", _PROFILE
    )
    op.create_check_constraint("ck_guard_profile", "issue_guard", _PROFILE)
    op.create_check_constraint("ck_ticket_profile", "ticket", _PROFILE)

    op.drop_constraint("uq_event_delivery", "event_inbox", type_="unique")
    op.create_unique_constraint(
        "uq_event_delivery",
        "event_inbox",
        ["execution_profile", "source_id", "delivery_id"],
    )
    op.drop_constraint("event_fingerprint_pkey", "event_fingerprint", type_="primary")
    op.create_primary_key(
        "event_fingerprint_pkey",
        "event_fingerprint",
        ["execution_profile", "source_id", "body_sha256"],
    )
    op.drop_constraint("fk_ticket_guard", "ticket", type_="foreignkey")
    op.drop_constraint("issue_guard_pkey", "issue_guard", type_="primary")
    op.create_primary_key(
        "issue_guard_pkey",
        "issue_guard",
        ["execution_profile", "repository_id", "issue_number"],
    )
    op.create_foreign_key(
        "fk_ticket_guard",
        "ticket",
        "issue_guard",
        ["execution_profile", "repository_id", "issue_number"],
        ["execution_profile", "repository_id", "issue_number"],
    )
    op.drop_constraint("uq_ticket_generation", "ticket", type_="unique")
    op.create_unique_constraint(
        "uq_ticket_generation",
        "ticket",
        ["execution_profile", "repository_id", "issue_number", "generation"],
    )
    op.drop_index("uq_ticket_active_issue", table_name="ticket")
    op.create_index(
        "uq_ticket_active_issue",
        "ticket",
        ["execution_profile", "repository_id", "issue_number"],
        unique=True,
        postgresql_where=sa.text("state IN ('queued', 'running', 'blocked')"),
    )

    op.add_column(
        "event_inbox",
        sa.Column("route_attempts", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "event_inbox",
        sa.Column("route_version", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column("event_inbox", sa.Column("route_token", sa.Uuid(), nullable=True))
    op.add_column(
        "event_inbox", sa.Column("route_expires_at", sa.DateTime(timezone=True))
    )
    op.add_column(
        "event_inbox",
        sa.Column(
            "route_available_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.add_column("event_inbox", sa.Column("route_last_error", sa.String(length=64)))
    op.drop_constraint("ck_event_state", "event_inbox", type_="check")
    op.create_check_constraint(
        "ck_event_state",
        "event_inbox",
        "state IN ('pending', 'routing', 'processed', 'replay', 'blocked')",
    )
    op.create_check_constraint(
        "ck_event_route_counters",
        "event_inbox",
        "route_attempts >= 0 AND route_version >= 0",
    )
    op.create_check_constraint(
        "ck_event_route_lease",
        "event_inbox",
        "(state = 'routing' AND route_token IS NOT NULL AND route_expires_at IS NOT NULL) "
        "OR (state <> 'routing' AND route_token IS NULL AND route_expires_at IS NULL)",
    )
    op.create_index(
        "ix_event_route_queue",
        "event_inbox",
        ["execution_profile", "state", "route_available_at", "received_at"],
    )
    op.drop_constraint("ck_decision_permission_source", "decision", type_="check")
    op.create_check_constraint(
        "ck_decision_permission_source",
        "decision",
        "permission_source IN ('fake', 'github', 'not_checked', 'unknown')",
    )
    op.create_table(
        "event_management_request",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("event_id", sa.Uuid(), nullable=False),
        sa.Column("operator_id", sa.String(length=64), nullable=False),
        sa.Column("key_hash", sa.String(length=64), nullable=False),
        sa.Column("payload_hash", sa.String(length=64), nullable=False),
        sa.Column("status_code", sa.Integer(), nullable=False),
        sa.Column("response", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.ForeignKeyConstraint(["event_id"], ["event_inbox.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "event_id", "operator_id", "key_hash", name="uq_event_management_key"
        ),
    )


def downgrade() -> None:
    has_phase2_data = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT EXISTS (SELECT 1 FROM event_inbox WHERE execution_profile = 'phase2_real_shadow') "
                "OR EXISTS (SELECT 1 FROM event_fingerprint WHERE execution_profile = 'phase2_real_shadow') "
                "OR EXISTS (SELECT 1 FROM issue_guard WHERE execution_profile = 'phase2_real_shadow') "
                "OR EXISTS (SELECT 1 FROM ticket WHERE execution_profile = 'phase2_real_shadow') "
                "OR EXISTS (SELECT 1 FROM decision WHERE permission_source = 'github') "
                "OR EXISTS (SELECT 1 FROM event_management_request)"
            )
        )
        .scalar_one()
    )
    if has_phase2_data:
        raise RuntimeError("refusing to downgrade while phase-two records exist")

    op.drop_table("event_management_request")
    op.drop_constraint("ck_decision_permission_source", "decision", type_="check")
    op.create_check_constraint(
        "ck_decision_permission_source",
        "decision",
        "permission_source IN ('fake', 'not_checked', 'unknown')",
    )
    op.drop_index("ix_event_route_queue", table_name="event_inbox")
    for name in ("ck_event_route_lease", "ck_event_route_counters", "ck_event_state"):
        op.drop_constraint(name, "event_inbox", type_="check")
    op.create_check_constraint(
        "ck_event_state", "event_inbox", "state IN ('pending', 'processed', 'replay')"
    )
    for column in (
        "route_last_error",
        "route_available_at",
        "route_expires_at",
        "route_token",
        "route_version",
        "route_attempts",
    ):
        op.drop_column("event_inbox", column)

    op.drop_index("uq_ticket_active_issue", table_name="ticket")
    op.create_index(
        "uq_ticket_active_issue",
        "ticket",
        ["repository_id", "issue_number"],
        unique=True,
        postgresql_where=sa.text("state IN ('queued', 'running', 'blocked')"),
    )
    op.drop_constraint("uq_ticket_generation", "ticket", type_="unique")
    op.create_unique_constraint(
        "uq_ticket_generation",
        "ticket",
        ["repository_id", "issue_number", "generation"],
    )
    op.drop_constraint("fk_ticket_guard", "ticket", type_="foreignkey")
    op.drop_constraint("issue_guard_pkey", "issue_guard", type_="primary")
    op.create_primary_key(
        "issue_guard_pkey", "issue_guard", ["repository_id", "issue_number"]
    )
    op.create_foreign_key(
        "fk_ticket_guard",
        "ticket",
        "issue_guard",
        ["repository_id", "issue_number"],
        ["repository_id", "issue_number"],
    )
    op.drop_constraint("event_fingerprint_pkey", "event_fingerprint", type_="primary")
    op.create_primary_key(
        "event_fingerprint_pkey", "event_fingerprint", ["source_id", "body_sha256"]
    )
    op.drop_constraint("uq_event_delivery", "event_inbox", type_="unique")
    op.create_unique_constraint(
        "uq_event_delivery", "event_inbox", ["source_id", "delivery_id"]
    )
    for table, constraint in (
        ("ticket", "ck_ticket_profile"),
        ("issue_guard", "ck_guard_profile"),
        ("event_fingerprint", "ck_event_fingerprint_profile"),
        ("event_inbox", "ck_event_profile"),
    ):
        op.drop_constraint(constraint, table, type_="check")
        op.drop_column(table, "execution_profile")
    op.drop_column("ticket", "source_id")
