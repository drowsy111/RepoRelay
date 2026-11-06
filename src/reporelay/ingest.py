from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from reporelay.config import PHASE2_PROFILE, Settings
from reporelay.domain import PHASE2_POLICY_VERSION, POLICY_VERSION, NormalizedEvent
from reporelay.models import AuditRecord, DecisionRecord, EventFingerprint, EventInbox

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class IngestResult:
    status: Literal["accepted", "duplicate", "replay", "conflict"]
    event_id: UUID


def ingest_event(
    engine: Engine,
    settings: Settings,
    delivery_id: str,
    event_type: str,
    payload: dict[str, Any],
    body: bytes,
) -> IngestResult:
    digest = hashlib.sha256(body).hexdigest()
    event_id = uuid4()
    normalized = NormalizedEvent.from_payload(
        event_type,
        payload,
        include_github_identity=settings.execution_profile == PHASE2_PROFILE,
    )

    with Session(engine) as session, session.begin():
        inserted = session.execute(
            insert(EventInbox)
            .values(
                id=event_id,
                execution_profile=settings.execution_profile,
                source_id=settings.source_id,
                delivery_id=delivery_id,
                body_sha256=digest,
                event_type=event_type,
                payload=normalized.as_dict(),
                state="pending",
            )
            .on_conflict_do_nothing(
                index_elements=["execution_profile", "source_id", "delivery_id"]
            )
            .returning(EventInbox.id)
        ).scalar_one_or_none()
        if inserted is None:
            existing = session.execute(
                select(EventInbox).where(
                    EventInbox.execution_profile == settings.execution_profile,
                    EventInbox.source_id == settings.source_id,
                    EventInbox.delivery_id == delivery_id,
                )
            ).scalar_one()
            if existing.body_sha256 != digest:
                session.add(
                    AuditRecord(
                        event_id=existing.id,
                        action="delivery_conflict",
                        actor="webhook",
                        reason_code="DELIVERY_ID_COLLISION",
                    )
                )
                logger.warning("webhook delivery ID collision")
                return IngestResult("conflict", existing.id)
            return IngestResult("duplicate", existing.id)

        fingerprint = session.execute(
            insert(EventFingerprint)
            .values(
                execution_profile=settings.execution_profile,
                source_id=settings.source_id,
                body_sha256=digest,
                first_event_id=event_id,
            )
            .on_conflict_do_nothing(
                index_elements=["execution_profile", "source_id", "body_sha256"]
            )
            .returning(EventFingerprint.first_event_id)
        ).scalar_one_or_none()
        if fingerprint is None:
            event = session.get_one(EventInbox, event_id)
            event.state = "replay"
            session.add(
                DecisionRecord(
                    event_id=event_id,
                    policy_version=(
                        PHASE2_POLICY_VERSION
                        if settings.execution_profile == PHASE2_PROFILE
                        else POLICY_VERSION
                    ),
                    permission_source="not_checked",
                    outcome="ignored",
                    reason_code="REPLAY",
                )
            )
            session.add(
                AuditRecord(
                    event_id=event_id,
                    action="receive_event",
                    actor="webhook",
                    reason_code="REPLAY",
                )
            )
            return IngestResult("replay", event_id)

        session.add(
            AuditRecord(
                event_id=event_id,
                action="receive_event",
                actor="webhook",
                reason_code="PERSISTED",
            )
        )
        return IngestResult("accepted", event_id)
