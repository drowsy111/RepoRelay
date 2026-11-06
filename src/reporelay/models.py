from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from reporelay.config import PHASE1_PROFILE


class Base(DeclarativeBase):
    pass


class EventInbox(Base):
    __tablename__ = "event_inbox"
    __table_args__ = (
        UniqueConstraint(
            "execution_profile", "source_id", "delivery_id", name="uq_event_delivery"
        ),
        CheckConstraint(
            "state IN ('pending', 'routing', 'processed', 'replay', 'blocked')",
            name="ck_event_state",
        ),
        CheckConstraint(
            "execution_profile IN ('phase1_simulation', 'phase2_real_shadow')",
            name="ck_event_profile",
        ),
        CheckConstraint(
            "route_attempts >= 0 AND route_version >= 0", name="ck_event_route_counters"
        ),
        CheckConstraint(
            "(state = 'routing' AND route_token IS NOT NULL AND route_expires_at IS NOT NULL) "
            "OR (state <> 'routing' AND route_token IS NULL AND route_expires_at IS NULL)",
            name="ck_event_route_lease",
        ),
        Index(
            "ix_event_route_queue",
            "execution_profile",
            "state",
            "route_available_at",
            "received_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid4
    )
    execution_profile: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=PHASE1_PROFILE,
        server_default=PHASE1_PROFILE,
    )
    source_id: Mapped[str] = mapped_column(String(64), nullable=False)
    delivery_id: Mapped[str] = mapped_column(String(128), nullable=False)
    body_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    route_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    route_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    route_token: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True))
    route_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    route_available_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    route_last_error: Mapped[str | None] = mapped_column(String(64))
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class EventFingerprint(Base):
    __tablename__ = "event_fingerprint"
    __table_args__ = (
        CheckConstraint(
            "execution_profile IN ('phase1_simulation', 'phase2_real_shadow')",
            name="ck_event_fingerprint_profile",
        ),
    )

    execution_profile: Mapped[str] = mapped_column(
        String(32),
        primary_key=True,
        default=PHASE1_PROFILE,
        server_default=PHASE1_PROFILE,
    )
    source_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    body_sha256: Mapped[str] = mapped_column(String(64), primary_key=True)
    first_event_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("event_inbox.id"), nullable=False
    )


class IssueGuard(Base):
    __tablename__ = "issue_guard"
    __table_args__ = (
        CheckConstraint("repository_id > 0 AND issue_number > 0", name="ck_guard_ids"),
        CheckConstraint("generation >= 0", name="ck_guard_generation"),
        CheckConstraint(
            "execution_profile IN ('phase1_simulation', 'phase2_real_shadow')",
            name="ck_guard_profile",
        ),
    )

    execution_profile: Mapped[str] = mapped_column(
        String(32),
        primary_key=True,
        default=PHASE1_PROFILE,
        server_default=PHASE1_PROFILE,
    )
    repository_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    issue_number: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    generation: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class Ticket(Base):
    __tablename__ = "ticket"
    __table_args__ = (
        ForeignKeyConstraint(
            ["execution_profile", "repository_id", "issue_number"],
            [
                "issue_guard.execution_profile",
                "issue_guard.repository_id",
                "issue_guard.issue_number",
            ],
            name="fk_ticket_guard",
        ),
        UniqueConstraint(
            "execution_profile",
            "repository_id",
            "issue_number",
            "generation",
            name="uq_ticket_generation",
        ),
        CheckConstraint(
            "execution_profile IN ('phase1_simulation', 'phase2_real_shadow')",
            name="ck_ticket_profile",
        ),
        CheckConstraint(
            "state IN ('queued', 'running', 'blocked', 'failed', 'cancelled', "
            "'shadow_completed', 'publishing', 'awaiting_review', 'completed', "
            "'closed_unmerged')",
            name="ck_ticket_state",
        ),
        CheckConstraint("mode = 'shadow'", name="ck_ticket_shadow_mode"),
        CheckConstraint(
            "generation > 0 AND version >= 0 AND run_number > 0 AND lease_sequence >= 0",
            name="ck_ticket_counters",
        ),
        Index(
            "uq_ticket_active_issue",
            "execution_profile",
            "repository_id",
            "issue_number",
            unique=True,
            postgresql_where=text(
                "state IN ('queued', 'running', 'blocked', 'publishing', "
                "'awaiting_review')"
            ),
        ),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid4
    )
    execution_profile: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=PHASE1_PROFILE,
        server_default=PHASE1_PROFILE,
    )
    repository_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    source_id: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        default="local-github",
        server_default="local-github",
    )
    issue_number: Mapped[int] = mapped_column(BigInteger, nullable=False)
    generation: Mapped[int] = mapped_column(Integer, nullable=False)
    state: Mapped[str] = mapped_column(String(24), nullable=False)
    mode: Mapped[str] = mapped_column(String(16), nullable=False, default="shadow")
    reason_code: Mapped[str | None] = mapped_column(String(64))
    base_sha: Mapped[str | None] = mapped_column(String(64))
    result: Mapped[str | None] = mapped_column(String(64))
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    run_number: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    lease_sequence: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class Mandate(Base):
    __tablename__ = "mandate"
    __table_args__ = (
        CheckConstraint("mode = 'shadow'", name="ck_mandate_shadow_mode"),
    )

    ticket_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("ticket.id"), primary_key=True
    )
    event_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("event_inbox.id"), nullable=False
    )
    actor_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    policy_version: Mapped[str] = mapped_column(String(32), nullable=False)
    mode: Mapped[str] = mapped_column(String(16), nullable=False, default="shadow")
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class Assignment(Base):
    __tablename__ = "assignment"
    __table_args__ = (
        UniqueConstraint(
            "ticket_id", "run_number", "attempt_number", name="uq_assignment_attempt"
        ),
        CheckConstraint(
            "state IN ('queued', 'running', 'succeeded', 'blocked', 'failed', "
            "'expired', 'cancelled')",
            name="ck_assignment_state",
        ),
        CheckConstraint(
            "run_number > 0 AND attempt_number > 0", name="ck_assignment_attempt"
        ),
        CheckConstraint(
            "state <> 'running' OR "
            "(lease_owner IS NOT NULL AND lease_token > 0 AND lease_expires_at IS NOT NULL)",
            name="ck_assignment_lease",
        ),
        Index("ix_assignment_queue", "state", "created_at"),
        Index(
            "uq_assignment_active_ticket",
            "ticket_id",
            unique=True,
            postgresql_where=text("state IN ('queued', 'running')"),
        ),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid4
    )
    ticket_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("ticket.id"), nullable=False
    )
    run_number: Mapped[int] = mapped_column(Integer, nullable=False)
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    lease_owner: Mapped[str | None] = mapped_column(String(128))
    lease_token: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reason_code: Mapped[str | None] = mapped_column(String(64))
    available_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class DecisionRecord(Base):
    __tablename__ = "decision"
    __table_args__ = (
        UniqueConstraint("event_id", name="uq_decision_event"),
        CheckConstraint(
            "outcome IN ('accepted', 'rejected', 'ignored', 'blocked')",
            name="ck_decision_outcome",
        ),
        CheckConstraint(
            "permission_source IN ('fake', 'github', 'not_checked', 'unknown')",
            name="ck_decision_permission_source",
        ),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid4
    )
    event_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("event_inbox.id"), nullable=False
    )
    ticket_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("ticket.id")
    )
    policy_version: Mapped[str] = mapped_column(String(32), nullable=False)
    permission_source: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=text("'unknown'")
    )
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    reason_code: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class Operation(Base):
    __tablename__ = "operation"
    __table_args__ = (
        CheckConstraint(
            "status IN ('planned', 'prepared', 'in_flight', 'confirmed', 'unknown', "
            "'failed')",
            name="ck_operation_status",
        ),
        Index(
            "uq_operation_expected",
            "ticket_id",
            "kind",
            "sequence",
            unique=True,
            postgresql_where=text("NOT simulation"),
        ),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid4
    )
    ticket_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("ticket.id"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    simulation: Mapped[bool] = mapped_column(Boolean, nullable=False)
    sequence: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    external_id: Mapped[str | None] = mapped_column(String(128))
    input_digest: Mapped[str | None] = mapped_column(String(64))
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class Subscription(Base):
    __tablename__ = "subscription"
    __table_args__ = (
        UniqueConstraint("repository_id", "pr_number", name="uq_subscription_pr"),
        CheckConstraint(
            "state IN ('open', 'closed', 'merged')",
            name="ck_subscription_state",
        ),
        Index("ix_subscription_ticket", "ticket_id"),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid4
    )
    ticket_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("ticket.id"), nullable=False
    )
    repository_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    issue_number: Mapped[int] = mapped_column(BigInteger, nullable=False)
    pr_number: Mapped[int] = mapped_column(BigInteger, nullable=False)
    branch: Mapped[str] = mapped_column(String(255), nullable=False)
    base_sha: Mapped[str | None] = mapped_column(String(64))
    head_sha: Mapped[str | None] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(
        String(24), nullable=False, default="open", server_default="open"
    )
    evidence_valid: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class Evidence(Base):
    __tablename__ = "evidence"
    __table_args__ = (
        CheckConstraint(
            "(status = 'not_run' AND exit_code IS NULL) "
            "OR (status IN ('passed', 'failed', 'failed_as_expected') "
            "AND exit_code IS NOT NULL) "
            "OR (status IN ('error', 'timeout', 'cancelled', 'skipped'))",
            name="ck_evidence_status",
        ),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid4
    )
    ticket_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("ticket.id"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    exit_code: Mapped[int | None] = mapped_column(Integer)
    base_sha: Mapped[str | None] = mapped_column(String(64))
    candidate_tree_digest: Mapped[str | None] = mapped_column(String(64))
    command: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    log_sha256: Mapped[str | None] = mapped_column(String(64))
    log_size: Mapped[int | None] = mapped_column(Integer)
    resource_usage: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    detail: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    candidate_patch: Mapped[dict[str, Any] | None] = mapped_column(JSONB)


class AuditRecord(Base):
    __tablename__ = "audit"

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid4
    )
    event_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("event_inbox.id")
    )
    ticket_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("ticket.id")
    )
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    actor: Mapped[str] = mapped_column(String(64), nullable=False)
    reason_code: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class ManagementRequest(Base):
    __tablename__ = "management_request"
    __table_args__ = (
        UniqueConstraint(
            "operator_id",
            "ticket_id",
            "action",
            "key_hash",
            name="uq_management_idempotency",
        ),
        CheckConstraint("action IN ('cancel', 'retry')", name="ck_management_action"),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid4
    )
    ticket_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("ticket.id"), nullable=False
    )
    operator_id: Mapped[str] = mapped_column(String(64), nullable=False)
    action: Mapped[str] = mapped_column(String(16), nullable=False)
    key_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status_code: Mapped[int] = mapped_column(Integer, nullable=False)
    response: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class EventManagementRequest(Base):
    __tablename__ = "event_management_request"
    __table_args__ = (
        UniqueConstraint(
            "event_id", "operator_id", "key_hash", name="uq_event_management_key"
        ),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid4
    )
    event_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("event_inbox.id"), nullable=False
    )
    operator_id: Mapped[str] = mapped_column(String(64), nullable=False)
    key_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status_code: Mapped[int] = mapped_column(Integer, nullable=False)
    response: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
