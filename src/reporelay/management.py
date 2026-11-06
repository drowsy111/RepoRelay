from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from uuid import UUID, uuid4

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from reporelay.adapters import PermissionProvider
from reporelay.config import PHASE2_PROFILE, Settings
from reporelay.domain import NormalizedEvent, TicketState
from reporelay.github_readonly import RATE_LIMIT_REASONS
from reporelay.models import (
    Assignment,
    AuditRecord,
    EventInbox,
    EventManagementRequest,
    IssueGuard,
    ManagementRequest,
    Mandate,
    Ticket,
)
from reporelay.policy import evaluate
from reporelay.router import permission_provider
from reporelay.state import transition_ticket

Action = Literal["cancel", "retry"]
OPERATOR_ID = "local-operator"
ACTIVE_STATES = (TicketState.QUEUED, TicketState.RUNNING, TicketState.BLOCKED)


@dataclass(frozen=True)
class ManagementResult:
    status_code: int
    body: dict[str, Any]


def _request_hashes(idempotency_key: str, expected_version: int) -> tuple[str, str]:
    if not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", idempotency_key):
        raise ValueError("invalid idempotency key")
    if expected_version < 0:
        raise ValueError("invalid expected version")
    return (
        hashlib.sha256(idempotency_key.encode()).hexdigest(),
        hashlib.sha256(str(expected_version).encode()).hexdigest(),
    )


def manage_ticket(
    engine: Engine,
    settings: Settings,
    ticket_id: UUID,
    action: Action,
    idempotency_key: str,
    expected_version: int,
    permissions: PermissionProvider | None = None,
) -> ManagementResult:
    if action not in {"cancel", "retry"}:
        raise ValueError("invalid management action")
    key_hash, payload_hash = _request_hashes(idempotency_key, expected_version)
    with Session(engine) as session, session.begin():
        identity = session.execute(
            select(Ticket.repository_id, Ticket.issue_number).where(
                Ticket.id == ticket_id,
                Ticket.execution_profile == settings.execution_profile,
                Ticket.source_id == settings.source_id,
            )
        ).one_or_none()
        if identity is None:
            return ManagementResult(404, {"detail": "ticket not found"})
        session.execute(
            select(IssueGuard)
            .where(
                IssueGuard.execution_profile == settings.execution_profile,
                IssueGuard.repository_id == identity.repository_id,
                IssueGuard.issue_number == identity.issue_number,
            )
            .with_for_update()
        ).scalar_one()
        active_assignment = session.execute(
            select(Assignment)
            .where(
                Assignment.ticket_id == ticket_id,
                Assignment.state.in_(["queued", "running"]),
            )
            .with_for_update()
        ).scalar_one_or_none()
        ticket = session.execute(
            select(Ticket).where(Ticket.id == ticket_id).with_for_update()
        ).scalar_one()

        request_id = uuid4()
        inserted = session.execute(
            insert(ManagementRequest)
            .values(
                id=request_id,
                ticket_id=ticket_id,
                operator_id=OPERATOR_ID,
                action=action,
                key_hash=key_hash,
                payload_hash=payload_hash,
                status_code=0,
                response={},
            )
            .on_conflict_do_nothing(
                index_elements=["operator_id", "ticket_id", "action", "key_hash"]
            )
            .returning(ManagementRequest.id)
        ).scalar_one_or_none()
        if inserted is None:
            previous = session.execute(
                select(ManagementRequest).where(
                    ManagementRequest.ticket_id == ticket_id,
                    ManagementRequest.operator_id == OPERATOR_ID,
                    ManagementRequest.action == action,
                    ManagementRequest.key_hash == key_hash,
                )
            ).scalar_one()
            if previous.payload_hash != payload_hash:
                session.add(
                    AuditRecord(
                        ticket_id=ticket_id,
                        action="management_idempotency_conflict",
                        actor=OPERATOR_ID,
                        reason_code="IDEMPOTENCY_KEY_CONFLICT",
                    )
                )
                return ManagementResult(409, {"detail": "idempotency key conflict"})
            if previous.status_code == 0:
                raise RuntimeError("incomplete persisted management request")
            return ManagementResult(previous.status_code, previous.response)

        if ticket.version != expected_version:
            result = ManagementResult(
                409,
                {
                    "detail": "ticket version conflict",
                    "state": ticket.state,
                    "version": ticket.version,
                },
            )
            reason = "VERSION_CONFLICT"
        elif action == "cancel":
            result, reason = _cancel(ticket, active_assignment)
        elif settings.execution_profile == PHASE2_PROFILE:
            result, reason = _retry_real(session, ticket, settings)
        else:
            provider = (
                permissions
                if permissions is not None
                else permission_provider(settings)
            )
            result, reason = _retry(session, ticket, settings, provider)

        record = session.get_one(ManagementRequest, request_id)
        record.status_code = result.status_code
        record.response = result.body
        session.add(
            AuditRecord(
                ticket_id=ticket_id,
                action=action,
                actor=OPERATOR_ID,
                reason_code=reason,
            )
        )
        return result


def retry_event_authorization(
    engine: Engine,
    settings: Settings,
    event_id: UUID,
    idempotency_key: str,
    expected_version: int,
) -> ManagementResult:
    key_hash, payload_hash = _request_hashes(idempotency_key, expected_version)
    if settings.execution_profile != PHASE2_PROFILE:
        return ManagementResult(404, {"detail": "event not found"})
    with Session(engine) as session, session.begin():
        event = session.execute(
            select(EventInbox)
            .where(
                EventInbox.id == event_id,
                EventInbox.execution_profile == PHASE2_PROFILE,
                EventInbox.source_id == settings.source_id,
            )
            .with_for_update()
        ).scalar_one_or_none()
        if event is None:
            return ManagementResult(404, {"detail": "event not found"})
        request_id = uuid4()
        inserted = session.execute(
            insert(EventManagementRequest)
            .values(
                id=request_id,
                event_id=event_id,
                operator_id=OPERATOR_ID,
                key_hash=key_hash,
                payload_hash=payload_hash,
                status_code=0,
                response={},
            )
            .on_conflict_do_nothing(
                index_elements=["event_id", "operator_id", "key_hash"]
            )
            .returning(EventManagementRequest.id)
        ).scalar_one_or_none()
        if inserted is None:
            previous = session.execute(
                select(EventManagementRequest).where(
                    EventManagementRequest.event_id == event_id,
                    EventManagementRequest.operator_id == OPERATOR_ID,
                    EventManagementRequest.key_hash == key_hash,
                )
            ).scalar_one()
            if previous.payload_hash != payload_hash:
                session.add(
                    AuditRecord(
                        event_id=event_id,
                        action="management_idempotency_conflict",
                        actor=OPERATOR_ID,
                        reason_code="IDEMPOTENCY_KEY_CONFLICT",
                    )
                )
                return ManagementResult(409, {"detail": "idempotency key conflict"})
            if previous.status_code == 0:
                raise RuntimeError("incomplete persisted event management request")
            return ManagementResult(previous.status_code, previous.response)
        if event.route_version != expected_version:
            result = ManagementResult(
                409,
                {
                    "detail": "event version conflict",
                    "processing_state": event.state,
                    "route_version": event.route_version,
                },
            )
            reason = "VERSION_CONFLICT"
        elif event.state != "blocked":
            result = ManagementResult(409, {"detail": "authorization is not blocked"})
            reason = "INVALID_STATE"
        else:
            event.state = "pending"
            event.route_attempts = 0
            event.route_version += 1
            now: datetime = session.execute(select(func.clock_timestamp())).scalar_one()
            event.route_available_at = max(event.route_available_at, now)
            if event.route_last_error not in RATE_LIMIT_REASONS:
                event.route_last_error = None
            result = ManagementResult(
                200,
                {
                    "event_id": str(event.id),
                    "processing_state": event.state,
                    "route_version": event.route_version,
                    "route_available_at": event.route_available_at.isoformat(),
                },
            )
            reason = "AUTHORIZATION_RETRY_REQUESTED"
        record = session.get_one(EventManagementRequest, request_id)
        record.status_code = result.status_code
        record.response = result.body
        session.add(
            AuditRecord(
                event_id=event_id,
                action="retry_authorization",
                actor=OPERATOR_ID,
                reason_code=reason,
            )
        )
        return result


def _cancel(
    ticket: Ticket, active_assignment: Assignment | None
) -> tuple[ManagementResult, str]:
    if ticket.state not in ACTIVE_STATES:
        return ManagementResult(
            409, {"detail": "ticket cannot be cancelled"}
        ), "INVALID_STATE"
    if active_assignment is not None:
        active_assignment.state = "cancelled"
        active_assignment.reason_code = "OPERATOR_CANCELLED"
    transition_ticket(ticket, TicketState.CANCELLED, "OPERATOR_CANCELLED")
    return (
        ManagementResult(
            200,
            {
                "ticket_id": str(ticket.id),
                "state": ticket.state,
                "version": ticket.version,
            },
        ),
        "OPERATOR_CANCELLED",
    )


def _has_other_active_ticket(session: Session, ticket: Ticket) -> bool:
    other_active = session.execute(
        select(Ticket.id)
        .where(
            Ticket.execution_profile == ticket.execution_profile,
            Ticket.repository_id == ticket.repository_id,
            Ticket.issue_number == ticket.issue_number,
            Ticket.id != ticket.id,
            Ticket.state.in_(ACTIVE_STATES),
        )
        .limit(1)
    ).scalar_one_or_none()
    return other_active is not None


def _retry_real(
    session: Session,
    ticket: Ticket,
    settings: Settings,
) -> tuple[ManagementResult, str]:
    if settings.model_backend == "disabled" or settings.execution_policy is None:
        return ManagementResult(
            409, {"detail": "real shadow execution is not configured"}
        ), "REAL_EXECUTION_NOT_CONFIGURED"
    if ticket.state not in {TicketState.BLOCKED, TicketState.FAILED}:
        return ManagementResult(
            409, {"detail": "ticket cannot be retried"}
        ), "INVALID_STATE"
    if _has_other_active_ticket(session, ticket):
        return ManagementResult(
            409, {"detail": "another active ticket exists"}
        ), "ACTIVE_TICKET"
    now: datetime = session.execute(select(func.clock_timestamp())).scalar_one()
    transition_ticket(ticket, TicketState.QUEUED, "OPERATOR_RETRY")
    ticket.run_number += 1
    session.add(
        Assignment(
            ticket_id=ticket.id,
            run_number=ticket.run_number,
            attempt_number=1,
            state="queued",
            lease_token=0,
            available_at=now,
        )
    )
    return (
        ManagementResult(
            200,
            {
                "ticket_id": str(ticket.id),
                "state": ticket.state,
                "version": ticket.version,
                "run_number": ticket.run_number,
            },
        ),
        "RETRY_AUTHORIZED",
    )


def _retry(
    session: Session,
    ticket: Ticket,
    settings: Settings,
    permissions: PermissionProvider,
) -> tuple[ManagementResult, str]:
    if ticket.state not in {TicketState.BLOCKED, TicketState.FAILED}:
        return ManagementResult(
            409, {"detail": "ticket cannot be retried"}
        ), "INVALID_STATE"
    if _has_other_active_ticket(session, ticket):
        return ManagementResult(
            409, {"detail": "another active ticket exists"}
        ), "ACTIVE_TICKET"
    mandate = session.get_one(Mandate, ticket.id)
    decision = evaluate(
        NormalizedEvent.from_snapshot(mandate.snapshot), settings, permissions
    )
    if decision.outcome != "accepted":
        return (
            ManagementResult(
                403, {"detail": "current simulated policy does not allow retry"}
            ),
            "RETRY_POLICY_DENIED",
        )
    transition_ticket(ticket, TicketState.QUEUED, "OPERATOR_RETRY")
    ticket.run_number += 1
    session.add(
        Assignment(
            ticket_id=ticket.id,
            run_number=ticket.run_number,
            attempt_number=1,
            state="queued",
            lease_token=0,
        )
    )
    return (
        ManagementResult(
            200,
            {
                "ticket_id": str(ticket.id),
                "state": ticket.state,
                "version": ticket.version,
                "run_number": ticket.run_number,
            },
        ),
        "RETRY_AUTHORIZED",
    )
