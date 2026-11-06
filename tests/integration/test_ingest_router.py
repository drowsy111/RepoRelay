from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, func, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from reporelay.adapters import FakePermissionProvider
from reporelay.api.app import create_app
from reporelay.config import DatabaseConfig
from reporelay.db import create_database_engine
from reporelay.models import (
    Assignment,
    AuditRecord,
    DecisionRecord,
    EventFingerprint,
    EventInbox,
    IssueGuard,
    Mandate,
    Ticket,
)
from reporelay.router import route_once
from tests.conftest import DatabaseFixture
from tests.helpers import event_body, headers, operator_headers, send

pytestmark = pytest.mark.integration


def count(session: Session, model: type) -> int:
    return session.scalar(select(func.count()).select_from(model)) or 0


def event_result(
    client: TestClient, database: DatabaseFixture, delivery_id: str
) -> dict:
    response = client.get(
        "/events",
        params={"source_id": database.settings.source_id, "delivery_id": delivery_id},
        headers=operator_headers(database),
    )
    assert response.status_code == 200
    return response.json()


def test_webhook_input_validation_and_data_minimization(
    database: DatabaseFixture,
) -> None:
    body = event_body(text="不可信文本 SECRET_MARKER")
    app = create_app(database.settings, database.engine)
    with TestClient(app) as client:
        assert client.post("/webhooks/github", content=body).status_code == 401
        wrong_headers = headers(database, body, "wrong-signature")
        wrong_headers["X-Hub-Signature-256"] = "sha256=" + "0" * 64
        assert (
            client.post(
                "/webhooks/github", content=body, headers=wrong_headers
            ).status_code
            == 401
        )
        malformed = b'{"bad":'
        assert send(client, database, malformed, "bad-json").status_code == 400
        assert send(client, database, b'{"x": NaN}', "nan-json").status_code == 400
        assert send(client, database, b"[]", "array-json").status_code == 400
        assert send(client, database, body, "valid").status_code == 202
        assert (
            client.get(
                "/events", params={"source_id": "local-github", "delivery_id": "valid"}
            ).status_code
            == 401
        )
        assert route_once(database.engine, database.settings)
        result = event_result(client, database, "valid")
        assert result["decision"]["outcome"] == "accepted"
        assert result["decision"]["permission_source"] == "fake"
        assert {record["reason_code"] for record in result["audit"]} == {
            "PERSISTED",
            "AUTHORIZED_SIMULATION",
        }
        assert "SECRET_MARKER" not in str(result)

    with Session(database.engine) as session:
        assert count(session, EventInbox) == 1
        stored = session.scalar(select(EventInbox))
        assert stored is not None
        assert "SECRET_MARKER" not in str(stored.payload)
        mandate = session.scalar(select(Mandate))
        assert mandate is not None
        assert mandate.snapshot["authorization"] == {
            "repository_id": 1001,
            "actor_id": 2001,
            "issue_number": 42,
            "trigger_label": "agent:fix",
            "policy_version": "phase1-v1",
            "permission_source": "fake",
            "mode": "shadow",
            "simulation": True,
        }

    small_settings = replace(database.settings, max_body_bytes=32)
    with TestClient(create_app(small_settings, database.engine)) as client:
        assert send(client, database, body, "oversized").status_code == 413
    with Session(database.engine) as session:
        assert count(session, EventInbox) == 1


def test_ten_concurrent_duplicate_deliveries_are_idempotent(
    database: DatabaseFixture,
) -> None:
    body = event_body()
    with TestClient(create_app(database.settings, database.engine)) as client:
        with ThreadPoolExecutor(max_workers=10) as pool:
            responses = list(
                pool.map(lambda _: send(client, database, body, "same-id"), range(10))
            )
        assert all(response.status_code == 202 for response in responses)
        assert (
            sum(response.json()["status"] == "accepted" for response in responses) == 1
        )
        assert route_once(database.engine, database.settings)
        assert not route_once(database.engine, database.settings)
    with Session(database.engine) as session:
        assert count(session, EventInbox) == 1
        assert count(session, EventFingerprint) == 1
        assert count(session, Ticket) == 1
        assert count(session, Assignment) == 1


def test_replay_of_accepted_and_rejected_bodies_and_conflicting_id(
    database: DatabaseFixture,
) -> None:
    accepted = event_body()
    rejected = event_body(repository_id=999)
    with TestClient(create_app(database.settings, database.engine)) as client:
        assert send(client, database, accepted, "accepted").status_code == 202
        assert send(client, database, rejected, "rejected").status_code == 202
        assert route_once(database.engine, database.settings)
        assert route_once(database.engine, database.settings)
        assert (
            send(client, database, accepted, "accepted-replay").json()["status"]
            == "replay"
        )
        assert (
            send(client, database, rejected, "rejected-replay").json()["status"]
            == "replay"
        )
        assert send(client, database, rejected, "accepted").status_code == 409
        assert (
            event_result(client, database, "accepted-replay")["decision"]["reason_code"]
            == "REPLAY"
        )
        assert (
            event_result(client, database, "rejected")["decision"]["reason_code"]
            == "REPOSITORY_NOT_ALLOWED"
        )
        assert (
            event_result(client, database, "rejected-replay")["decision"]["reason_code"]
            == "REPLAY"
        )
        assert (
            event_result(client, database, "rejected-replay")["decision"][
                "permission_source"
            ]
            == "not_checked"
        )
    with Session(database.engine) as session:
        assert count(session, EventInbox) == 4
        assert count(session, EventFingerprint) == 2
        assert count(session, Ticket) == 1
        assert count(session, Assignment) == 1
        assert (
            session.scalar(
                select(func.count())
                .select_from(AuditRecord)
                .where(AuditRecord.action == "delivery_conflict")
            )
            == 1
        )


def test_different_events_for_same_issue_are_serialized(
    database: DatabaseFixture,
) -> None:
    with TestClient(create_app(database.settings, database.engine)) as client:
        assert (
            send(client, database, event_body(text="first"), "first").status_code == 202
        )
        assert (
            send(client, database, event_body(text="second"), "second").status_code
            == 202
        )
        with ThreadPoolExecutor(max_workers=2) as pool:
            assert all(
                pool.map(
                    lambda _: route_once(database.engine, database.settings), range(2)
                )
            )
        reasons = {
            event_result(client, database, delivery)["decision"]["reason_code"]
            for delivery in ("first", "second")
        }
        assert reasons == {"AUTHORIZED_SIMULATION", "ISSUE_ALREADY_HANDLED"}
    with Session(database.engine) as session:
        assert count(session, Ticket) == 1
        assert count(session, Assignment) == 1


def test_existing_issue_guard_prevents_a_new_generation(
    database: DatabaseFixture,
) -> None:
    with Session(database.engine) as session, session.begin():
        session.add(IssueGuard(repository_id=1001, issue_number=42, generation=1))
    with TestClient(create_app(database.settings, database.engine)) as client:
        assert send(client, database, event_body(), "guarded").status_code == 202
        assert route_once(database.engine, database.settings)
        result = event_result(client, database, "guarded")
        assert result["decision"]["reason_code"] == "ISSUE_ALREADY_HANDLED"
        assert result["decision"]["permission_source"] == "fake"
        assert result["ticket_id"] is None


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        (event_body(repository_id=999), "REPOSITORY_NOT_ALLOWED"),
        (event_body(sender_id=999), "ACTOR_NOT_ALLOWED"),
        (event_body(sender_id=0), "UNTRUSTED_ACTOR"),
        (event_body(sender_type="Bot"), "UNTRUSTED_ACTOR"),
        (event_body(sender_login="ghost"), "UNTRUSTED_ACTOR"),
        (event_body(label="another-label"), "LABEL_NOT_MATCHED"),
    ],
)
def test_denied_or_ignored_events_remain_queryable(
    database: DatabaseFixture, body: bytes, reason: str
) -> None:
    with TestClient(create_app(database.settings, database.engine)) as client:
        assert send(client, database, body, "denied").status_code == 202
        assert route_once(database.engine, database.settings)
        result = event_result(client, database, "denied")
        assert result["decision"]["reason_code"] == reason
        assert result["decision"]["permission_source"] == "not_checked"
        assert result["ticket_id"] is None
    with Session(database.engine) as session:
        assert count(session, Ticket) == 0


@pytest.mark.parametrize(
    ("available", "allowed", "outcome", "reason"),
    [
        (False, True, "blocked", "PERMISSION_UNAVAILABLE"),
        (True, False, "rejected", "PERMISSION_DENIED"),
    ],
)
def test_fake_permission_failures_are_queryable(
    database: DatabaseFixture,
    available: bool,
    allowed: bool,
    outcome: str,
    reason: str,
) -> None:
    with TestClient(create_app(database.settings, database.engine)) as client:
        assert (
            send(client, database, event_body(), "permission-failure").status_code
            == 202
        )
        provider = FakePermissionProvider(
            frozenset({1001}) if allowed else frozenset(),
            frozenset({2001}),
            available=available,
        )
        assert route_once(database.engine, database.settings, provider)
        result = event_result(client, database, "permission-failure")
        assert result["decision"]["outcome"] == outcome
        assert result["decision"]["reason_code"] == reason
        assert result["decision"]["permission_source"] == "fake"
        assert result["ticket_id"] is None


def test_committed_event_survives_lost_response(database: DatabaseFixture) -> None:
    body = event_body()
    app = create_app(database.settings, database.engine)

    class LostResponse:
        async def __call__(
            self, scope: dict, receive: object, send_message: object
        ) -> None:
            async def fail_before_response(message: dict) -> None:
                if (
                    scope["type"] == "http"
                    and scope["path"] == "/webhooks/github"
                    and message["type"] == "http.response.start"
                ):
                    raise ConnectionResetError("simulated lost response")
                await send_message(message)

            await app(scope, receive, fail_before_response)

    with TestClient(LostResponse()) as client, pytest.raises(ConnectionResetError):
        send(client, database, body, "lost-response")
    with Session(database.engine) as session:
        assert count(session, EventInbox) == 1
        assert count(session, Ticket) == 0

    with TestClient(create_app(database.settings, database.engine)) as client:
        response = send(client, database, body, "lost-response")
        assert response.status_code == 202
        assert response.json()["status"] == "duplicate"
        assert route_once(database.engine, database.settings)
    with Session(database.engine) as session:
        assert count(session, Ticket) == 1
        assert count(session, Assignment) == 1


def test_router_failure_rolls_back_ticket_and_recovers(
    database: DatabaseFixture,
) -> None:
    class InjectedFailure(Exception):
        pass

    with TestClient(create_app(database.settings, database.engine)) as client:
        assert send(client, database, event_body(), "fault").status_code == 202

    def fail_assignment(
        conn: object, cursor: object, statement: str, *args: object
    ) -> None:
        if statement.lstrip().upper().startswith("INSERT INTO ASSIGNMENT"):
            raise InjectedFailure()

    event.listen(database.engine, "before_cursor_execute", fail_assignment)
    try:
        with pytest.raises(InjectedFailure):
            route_once(database.engine, database.settings)
    finally:
        event.remove(database.engine, "before_cursor_execute", fail_assignment)
    with Session(database.engine) as session:
        assert count(session, Ticket) == 0
        assert count(session, Assignment) == 0
        assert count(session, DecisionRecord) == 0
        assert session.scalar(select(EventInbox.state)) == "pending"
    assert route_once(database.engine, database.settings)
    with Session(database.engine) as session:
        assert count(session, Ticket) == 1
        assert count(session, Assignment) == 1


def test_database_failure_never_acknowledges_and_recovery_works(
    database: DatabaseFixture,
) -> None:
    def fail_insert(
        conn: object, cursor: object, statement: str, *args: object
    ) -> None:
        if statement.lstrip().upper().startswith("INSERT INTO EVENT_INBOX"):
            raise OperationalError(
                "injected database failure", None, Exception("injected")
            )

    body = event_body()
    with TestClient(create_app(database.settings, database.engine)) as client:
        event.listen(database.engine, "before_cursor_execute", fail_insert)
        try:
            assert send(client, database, body, "database-error").status_code == 503
        finally:
            event.remove(database.engine, "before_cursor_execute", fail_insert)
        with Session(database.engine) as session:
            assert count(session, EventInbox) == 0
        assert send(client, database, body, "database-error").status_code == 202
        assert route_once(database.engine, database.settings)


def test_health_and_readiness_are_distinct(database: DatabaseFixture) -> None:
    missing_schema = DatabaseConfig(
        url=database.settings.database.url, schema="missing_phase1_schema"
    )
    engine = create_database_engine(missing_schema)
    try:
        with TestClient(
            create_app(replace(database.settings, database=missing_schema), engine)
        ) as client:
            assert client.get("/healthz").status_code == 200
            assert client.get("/readyz").status_code == 503
    finally:
        engine.dispose()


def test_readiness_rejects_multiple_migration_heads(database: DatabaseFixture) -> None:
    with database.engine.begin() as connection:
        connection.execute(
            text("INSERT INTO alembic_version (version_num) VALUES (:revision)"),
            {"revision": "unexpected_head"},
        )
    try:
        with TestClient(create_app(database.settings, database.engine)) as client:
            assert client.get("/healthz").status_code == 200
            assert client.get("/readyz").status_code == 503
    finally:
        with database.engine.begin() as connection:
            connection.execute(
                text("DELETE FROM alembic_version WHERE version_num = :revision"),
                {"revision": "unexpected_head"},
            )
