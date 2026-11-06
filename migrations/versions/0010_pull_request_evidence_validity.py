"""track pull request head changes and evidence validity

Revision ID: 0010_pr_evidence_validity
Revises: 0009_phase3_ticket_states
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0010_pr_evidence_validity"
down_revision: str | None = "0009_phase3_ticket_states"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "subscription",
        sa.Column(
            "evidence_valid",
            sa.Boolean(),
            nullable=False,
            server_default=sa.true(),
        ),
    )


def downgrade() -> None:
    invalid = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT EXISTS (SELECT 1 FROM subscription "
                "WHERE evidence_valid IS FALSE)"
            )
        )
        .scalar_one()
    )
    if invalid:
        raise RuntimeError("refusing to downgrade while invalidated evidence exists")
    op.drop_column("subscription", "evidence_valid")
