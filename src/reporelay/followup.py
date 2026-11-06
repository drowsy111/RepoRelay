"""Associate GitHub pull-request follow-up events with published tickets."""

from __future__ import annotations

import re
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from reporelay.config import PHASE2_PROFILE, Settings
from reporelay.domain import (
    PHASE2_POLICY_VERSION,
    NormalizedEvent,
    TicketState,
)
from reporelay.models import (
    AuditRecord,
    DecisionRecord,
    EventInbox,
    Subscription,
    Ticket,
)
from reporelay.state import transition_ticket

FOLLOW_UP_EVENTS = frozenset(
    {
        "pull_request",
        "pull_request_review",
        "pull_request_review_comment",
        "check_run",
        "issue_comment",
    }
)
_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_BLOCKING = frozenset(
    {
        "UNKNOWN_PULL_REQUEST",
        "INVALID_PULL_REQUEST",
        "INVALID_REPOSITORY",
        "INVALID_HEAD_SHA",
    }
)


def process_followup_once(engine: Engine, settings: Settings) -> bool:
    if settings.execution_profile != PHASE2_PROFILE:
        return False
    with Session(engine) as session, session.begin():
        event = session.execute(
            select(EventInbox)
            .where(
                EventInbox.execution_profile == PHASE2_PROFILE,
                EventInbox.source_id == settings.source_id,
                EventInbox.state == "pending",
                EventInbox.event_type.in_(FOLLOW_UP_EVENTS),
            )
            .order_by(EventInbox.received_at, EventInbox.id)
            .with_for_update(skip_locked=True)
            .limit(1)
        ).scalar_one_or_none()
        if event is None:
            return False
        normalized = NormalizedEvent.from_snapshot(event.payload)
        reason, ticket_id = _apply_followup(session, normalized)
        blocked = reason in _BLOCKING
        event.state = "blocked" if blocked else "processed"
        event.route_last_error = reason if blocked else None
        event.route_version += 1
        event.route_token = None
        event.route_expires_at = None
        session.add(
            DecisionRecord(
                event_id=event.id,
                policy_version=PHASE2_POLICY_VERSION,
                permission_source="not_checked",
                outcome="blocked" if blocked else "accepted",
                reason_code=reason,
            )
        )
        session.add(
            AuditRecord(
                event_id=event.id,
                ticket_id=ticket_id,
                action="followup_event",
                actor="router",
                reason_code=reason,
            )
        )
        return True


def _apply_followup(
    session: Session, event: NormalizedEvent
) -> tuple[str, UUID | None]:
    if event.repository_id is None:
        return "INVALID_REPOSITORY", None
    if event.pull_request_number is None:
        return "INVALID_PULL_REQUEST", None
    subscription = session.execute(
        select(Subscription)
        .where(
            Subscription.repository_id == event.repository_id,
            Subscription.pr_number == event.pull_request_number,
        )
        .with_for_update()
    ).scalar_one_or_none()
    if subscription is None:
        return "UNKNOWN_PULL_REQUEST", None
    ticket = session.get(Ticket, subscription.ticket_id)
    if ticket is None:
        return "UNKNOWN_PULL_REQUEST", None
    if event.event_type == "pull_request":
        return _apply_pull_request(session, event, subscription, ticket)
    if event.event_type == "pull_request_review":
        return "PR_REVIEW_RECORDED", ticket.id
    if event.event_type == "pull_request_review_comment":
        return "PR_REVIEW_COMMENT_RECORDED", ticket.id
    if event.event_type == "check_run":
        return "CHECK_RUN_RECORDED", ticket.id
    if event.event_type == "issue_comment":
        return "PR_COMMENT_RECORDED", ticket.id
    return "UNSUPPORTED_FOLLOWUP", ticket.id


def _apply_pull_request(
    session: Session,
    event: NormalizedEvent,
    subscription: Subscription,
    ticket: Ticket,
) -> tuple[str, UUID | None]:
    head_changed = False
    head = event.pull_request_head_sha
    if head is not None:
        if not _SHA.fullmatch(head):
            return "INVALID_HEAD_SHA", ticket.id
        if head != subscription.head_sha:
            subscription.head_sha = head
            subscription.evidence_valid = False
            head_changed = True
    merged = event.pull_request_merged is True
    state = event.pull_request_state
    if merged:
        subscription.state = "merged"
        reason = "PULL_REQUEST_MERGED"
        if ticket.state == TicketState.AWAITING_REVIEW.value:
            ticket.result = "pull_request_merged"
            transition_ticket(ticket, TicketState.COMPLETED, reason)
        else:
            reason = "FOLLOW_UP_STATE_MISMATCH"
    elif state == "closed":
        subscription.state = "closed"
        reason = "PULL_REQUEST_CLOSED_UNMERGED"
        if ticket.state == TicketState.AWAITING_REVIEW.value:
            ticket.result = "pull_request_closed_unmerged"
            transition_ticket(ticket, TicketState.CLOSED_UNMERGED, reason)
        else:
            reason = "FOLLOW_UP_STATE_MISMATCH"
    else:
        if state in {"open", "closed"}:
            subscription.state = state
        reason = "PULL_REQUEST_HEAD_CHANGED" if head_changed else "PULL_REQUEST_UPDATED"
    return reason, ticket.id
