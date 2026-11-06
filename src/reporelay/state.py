from reporelay.domain import TicketState, require_transition
from reporelay.models import Ticket


def transition_ticket(ticket: Ticket, target: TicketState, reason: str | None) -> None:
    require_transition(ticket.state, target)
    ticket.state = target.value
    ticket.reason_code = reason
    ticket.version += 1
