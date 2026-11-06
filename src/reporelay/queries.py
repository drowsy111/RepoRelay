from __future__ import annotations

from collections.abc import Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from reporelay.config import PHASE1_PROFILE
from reporelay.models import (
    Assignment,
    AuditRecord,
    DecisionRecord,
    EventInbox,
    Evidence,
    Operation,
    Subscription,
    Ticket,
)


def _serialize_audit(records: Sequence[AuditRecord]) -> list[dict[str, Any]]:
    return [
        {
            "action": record.action,
            "actor": record.actor,
            "reason_code": record.reason_code,
            "created_at": record.created_at.isoformat(),
        }
        for record in records
    ]


def event_details(
    engine: Engine,
    source_id: str,
    delivery_id: str,
    execution_profile: str = PHASE1_PROFILE,
) -> dict[str, Any] | None:
    with Session(engine) as session:
        row = session.execute(
            select(EventInbox, DecisionRecord)
            .outerjoin(DecisionRecord, DecisionRecord.event_id == EventInbox.id)
            .where(
                EventInbox.execution_profile == execution_profile,
                EventInbox.source_id == source_id,
                EventInbox.delivery_id == delivery_id,
            )
        ).one_or_none()
        if row is None:
            return None
        event, decision = row
        audit = session.scalars(
            select(AuditRecord)
            .where(AuditRecord.event_id == event.id)
            .order_by(AuditRecord.created_at, AuditRecord.id)
        ).all()
        result: dict[str, Any] = {
            "event_id": str(event.id),
            "source_id": event.source_id,
            "delivery_id": event.delivery_id,
            "processing_state": event.state,
            "decision": (
                {
                    "outcome": decision.outcome,
                    "reason_code": decision.reason_code,
                    "policy_version": decision.policy_version,
                    "permission_source": decision.permission_source,
                }
                if decision is not None
                else None
            ),
            "ticket_id": str(decision.ticket_id)
            if decision and decision.ticket_id
            else None,
            "audit": _serialize_audit(audit),
            "simulation": event.execution_profile == PHASE1_PROFILE,
        }
        if event.execution_profile != PHASE1_PROFILE:
            result.update(
                execution_profile=event.execution_profile,
                route_attempts=event.route_attempts,
                route_version=event.route_version,
                route_available_at=event.route_available_at.isoformat(),
                route_last_error=event.route_last_error,
            )
        return result


def ticket_details(
    engine: Engine,
    ticket_id: UUID,
    execution_profile: str = PHASE1_PROFILE,
    source_id: str | None = None,
) -> dict[str, Any] | None:
    with Session(engine) as session:
        ticket = session.get(Ticket, ticket_id)
        if (
            ticket is None
            or ticket.execution_profile != execution_profile
            or (source_id is not None and ticket.source_id != source_id)
        ):
            return None
        operations = session.scalars(
            select(Operation)
            .where(Operation.ticket_id == ticket_id)
            .order_by(Operation.id)
        ).all()
        evidence = session.scalars(
            select(Evidence)
            .where(Evidence.ticket_id == ticket_id)
            .order_by(Evidence.id)
        ).all()
        subscription = session.scalar(
            select(Subscription)
            .where(Subscription.ticket_id == ticket_id)
            .order_by(Subscription.created_at.desc())
            .limit(1)
        )
        evidence_items: list[dict[str, Any]] = []
        for item in evidence:
            entry: dict[str, Any] = {
                "kind": item.kind,
                "status": item.status,
                "exit_code": item.exit_code,
            }
            if ticket.execution_profile != PHASE1_PROFILE:
                entry.update(
                    {
                        "base_sha": item.base_sha,
                        "candidate_tree_digest": item.candidate_tree_digest,
                        "command": item.command,
                        "started_at": item.started_at,
                        "finished_at": item.finished_at,
                        "log_sha256": item.log_sha256,
                        "log_size": item.log_size,
                        "resource_usage": item.resource_usage,
                        "detail": item.detail,
                        "candidate_patch": item.candidate_patch,
                    }
                )
            evidence_items.append(entry)
        result: dict[str, Any] = {
            "ticket_id": str(ticket.id),
            "state": ticket.state,
            "mode": ticket.mode,
            "reason_code": ticket.reason_code,
            "base_sha": ticket.base_sha,
            "result": ticket.result,
            "version": ticket.version,
            "run_number": ticket.run_number,
            "repository_id": ticket.repository_id,
            "issue_number": ticket.issue_number,
            "pull_request": (
                {
                    "number": subscription.pr_number,
                    "branch": subscription.branch,
                    "base_sha": subscription.base_sha,
                    "head_sha": subscription.head_sha,
                    "state": subscription.state,
                    "evidence_valid": subscription.evidence_valid,
                }
                if subscription is not None
                else None
            ),
            "planned_actions": [
                {"kind": operation.kind, "status": operation.status}
                for operation in operations
            ],
            "evidence": evidence_items,
            "simulation": ticket.execution_profile == PHASE1_PROFILE,
        }
        if ticket.execution_profile != PHASE1_PROFILE:
            assignments = session.scalars(
                select(Assignment)
                .where(Assignment.ticket_id == ticket_id)
                .order_by(
                    Assignment.run_number,
                    Assignment.attempt_number,
                    Assignment.created_at,
                )
            ).all()
            result["execution_profile"] = ticket.execution_profile
            result["assignments"] = [
                {
                    "run_number": assignment.run_number,
                    "attempt_number": assignment.attempt_number,
                    "state": assignment.state,
                    "reason_code": assignment.reason_code,
                    "available_at": assignment.available_at.isoformat(),
                    "lease_expires_at": (
                        assignment.lease_expires_at.isoformat()
                        if assignment.lease_expires_at is not None
                        else None
                    ),
                    "created_at": assignment.created_at.isoformat(),
                    "updated_at": assignment.updated_at.isoformat(),
                }
                for assignment in assignments
            ]
            result["operations"] = [
                {
                    "kind": operation.kind,
                    "status": operation.status,
                    "simulation": operation.simulation,
                    "sequence": operation.sequence,
                    "external_id": operation.external_id,
                    "input_digest": operation.input_digest,
                    "result": operation.result,
                    "verified_at": operation.verified_at,
                    "created_at": operation.created_at,
                }
                for operation in operations
            ]
        return result


def ticket_audit(
    engine: Engine,
    ticket_id: UUID,
    execution_profile: str = PHASE1_PROFILE,
    source_id: str | None = None,
) -> list[dict[str, Any]] | None:
    with Session(engine) as session:
        ticket = session.get(Ticket, ticket_id)
        if (
            ticket is None
            or ticket.execution_profile != execution_profile
            or (source_id is not None and ticket.source_id != source_id)
        ):
            return None
        records = session.scalars(
            select(AuditRecord)
            .where(AuditRecord.ticket_id == ticket_id)
            .order_by(AuditRecord.created_at, AuditRecord.id)
        ).all()
        return _serialize_audit(records)
