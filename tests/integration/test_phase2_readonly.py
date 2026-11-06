from dataclasses import replace
from datetime import timedelta
from uuid import UUID

import pytest
from alembic import command
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

import reporelay.router as router_module
from reporelay.adapters import AuthorizationResult, Permission, SimulationPlan
from reporelay.api.app import create_app
from reporelay.config import PHASE2_PROFILE
from reporelay.domain import NormalizedEvent
from reporelay.management import manage_ticket
from reporelay.models import Assignment, EventInbox, Ticket
from reporelay.router import route_once
from reporelay.worker import (
    claim_next,
    complete_lease,
    process_once,
    recover_expired_once,
)
from tests.conftest import DatabaseFixture, _migration_config
from tests.helpers import operator_headers, phase2_body, send

pytestmark = pytest.mark.integration


class StaticAuthorization:
    def __init__(self, result: AuthorizationResult) -> None:
        self.result = result
        self.calls = 0

    def authorize(self, event: NormalizedEvent) -> AuthorizationResult:
        self.calls += 1
        return self.result


def allowed() -> StaticAuthorization:
    return StaticAuthorization(
        AuthorizationResult(Permission.ALLOWED, "AUTHORIZED_GITHUB")
    )


def event_details(client: TestClient, database: DatabaseFixture, delivery: str) -> dict:
    response = client.get(
        "/events",
        params={"source_id": database.settings.source_id, "delivery_id": delivery},
        headers=operator_headers(database),
    )
    assert response.status_code == 200
    return response.json()


def test_profiles_isolate_events_tickets_and_workers(
    database: DatabaseFixture, phase2_database: DatabaseFixture
) -> None:
    phase1 = DatabaseFixture(
        database.engine,
        replace(database.settings, source_id=phase2_database.settings.source_id),
        database.schema,
    )
    body = phase2_body()
    with (
        TestClient(create_app(phase1.settings, phase1.engine)) as simulated,
        TestClient(
            create_app(phase2_database.settings, phase2_database.engine)
        ) as real,
    ):
        assert send(simulated, phase1, body, "same-delivery").status_code == 202
        assert send(real, phase2_database, body, "same-delivery").status_code == 202
        assert route_once(phase1.engine, phase1.settings)
        assert not route_once(phase1.engine, phase1.settings)
        assert route_once(
            phase2_database.engine,
            phase2_database.settings,
            github_permissions=allowed(),
        )
        fake_event = event_details(simulated, phase1, "same-delivery")
        real_event = event_details(real, phase2_database, "same-delivery")
        fake_id, real_id = fake_event["ticket_id"], real_event["ticket_id"]
        assert fake_id != real_id
        assert fake_event["decision"]["permission_source"] == "fake"
        assert real_event["decision"]["permission_source"] == "github"
        assert real_event["simulation"] is False
        assert (
            simulated.get(
                f"/tickets/{real_id}", headers=operator_headers(phase1)
            ).status_code
            == 404
        )
        assert (
            real.get(
                f"/tickets/{fake_id}", headers=operator_headers(phase2_database)
            ).status_code
            == 404
        )
        assert (
            manage_ticket(
                phase1.engine,
                phase1.settings,
                UUID(real_id),
                "cancel",
                "wrong-profile",
                0,
            ).status_code
            == 404
        )
        other_settings = replace(phase2_database.settings, source_id="another-source")
        assert not process_once(phase2_database.engine, other_settings, "other-worker")
        with TestClient(create_app(other_settings, phase2_database.engine)) as other:
            assert (
                other.get(
                    f"/tickets/{real_id}",
                    headers=operator_headers(phase2_database),
                ).status_code
                == 404
            )

        assert process_once(phase1.engine, phase1.settings, "fake-worker")
        real_before = real.get(
            f"/tickets/{real_id}", headers=operator_headers(phase2_database)
        ).json()
        assert real_before["state"] == "queued"

        class NoModel:
            def plan(self, repository_id: int, issue_number: int) -> SimulationPlan:
                raise AssertionError(
                    "real shadow work must not invoke a simulated model"
                )

        assert process_once(
            phase2_database.engine,
            phase2_database.settings,
            "real-worker",
            model=NoModel(),
        )
        real_after = real.get(
            f"/tickets/{real_id}", headers=operator_headers(phase2_database)
        ).json()
        assert real_after["state"] == "blocked"
        assert real_after["reason_code"] == "REAL_EXECUTION_NOT_CONFIGURED"
        assert real_after["simulation"] is False
        assert real_after["planned_actions"] == []
        assert real_after["evidence"] == []
        fake_ticket = simulated.get(
            f"/tickets/{fake_id}", headers=operator_headers(phase1)
        ).json()
        assert fake_ticket["state"] == "shadow_completed"
        assert fake_ticket["evidence"][0]["status"] == "not_run"


def test_simulated_completion_cannot_finish_a_real_lease(
    phase2_database: DatabaseFixture,
) -> None:
    with TestClient(
        create_app(phase2_database.settings, phase2_database.engine)
    ) as client:
        assert send(client, phase2_database, phase2_body(), "real").status_code == 202
        assert route_once(
            phase2_database.engine,
            phase2_database.settings,
            github_permissions=allowed(),
        )
        lease = claim_next(
            phase2_database.engine, phase2_database.settings, "real-worker"
        )
        assert lease is not None
        assert not complete_lease(phase2_database.engine, lease, SimulationPlan())
        with phase2_database.engine.begin() as connection:
            connection.execute(
                update(Assignment)
                .where(Assignment.id == lease.assignment_id)
                .values(lease_expires_at=func.clock_timestamp() - timedelta(seconds=1))
            )
        assert recover_expired_once(phase2_database.engine, phase2_database.settings)
        ticket = client.get(
            f"/tickets/{lease.ticket_id}", headers=operator_headers(phase2_database)
        ).json()
        assert ticket["state"] == "blocked"
        assert ticket["reason_code"] == "REAL_EXECUTION_NOT_CONFIGURED"
        assert ticket["evidence"] == []


def test_authorization_releases_database_lock_and_serializes_installation(
    phase2_database: DatabaseFixture,
) -> None:
    with TestClient(
        create_app(phase2_database.settings, phase2_database.engine)
    ) as client:
        assert (
            send(client, phase2_database, phase2_body(42), "first").status_code == 202
        )
        assert (
            send(client, phase2_database, phase2_body(43), "second").status_code == 202
        )

        class InspectAuthorization:
            def authorize(self, event: NormalizedEvent) -> AuthorizationResult:
                with phase2_database.engine.begin() as connection:
                    row = connection.execute(
                        select(EventInbox)
                        .where(EventInbox.delivery_id == "first")
                        .with_for_update(nowait=True)
                    ).one()
                    assert row is not None
                assert not route_once(
                    phase2_database.engine,
                    phase2_database.settings,
                    github_permissions=allowed(),
                )
                return AuthorizationResult(Permission.ALLOWED, "AUTHORIZED_GITHUB")

        assert route_once(
            phase2_database.engine,
            phase2_database.settings,
            github_permissions=InspectAuthorization(),
        )
        assert (
            event_details(client, phase2_database, "first")["processing_state"]
            == "processed"
        )
        assert (
            event_details(client, phase2_database, "second")["processing_state"]
            == "pending"
        )


def test_expired_authorization_claim_cannot_commit(
    phase2_database: DatabaseFixture,
) -> None:
    with TestClient(
        create_app(phase2_database.settings, phase2_database.engine)
    ) as client:
        assert send(client, phase2_database, phase2_body(), "stale").status_code == 202

        class ExpiringAuthorization:
            def authorize(self, event: NormalizedEvent) -> AuthorizationResult:
                with phase2_database.engine.begin() as connection:
                    connection.execute(
                        update(EventInbox)
                        .where(EventInbox.delivery_id == "stale")
                        .values(
                            route_expires_at=func.clock_timestamp()
                            - timedelta(seconds=1)
                        )
                    )
                return AuthorizationResult(Permission.ALLOWED, "AUTHORIZED_GITHUB")

        assert route_once(
            phase2_database.engine,
            phase2_database.settings,
            github_permissions=ExpiringAuthorization(),
        )
        stale = event_details(client, phase2_database, "stale")
        assert stale["processing_state"] == "routing"
        assert stale["ticket_id"] is None
        assert route_once(
            phase2_database.engine,
            phase2_database.settings,
            github_permissions=allowed(),
        )
        current = event_details(client, phase2_database, "stale")
        assert current["processing_state"] == "processed"
        assert current["route_attempts"] == 2
        assert current["ticket_id"] is not None


def test_authorization_expiring_during_finalization_rolls_back(
    phase2_database: DatabaseFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    with TestClient(
        create_app(phase2_database.settings, phase2_database.engine)
    ) as client:
        assert (
            send(client, phase2_database, phase2_body(), "slow-finalize").status_code
            == 202
        )
        original_time = router_module._database_time
        calls = 0

        def clock_after_expiration(session: Session):
            nonlocal calls
            calls += 1
            current = original_time(session)
            return current + timedelta(days=1) if calls == 3 else current

        with monkeypatch.context() as patch:
            patch.setattr(router_module, "_database_time", clock_after_expiration)
            assert route_once(
                phase2_database.engine,
                phase2_database.settings,
                github_permissions=allowed(),
            )
        event = event_details(client, phase2_database, "slow-finalize")
        assert event["processing_state"] == "routing"
        assert event["ticket_id"] is None
        assert event["decision"] is None
        with Session(phase2_database.engine) as session:
            assert session.scalar(select(func.count()).select_from(Ticket)) == 0


def test_rate_limit_blocks_all_events_until_idempotent_retry(
    phase2_database: DatabaseFixture,
) -> None:
    settings = replace(phase2_database.settings, max_attempts=2)
    database = replace(phase2_database, settings=settings)
    other = replace(database, settings=replace(settings, source_id="another-source"))
    limited = StaticAuthorization(
        AuthorizationResult(Permission.UNAVAILABLE, "GITHUB_RATE_LIMITED", 120)
    )
    with (
        TestClient(create_app(settings, database.engine)) as client,
        TestClient(create_app(other.settings, other.engine)) as other_client,
    ):
        first_id = UUID(
            send(client, database, phase2_body(42), "first").json()["event_id"]
        )
        assert send(other_client, other, phase2_body(43), "second").status_code == 202
        assert route_once(database.engine, settings, github_permissions=limited)
        assert not route_once(
            database.engine, other.settings, github_permissions=limited
        )
        assert limited.calls == 1
        with database.engine.begin() as connection:
            connection.execute(
                update(EventInbox)
                .where(EventInbox.id == first_id)
                .values(
                    route_available_at=func.clock_timestamp() - timedelta(seconds=1)
                )
            )
        assert route_once(database.engine, settings, github_permissions=limited)
        blocked = event_details(client, database, "first")
        assert blocked["processing_state"] == "blocked"
        assert blocked["decision"]["reason_code"] == "GITHUB_RATE_LIMITED"
        assert not route_once(database.engine, settings, github_permissions=allowed())

        endpoint = f"/events/{first_id}/retry-authorization"
        auth = {**operator_headers(database), "Idempotency-Key": "retry-rate-limit"}
        wrong = client.post(endpoint, headers=auth, json={"expected_version": 0})
        assert wrong.status_code == 409
        auth["Idempotency-Key"] = "retry-after-recovery"
        payload = {"expected_version": blocked["route_version"]}
        retried = client.post(endpoint, headers=auth, json=payload)
        assert retried.status_code == 200
        assert (
            client.post(endpoint, headers=auth, json=payload).json() == retried.json()
        )
        assert (
            client.post(
                endpoint, headers=auth, json={"expected_version": 0}
            ).status_code
            == 409
        )
        assert not route_once(database.engine, settings, github_permissions=allowed())
        with database.engine.begin() as connection:
            connection.execute(
                update(EventInbox)
                .where(EventInbox.id == first_id)
                .values(
                    route_available_at=func.clock_timestamp() - timedelta(seconds=1)
                )
            )
        assert route_once(database.engine, other.settings, github_permissions=allowed())
        assert route_once(database.engine, settings, github_permissions=allowed())
        recovered = event_details(client, database, "first")
        assert recovered["decision"]["outcome"] == "accepted"
        assert "GITHUB_RATE_LIMITED" in {
            item["reason_code"] for item in recovered["audit"]
        }


def test_manual_retry_preserves_long_retry_after(
    phase2_database: DatabaseFixture,
) -> None:
    with TestClient(
        create_app(phase2_database.settings, phase2_database.engine)
    ) as client:
        event_id = send(client, phase2_database, phase2_body(), "long-limit").json()[
            "event_id"
        ]
        limited = StaticAuthorization(
            AuthorizationResult(
                Permission.UNAVAILABLE, "GITHUB_RATE_LIMITED", 172800, False
            )
        )
        assert route_once(
            phase2_database.engine, phase2_database.settings, github_permissions=limited
        )
        blocked = event_details(client, phase2_database, "long-limit")
        assert blocked["processing_state"] == "blocked"
        response = client.post(
            f"/events/{event_id}/retry-authorization",
            headers={
                **operator_headers(phase2_database),
                "Idempotency-Key": "long-retry",
            },
            json={"expected_version": blocked["route_version"]},
        )
        assert response.status_code == 200
        assert response.json()["route_available_at"] == blocked["route_available_at"]
        assert not route_once(
            phase2_database.engine,
            phase2_database.settings,
            github_permissions=allowed(),
        )


def test_downgrade_refuses_to_erase_real_profile_provenance(
    phase2_database: DatabaseFixture,
) -> None:
    with TestClient(
        create_app(phase2_database.settings, phase2_database.engine)
    ) as client:
        assert send(client, phase2_database, phase2_body(), "real").status_code == 202
    with (
        pytest.raises(RuntimeError, match="refusing to downgrade"),
        phase2_database.engine.begin() as connection,
    ):
        command.downgrade(
            _migration_config(connection, phase2_database.schema),
            "0004_permission_source",
        )
    with Session(phase2_database.engine) as session:
        assert session.scalar(select(EventInbox.execution_profile)) == PHASE2_PROFILE
        assert session.scalar(select(func.count()).select_from(Ticket)) == 0
