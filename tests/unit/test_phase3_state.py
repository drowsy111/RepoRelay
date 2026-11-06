from __future__ import annotations

import pytest

from reporelay.domain import InvalidTransition, TicketState, require_transition


@pytest.mark.parametrize(
    ("current", "target"),
    [
        ("shadow_completed", TicketState.PUBLISHING),
        ("publishing", TicketState.AWAITING_REVIEW),
        ("publishing", TicketState.BLOCKED),
        ("publishing", TicketState.FAILED),
        ("publishing", TicketState.CANCELLED),
        ("awaiting_review", TicketState.COMPLETED),
        ("awaiting_review", TicketState.CLOSED_UNMERGED),
    ],
)
def test_valid_phase_three_transitions(current: str, target: TicketState) -> None:
    require_transition(current, target)


@pytest.mark.parametrize(
    ("current", "target"),
    [
        ("shadow_completed", TicketState.COMPLETED),
        ("shadow_completed", TicketState.QUEUED),
        ("publishing", TicketState.SHADOW_COMPLETED),
        ("awaiting_review", TicketState.PUBLISHING),
        ("completed", TicketState.PUBLISHING),
        ("closed_unmerged", TicketState.COMPLETED),
    ],
)
def test_invalid_phase_three_transitions(current: str, target: TicketState) -> None:
    with pytest.raises(InvalidTransition):
        require_transition(current, target)
