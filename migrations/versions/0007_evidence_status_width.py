"""widen evidence status for real execution outcomes

Revision ID: 0007_evidence_status_width
Revises: 0006_real_shadow_evidence
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007_evidence_status_width"
down_revision: str | None = "0006_real_shadow_evidence"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.alter_column(
        "evidence",
        "status",
        existing_type=sa.String(length=16),
        type_=sa.String(length=32),
        existing_nullable=False,
    )


def downgrade() -> None:
    long_status = (
        op.get_bind()
        .execute(
            sa.text("SELECT EXISTS (SELECT 1 FROM evidence WHERE length(status) > 16)")
        )
        .scalar_one()
    )
    if long_status:
        raise RuntimeError("refusing to downgrade while long evidence statuses exist")
    op.alter_column(
        "evidence",
        "status",
        existing_type=sa.String(length=32),
        type_=sa.String(length=16),
        existing_nullable=False,
    )
