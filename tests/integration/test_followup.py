from __future__ import annotations

import hashlib
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from reporelay.config import PHASE2_PROFILE
from reporelay.domain import NormalizedEvent
from reporelay.followup import process_followup_once
from reporelay.models import (
    AuditRecord,
    DecisionRecord,
    EventInbox,
    IssueGuard,
    Subscription,
    Ticket,
)
from tests.conftest import DatabaseFixture

_REPOSITORY_ID = 1442683496
_PR_NUMBER = 7
_BASE = "b" * 40
_ORIGINAL_HEAD = "1" * 40
_NEW_HEAD = "c" * 40
_SOURCE = "followup-test"
_SETTINGS = SimpleNamespace(execution_profile=PHASE2_PROFILE, source_id=_SOURCE)


@pytest.fixture(autouse=True)
def _cleanup(database: DatabaseFixture) -> Iterator[None]:
    yield
    with database.engine.begin() as connection:
        for table in (
            "audit",
            "decision",
            "subscription",
            "event_fingerprint",
            "mandate",
            "event_inbox",
            "ticket",
            "issue_guard",
        ):
            connection.exec_driver_sql(f'DELETE FROM "{table}"')


def _seed(database: DatabaseFixture) -> tuple[Any, Any]:
    ticket_id = uuid4()
    with Session(database.engine) as session, session.begin():
        session.add(
            IssueGuard(
                execution_profile=PHASE2_PROFILE,
                repository_id=_REPOSITORY_ID,
                issue_number=42,
                generation=1,
            )
        )
        session.add(
            Ticket(
                id=ticket_id,
                execution_profile=PHASE2_PROFILE,
                source_id=_SOURCE,
                repository_id=_REPOSITORY_ID,
                issue_number=42,
                generation=1,
                state="awaiting_review",
                mode="shadow",
                reason_code="PR_CREATED",
                base_sha=_BASE,
                result="pull_request_created",
                version=0,
                run_number=1,
                lease_sequence=0,
            )
        )
        session.flush()
        subscription = Subscription(
            ticket_id=ticket_id,
            repository_id=_REPOSITORY_ID,
            issue_number=42,
            pr_number=_PR_NUMBER,
            branch="reporelay/fix-issue-42-abcdef12",
            base_sha=_BASE,
            head_sha=_ORIGINAL_HEAD,
            state="open",
            evidence_valid=True,
        )
        session.add(subscription)
        session.flush()
        subscription_id = subscription.id
    return ticket_id, subscription_id


def _payload(
    event_type: str,
    *,
    pr_number: int = _PR_NUMBER,
    head: str = _ORIGINAL_HEAD,
    state: str = "open",
    merged: bool = False,
    review_state: str | None = None,
    conclusion: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "action": "synchronize",
        "repository": {"id": _REPOSITORY_ID},
        "installation": {"id": 177766947},
        "sender": {"id": 165166781, "type": "User", "login": "drowsy111"},
    }
    if event_type == "pull_request":
        payload["pull_request"] = {
            "number": pr_number,
            "state": state,
            "merged": merged,
            "head": {"sha": head},
            "base": {"sha": _BASE},
        }
    elif event_type == "pull_request_review":
        payload["action"] = "submitted"
        payload["pull_request"] = {"number": pr_number, "head": {"sha": head}}
        payload["review"] = {"state": review_state or "approved"}
    elif event_type == "pull_request_review_comment":
        payload["action"] = "created"
        payload["pull_request"] = {"number": pr_number, "head": {"sha": head}}
        payload["comment"] = {"body": "please fix this line"}
    elif event_type == "check_run":
        payload["action"] = "completed"
        payload["check_run"] = {
            "name": "ci",
            "conclusion": conclusion or "success",
            "head_sha": head,
            "pull_requests": [{"number": pr_number}],
        }
    elif event_type == "issue_comment":
        payload["action"] = "created"
        payload["issue"] = {"number": pr_number, "pull_request": {}}
    return payload


def _insert_event(
    database: DatabaseFixture, delivery: str, event_type: str, payload: dict[str, Any]
) -> None:
    normalized = NormalizedEvent.from_payload(
        event_type, payload, include_github_identity=True
    )
    with Session(database.engine) as session, session.begin():
        session.add(
            EventInbox(
                id=uuid4(),
                execution_profile=PHASE2_PROFILE,
                source_id=_SOURCE,
                delivery_id=delivery,
                body_sha256=hashlib.sha256(delivery.encode()).hexdigest(),
                event_type=event_type,
                payload=normalized.as_dict(),
                state="pending",
            )
        )


def _reason(database: DatabaseFixture, ticket_id: Any) -> str:
    with Session(database.engine) as session:
        audit = session.scalars(
            select(AuditRecord).where(AuditRecord.ticket_id == ticket_id)
        ).all()
        return audit[-1].reason_code


def test_head_change_invalidates_evidence(database: DatabaseFixture) -> None:
    ticket_id, subscription_id = _seed(database)
    _insert_event(
        database,
        "head-change",
        "pull_request",
        _payload("pull_request", head=_NEW_HEAD),
    )
    assert process_followup_once(database.engine, _SETTINGS)
    with Session(database.engine) as session:
        subscription = session.get(Subscription, subscription_id)
        assert subscription is not None
        assert subscription.head_sha == _NEW_HEAD
        assert subscription.evidence_valid is False
        ticket = session.get(Ticket, ticket_id)
        assert ticket is not None
        assert ticket.state == "awaiting_review"
        event = session.scalar(
            select(EventInbox).where(EventInbox.delivery_id == "head-change")
        )
        assert event is not None
        assert event.state == "processed"
    assert _reason(database, ticket_id) == "PULL_REQUEST_HEAD_CHANGED"


def test_merged_event_completes_ticket(database: DatabaseFixture) -> None:
    ticket_id, subscription_id = _seed(database)
    _insert_event(
        database,
        "merged",
        "pull_request",
        _payload("pull_request", state="closed", merged=True),
    )
    assert process_followup_once(database.engine, _SETTINGS)
    with Session(database.engine) as session:
        subscription = session.get(Subscription, subscription_id)
        assert subscription is not None
        assert subscription.state == "merged"
        ticket = session.get(Ticket, ticket_id)
        assert ticket is not None
        assert ticket.state == "completed"
        assert ticket.result == "pull_request_merged"
    assert _reason(database, ticket_id) == "PULL_REQUEST_MERGED"


def test_closed_unmerged_event_closes_ticket(database: DatabaseFixture) -> None:
    ticket_id, subscription_id = _seed(database)
    _insert_event(
        database,
        "closed-unmerged",
        "pull_request",
        _payload("pull_request", state="closed", merged=False),
    )
    assert process_followup_once(database.engine, _SETTINGS)
    with Session(database.engine) as session:
        subscription = session.get(Subscription, subscription_id)
        assert subscription is not None
        assert subscription.state == "closed"
        ticket = session.get(Ticket, ticket_id)
        assert ticket is not None
        assert ticket.state == "closed_unmerged"
        assert ticket.result == "pull_request_closed_unmerged"
    assert _reason(database, ticket_id) == "PULL_REQUEST_CLOSED_UNMERGED"


def test_review_check_and_comment_are_recorded(database: DatabaseFixture) -> None:
    ticket_id, _ = _seed(database)
    cases = [
        ("review-event", "pull_request_review", _payload("pull_request_review")),
        (
            "review-comment-event",
            "pull_request_review_comment",
            _payload("pull_request_review_comment"),
        ),
        ("check-event", "check_run", _payload("check_run")),
        ("comment-event", "issue_comment", _payload("issue_comment")),
    ]
    for delivery, event_type, payload in cases:
        _insert_event(database, delivery, event_type, payload)
    for _ in range(4):
        assert process_followup_once(database.engine, _SETTINGS)
    with Session(database.engine) as session:
        ticket = session.get(Ticket, ticket_id)
        assert ticket is not None
        assert ticket.state == "awaiting_review"
        audits = session.scalars(
            select(AuditRecord).where(AuditRecord.ticket_id == ticket_id)
        ).all()
        reasons = {item.reason_code for item in audits}
        assert "PR_REVIEW_RECORDED" in reasons
        assert "PR_REVIEW_COMMENT_RECORDED" in reasons
        assert "CHECK_RUN_RECORDED" in reasons
        assert "PR_COMMENT_RECORDED" in reasons


def test_unknown_pull_request_is_blocked(database: DatabaseFixture) -> None:
    ticket_id, subscription_id = _seed(database)
    _insert_event(
        database,
        "unknown-pr",
        "pull_request",
        _payload("pull_request", pr_number=999, head=_NEW_HEAD),
    )
    assert process_followup_once(database.engine, _SETTINGS)
    with Session(database.engine) as session:
        event = session.scalar(
            select(EventInbox).where(EventInbox.delivery_id == "unknown-pr")
        )
        assert event is not None
        assert event.state == "blocked"
        assert event.route_last_error == "UNKNOWN_PULL_REQUEST"
        decision = session.scalar(
            select(DecisionRecord).where(DecisionRecord.event_id == event.id)
        )
        assert decision is not None
        assert decision.outcome == "blocked"
        subscription = session.get(Subscription, subscription_id)
        assert subscription is not None
        assert subscription.head_sha == _ORIGINAL_HEAD
        ticket = session.get(Ticket, ticket_id)
        assert ticket is not None
        assert ticket.state == "awaiting_review"
