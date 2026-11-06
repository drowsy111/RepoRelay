from __future__ import annotations

import argparse
import hashlib
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import and_, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from reporelay.adapters import (
    FakePermissionProvider,
    GitHubAuthorizationProvider,
    PermissionProvider,
)
from reporelay.config import (
    PHASE1_PROFILE,
    PHASE2_PROFILE,
    ConfigurationError,
    Settings,
)
from reporelay.db import create_database_engine
from reporelay.domain import (
    PHASE2_POLICY_VERSION,
    POLICY_VERSION,
    Decision,
    NormalizedEvent,
    TicketState,
)
from reporelay.followup import FOLLOW_UP_EVENTS, process_followup_once
from reporelay.github_readonly import (
    MAX_AUTOMATIC_RETRY_SECONDS,
    MAX_PERSISTED_RETRY_SECONDS,
    RATE_LIMIT_REASONS,
    GitHubReadOnlyAuthorization,
)
from reporelay.models import (
    Assignment,
    AuditRecord,
    DecisionRecord,
    EventInbox,
    IssueGuard,
    Mandate,
    Ticket,
)
from reporelay.policy import evaluate, evaluate_github

logger = logging.getLogger(__name__)


def permission_provider(settings: Settings) -> FakePermissionProvider:
    if settings.execution_profile != PHASE1_PROFILE:
        raise ValueError("the fake permission provider is restricted to phase one")
    return FakePermissionProvider(
        settings.allowed_repository_ids, settings.allowed_user_ids
    )


def _record_decision(
    session: Session,
    event: EventInbox,
    normalized: NormalizedEvent,
    settings: Settings,
    decision: Decision,
) -> None:
    policy_version = (
        PHASE2_POLICY_VERSION
        if settings.execution_profile == PHASE2_PROFILE
        else POLICY_VERSION
    )
    ticket_id = None
    if decision.outcome == "accepted":
        if (
            normalized.repository_id is None
            or normalized.issue_number is None
            or normalized.sender_id is None
        ):
            raise RuntimeError("policy accepted an incomplete event")
        if (
            settings.execution_profile == PHASE2_PROFILE
            and decision.permission_source != "github"
        ):
            raise RuntimeError("real shadow authorization must come from GitHub")
        session.execute(
            insert(IssueGuard)
            .values(
                execution_profile=settings.execution_profile,
                repository_id=normalized.repository_id,
                issue_number=normalized.issue_number,
                generation=0,
            )
            .on_conflict_do_nothing(
                index_elements=["execution_profile", "repository_id", "issue_number"]
            )
        )
        guard = session.execute(
            select(IssueGuard)
            .where(
                IssueGuard.execution_profile == settings.execution_profile,
                IssueGuard.repository_id == normalized.repository_id,
                IssueGuard.issue_number == normalized.issue_number,
            )
            .with_for_update()
        ).scalar_one()
        existing = session.execute(
            select(Ticket.id)
            .where(
                Ticket.execution_profile == settings.execution_profile,
                Ticket.repository_id == normalized.repository_id,
                Ticket.issue_number == normalized.issue_number,
            )
            .limit(1)
        ).scalar_one_or_none()
        if existing is not None or guard.generation > 0:
            decision = Decision(
                "ignored", "ISSUE_ALREADY_HANDLED", decision.permission_source
            )
        else:
            guard.generation += 1
            ticket_id = uuid4()
            session.add(
                Ticket(
                    id=ticket_id,
                    execution_profile=settings.execution_profile,
                    source_id=event.source_id,
                    repository_id=normalized.repository_id,
                    issue_number=normalized.issue_number,
                    generation=guard.generation,
                    state=TicketState.QUEUED,
                    mode="shadow",
                    version=0,
                    run_number=1,
                    lease_sequence=0,
                )
            )
            session.flush()
            snapshot = normalized.as_dict()
            authorization = {
                "repository_id": normalized.repository_id,
                "actor_id": normalized.sender_id,
                "issue_number": normalized.issue_number,
                "trigger_label": normalized.label or settings.trigger_label,
                "policy_version": policy_version,
                "permission_source": decision.permission_source,
                "mode": "shadow",
                "simulation": settings.execution_profile == PHASE1_PROFILE,
            }
            if settings.execution_profile == PHASE2_PROFILE:
                authorization.update(
                    execution_profile=settings.execution_profile,
                    installation_id=normalized.installation_id,
                )
            snapshot["authorization"] = authorization
            session.add(
                Mandate(
                    ticket_id=ticket_id,
                    event_id=event.id,
                    actor_id=normalized.sender_id,
                    policy_version=policy_version,
                    mode="shadow",
                    snapshot=snapshot,
                )
            )
            session.add(
                Assignment(
                    ticket_id=ticket_id,
                    run_number=1,
                    attempt_number=1,
                    state="queued",
                    lease_token=0,
                )
            )

    record = session.execute(
        select(DecisionRecord).where(DecisionRecord.event_id == event.id)
    ).scalar_one_or_none()
    if record is None:
        session.add(
            DecisionRecord(
                event_id=event.id,
                ticket_id=ticket_id,
                policy_version=policy_version,
                permission_source=decision.permission_source,
                outcome=decision.outcome,
                reason_code=decision.reason,
            )
        )
    else:
        if record.outcome != "blocked":
            raise RuntimeError("cannot replace a completed routing decision")
        record.ticket_id = ticket_id
        record.policy_version = policy_version
        record.permission_source = decision.permission_source
        record.outcome = decision.outcome
        record.reason_code = decision.reason
    session.add(
        AuditRecord(
            event_id=event.id,
            ticket_id=ticket_id,
            action="route_event",
            actor="router",
            reason_code=decision.reason,
        )
    )
    event.state = (
        "blocked"
        if settings.execution_profile == PHASE2_PROFILE
        and decision.outcome == "blocked"
        else "processed"
    )
    event.route_token = None
    event.route_expires_at = None
    event.route_last_error = decision.reason if event.state == "blocked" else None
    event.route_version += 1


@dataclass(frozen=True)
class _AuthorizationClaim:
    event_id: UUID
    token: UUID
    normalized: NormalizedEvent


def _database_time(session: Session) -> datetime:
    result: datetime = session.execute(select(func.clock_timestamp())).scalar_one()
    return result


def _installation_lock(session: Session, installation_id: int) -> None:
    digest = hashlib.blake2b(
        f"reporelay-github-{installation_id}".encode(), digest_size=8
    ).digest()
    key = int.from_bytes(digest, byteorder="big", signed=True)
    session.execute(select(func.pg_advisory_xact_lock(key)))


def _claim_github_event(
    engine: Engine, settings: Settings
) -> tuple[bool, _AuthorizationClaim | None]:
    if settings.github_installation_id is None:
        raise RuntimeError("phase-two installation ID is missing")
    with Session(engine) as session, session.begin():
        _installation_lock(session, settings.github_installation_id)
        now = _database_time(session)
        same_installation = EventInbox.payload["installation_id"].astext == str(
            settings.github_installation_id
        )
        paused = session.scalar(
            select(EventInbox.id)
            .where(
                EventInbox.execution_profile == PHASE2_PROFILE,
                same_installation,
                or_(
                    and_(
                        EventInbox.state == "routing", EventInbox.route_expires_at > now
                    ),
                    and_(
                        EventInbox.route_last_error.in_(RATE_LIMIT_REASONS),
                        or_(
                            EventInbox.state == "blocked",
                            and_(
                                EventInbox.state == "pending",
                                EventInbox.route_available_at > now,
                            ),
                        ),
                    ),
                ),
            )
            .limit(1)
        )
        if paused is not None:
            return False, None
        event = session.execute(
            select(EventInbox)
            .where(
                EventInbox.execution_profile == PHASE2_PROFILE,
                EventInbox.source_id == settings.source_id,
                EventInbox.event_type.not_in(FOLLOW_UP_EVENTS),
                or_(
                    and_(
                        EventInbox.state == "pending",
                        EventInbox.route_available_at <= now,
                    ),
                    and_(
                        EventInbox.state == "routing",
                        EventInbox.route_expires_at <= now,
                    ),
                ),
            )
            .order_by(EventInbox.received_at, EventInbox.id)
            .with_for_update(skip_locked=True)
            .limit(1)
        ).scalar_one_or_none()
        if event is None:
            return False, None
        normalized = NormalizedEvent.from_snapshot(event.payload)
        if event.route_attempts >= settings.max_attempts:
            _record_decision(
                session,
                event,
                normalized,
                settings,
                Decision(
                    "blocked", "AUTHORIZATION_ATTEMPTS_EXHAUSTED", retryable=False
                ),
            )
            return True, None
        token = uuid4()
        event.state = "routing"
        event.route_attempts += 1
        event.route_version += 1
        event.route_token = token
        event.route_expires_at = now + timedelta(seconds=settings.lease_seconds)
        session.add(
            AuditRecord(
                event_id=event.id,
                action="authorization_started",
                actor="router",
                reason_code="AUTHORIZATION_STARTED",
            )
        )
        return True, _AuthorizationClaim(event.id, token, normalized)


def _finalize_github_event(
    engine: Engine, settings: Settings, claim: _AuthorizationClaim, decision: Decision
) -> None:
    if settings.github_installation_id is None:
        raise RuntimeError("phase-two installation ID is missing")
    if (
        not 0 <= decision.retry_after_seconds <= MAX_PERSISTED_RETRY_SECONDS
        or decision.retryable
        and decision.retry_after_seconds > MAX_AUTOMATIC_RETRY_SECONDS
    ):
        raise ValueError("invalid GitHub authorization retry delay")
    with Session(engine) as session, session.begin():
        _installation_lock(session, settings.github_installation_id)
        event = session.execute(
            select(EventInbox)
            .where(
                EventInbox.id == claim.event_id,
                EventInbox.execution_profile == PHASE2_PROFILE,
                EventInbox.source_id == settings.source_id,
            )
            .with_for_update()
        ).scalar_one_or_none()
        now = _database_time(session)
        if (
            event is None
            or event.state != "routing"
            or event.route_token != claim.token
            or event.route_expires_at is None
            or event.route_expires_at <= now
        ):
            logger.warning(
                "GitHub authorization result discarded after its claim expired"
            )
            return
        claim_expires_at = event.route_expires_at
        if (
            decision.outcome == "blocked"
            and decision.retryable
            and event.route_attempts < settings.max_attempts
        ):
            delay = max(
                min(2 ** (event.route_attempts - 1), 30), decision.retry_after_seconds
            )
            event.state = "pending"
            event.route_token = None
            event.route_expires_at = None
            event.route_available_at = now + timedelta(seconds=delay)
            event.route_last_error = decision.reason
            event.route_version += 1
            session.add(
                AuditRecord(
                    event_id=event.id,
                    action="authorization_retry_scheduled",
                    actor="router",
                    reason_code=decision.reason,
                )
            )
        else:
            if decision.outcome == "blocked":
                delay = decision.retry_after_seconds
                if decision.reason in RATE_LIMIT_REASONS:
                    delay = max(60, delay)
                if delay:
                    event.route_available_at = now + timedelta(seconds=delay)
            _record_decision(session, event, claim.normalized, settings, decision)
        session.flush()
        if _database_time(session) >= claim_expires_at:
            session.rollback()
            logger.warning(
                "GitHub authorization result discarded after its claim expired during finalization"
            )


def route_once(
    engine: Engine,
    settings: Settings,
    permissions: PermissionProvider | None = None,
    *,
    github_permissions: GitHubAuthorizationProvider | None = None,
) -> bool:
    if settings.execution_profile == PHASE2_PROFILE:
        if permissions is not None:
            raise ValueError("fake permissions cannot authorize real shadow events")
        processed, claim = _claim_github_event(engine, settings)
        if claim is not None:
            github_provider = github_permissions or GitHubReadOnlyAuthorization(
                settings
            )
            decision = evaluate_github(claim.normalized, settings, github_provider)
            _finalize_github_event(engine, settings, claim, decision)
        return processed
    if github_permissions is not None:
        raise ValueError("GitHub authorization cannot process simulated events")
    fake_provider = (
        permissions if permissions is not None else permission_provider(settings)
    )
    with Session(engine) as session, session.begin():
        event = session.execute(
            select(EventInbox)
            .where(
                EventInbox.execution_profile == PHASE1_PROFILE,
                EventInbox.source_id == settings.source_id,
                EventInbox.state == "pending",
            )
            .order_by(EventInbox.received_at, EventInbox.id)
            .with_for_update(skip_locked=True)
            .limit(1)
        ).scalar_one_or_none()
        if event is None:
            return False
        normalized = NormalizedEvent.from_snapshot(event.payload)
        decision = evaluate(normalized, settings, fake_provider)
        _record_decision(session, event, normalized, settings, decision)
        return True


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Route shadow events and pull-request follow-up events"
    )
    parser.add_argument("--once", action="store_true", help="process at most one event")
    args = parser.parse_args()
    try:
        settings = Settings.from_env()
    except ConfigurationError as exc:
        logger.error("invalid configuration: %s", exc)
        raise SystemExit(2) from exc
    engine = create_database_engine(settings.database)
    try:
        while True:
            routed = route_once(engine, settings)
            followed = process_followup_once(engine, settings)
            if args.once:
                return
            if not routed and not followed:
                time.sleep(1)
    except SQLAlchemyError as exc:
        logger.error("database operation failed; router stopped")
        raise SystemExit(1) from exc
    except KeyboardInterrupt:
        return
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
