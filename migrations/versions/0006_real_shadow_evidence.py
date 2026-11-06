"""record real shadow execution evidence and candidate actions

Revision ID: 0006_real_shadow_evidence
Revises: 0005_phase2_routing
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0006_real_shadow_evidence"
down_revision: str | None = "0005_phase2_routing"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_EVIDENCE_STATUS = (
    "(status = 'not_run' AND exit_code IS NULL) "
    "OR (status IN ('passed', 'failed', 'failed_as_expected') "
    "AND exit_code IS NOT NULL) "
    "OR (status IN ('error', 'timeout', 'cancelled', 'skipped'))"
)
_OPERATION_STATUS = (
    "status IN ('planned', 'prepared', 'in_flight', 'confirmed', 'unknown', 'failed')"
)


def upgrade() -> None:
    op.add_column("ticket", sa.Column("base_sha", sa.String(length=64)))
    op.add_column("ticket", sa.Column("result", sa.String(length=64)))

    op.drop_constraint("ck_evidence_not_fabricated", "evidence", type_="check")
    for name, column in (
        ("base_sha", sa.Column("base_sha", sa.String(length=64))),
        (
            "candidate_tree_digest",
            sa.Column("candidate_tree_digest", sa.String(length=64)),
        ),
        ("command", sa.Column("command", postgresql.JSONB())),
        ("started_at", sa.Column("started_at", sa.DateTime(timezone=True))),
        ("finished_at", sa.Column("finished_at", sa.DateTime(timezone=True))),
        ("log_sha256", sa.Column("log_sha256", sa.String(length=64))),
        ("log_size", sa.Column("log_size", sa.Integer())),
        ("resource_usage", sa.Column("resource_usage", postgresql.JSONB())),
        ("detail", sa.Column("detail", postgresql.JSONB())),
    ):
        op.add_column("evidence", column)
    op.create_check_constraint("ck_evidence_status", "evidence", _EVIDENCE_STATUS)

    op.drop_constraint("ck_operation_simulated", "operation", type_="check")
    op.create_check_constraint("ck_operation_status", "operation", _OPERATION_STATUS)


def downgrade() -> None:
    has_real_records = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT EXISTS ("
                "SELECT 1 FROM evidence WHERE status <> 'not_run' "
                "OR exit_code IS NOT NULL OR base_sha IS NOT NULL "
                "OR candidate_tree_digest IS NOT NULL"
                ") OR EXISTS (SELECT 1 FROM operation WHERE NOT simulation)"
            )
        )
        .scalar_one()
    )
    if has_real_records:
        raise RuntimeError("refusing to downgrade while real execution records exist")

    op.drop_constraint("ck_operation_status", "operation", type_="check")
    op.create_check_constraint(
        "ck_operation_simulated", "operation", "status = 'planned' AND simulation"
    )
    op.drop_constraint("ck_evidence_status", "evidence", type_="check")
    for name in (
        "detail",
        "resource_usage",
        "log_size",
        "log_sha256",
        "finished_at",
        "started_at",
        "command",
        "candidate_tree_digest",
        "base_sha",
    ):
        op.drop_column("evidence", name)
    op.create_check_constraint(
        "ck_evidence_not_fabricated",
        "evidence",
        "status = 'not_run' AND exit_code IS NULL",
    )
    op.drop_column("ticket", "result")
    op.drop_column("ticket", "base_sha")
