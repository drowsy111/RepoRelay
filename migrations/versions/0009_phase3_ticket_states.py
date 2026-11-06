"""allow phase three ticket states and active delivery tickets

Revision ID: 0009_phase3_ticket_states
Revises: 0008_phase3_delivery
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009_phase3_ticket_states"
down_revision: str | None = "0008_phase3_delivery"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_STATES = (
    "state IN ('queued', 'running', 'blocked', 'failed', 'cancelled', "
    "'shadow_completed', 'publishing', 'awaiting_review', 'completed', "
    "'closed_unmerged')"
)
_OLD_STATES = (
    "state IN ('queued', 'running', 'blocked', 'failed', 'cancelled', "
    "'shadow_completed')"
)
_ACTIVE = "state IN ('queued', 'running', 'blocked', 'publishing', 'awaiting_review')"


def upgrade() -> None:
    op.drop_constraint("ck_ticket_state", "ticket", type_="check")
    op.create_check_constraint("ck_ticket_state", "ticket", _STATES)
    op.drop_index("uq_ticket_active_issue", table_name="ticket")
    op.create_index(
        "uq_ticket_active_issue",
        "ticket",
        ["execution_profile", "repository_id", "issue_number"],
        unique=True,
        postgresql_where=sa.text(_ACTIVE),
    )


def downgrade() -> None:
    has_phase3_state = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT EXISTS (SELECT 1 FROM ticket WHERE state IN "
                "('publishing', 'awaiting_review', 'completed', "
                "'closed_unmerged'))"
            )
        )
        .scalar_one()
    )
    if has_phase3_state:
        raise RuntimeError("refusing to downgrade while phase-three tickets exist")
    op.drop_index("uq_ticket_active_issue", table_name="ticket")
    op.create_index(
        "uq_ticket_active_issue",
        "ticket",
        ["execution_profile", "repository_id", "issue_number"],
        unique=True,
        postgresql_where=sa.text("state IN ('queued', 'running', 'blocked')"),
    )
    op.drop_constraint("ck_ticket_state", "ticket", type_="check")
    op.create_check_constraint("ck_ticket_state", "ticket", _OLD_STATES)
