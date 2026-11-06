import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from threading import Barrier, Event
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import reporelay.worker as worker_module
from reporelay.adapters import FakePermissionProvider, SimulationFailed, SimulationPlan
from reporelay.api.app import create_app
from reporelay.management import ManagementResult, manage_ticket
from reporelay.models import Assignment, AuditRecord, IssueGuard, Ticket
from reporelay.router import route_once
from reporelay.worker import (
    Lease,
    claim_next,
    complete_lease,
    process_once,
    recover_expired_once,
    renew_lease,
)
from tests.conftest import DatabaseFixture
from tests.helpers import event_body, operator_headers, send

pytestmark = pytest.mark.integration


def queue_ticket(
    client: TestClient, database: DatabaseFixture, issue_number: int
) -> UUID:
    delivery = f"issue-{issue_number}"
    assert (
        send(
            client, database, event_body(issue_number=issue_number), delivery
        ).status_code
        == 202
    )
    assert route_once(database.engine, database.settings)
    response = client.get(
        "/events",
        params={"source_id": database.settings.source_id, "delivery_id": delivery},
        headers=operator_headers(database),
    )
    assert response.status_code == 200
    return UUID(response.json()["ticket_id"])


def get_ticket(client: TestClient, database: DatabaseFixture, ticket_id: UUID) -> dict:
    response = client.get(f"/tickets/{ticket_id}", headers=operator_headers(database))
    assert response.status_code == 200
    return response.json()


def expire(database: DatabaseFixture, lease: Lease) -> None:
    with database.engine.begin() as connection:
        connection.execute(
            update(Assignment)
            .where(Assignment.id == lease.assignment_id)
            .values(lease_expires_at=func.clock_timestamp() - timedelta(seconds=1))
        )


def release_backoff(database: DatabaseFixture, ticket_id: UUID) -> None:
    with database.engine.begin() as connection:
        connection.execute(
            update(Assignment)
            .where(Assignment.ticket_id == ticket_id, Assignment.state == "queued")
            .values(available_at=func.clock_timestamp() - timedelta(seconds=1))
        )


class FailingModel:
    def plan(self, repository_id: int, issue_number: int) -> SimulationPlan:
        raise SimulationFailed("untrusted detail must not be stored")


def test_workers_claim_distinct_tasks_and_one_lease_per_assignment(
    database: DatabaseFixture,
) -> None:
    with TestClient(create_app(database.settings, database.engine)) as client:
        tickets = {queue_ticket(client, database, 1), queue_ticket(client, database, 2)}
        with ThreadPoolExecutor(max_workers=2) as pool:
            leases = list(
                pool.map(
                    lambda number: claim_next(
                        database.engine, database.settings, f"worker-{number}"
                    ),
                    range(2),
                )
            )
        assert all(lease is not None for lease in leases)
        assert {lease.ticket_id for lease in leases if lease is not None} == tickets
        assert len({lease.assignment_id for lease in leases if lease is not None}) == 2
        assert claim_next(database.engine, database.settings, "worker-extra") is None

        third_ticket = queue_ticket(client, database, 3)
        with ThreadPoolExecutor(max_workers=2) as pool:
            contenders = list(
                pool.map(
                    lambda number: claim_next(
                        database.engine, database.settings, f"contender-{number}"
                    ),
                    range(2),
                )
            )
        assert len([lease for lease in contenders if lease is not None]) == 1
        assert (
            next(lease for lease in contenders if lease is not None).ticket_id
            == third_ticket
        )


def test_expired_lease_is_fenced_and_recovered(database: DatabaseFixture) -> None:
    with TestClient(create_app(database.settings, database.engine)) as client:
        ticket_id = queue_ticket(client, database, 42)
        old = claim_next(database.engine, database.settings, "old-worker")
        assert old is not None
        assert renew_lease(database.engine, database.settings, old)
        expire(database, old)
        assert not renew_lease(database.engine, database.settings, old)
        assert not complete_lease(database.engine, old, SimulationPlan())
        assert recover_expired_once(database.engine, database.settings)
        with Session(database.engine) as session:
            delayed = session.scalar(
                select(Assignment).where(
                    Assignment.ticket_id == ticket_id, Assignment.state == "queued"
                )
            )
            assert delayed is not None
            assert delayed.available_at > delayed.created_at
        release_backoff(database, ticket_id)
        new = claim_next(database.engine, database.settings, "new-worker")
        assert new is not None
        assert new.token > old.token
        assert not complete_lease(database.engine, old, SimulationPlan())
        assert complete_lease(database.engine, new, SimulationPlan())
        ticket = get_ticket(client, database, ticket_id)
        assert ticket["state"] == "shadow_completed"
        assert ticket["pull_request"] is None
        assert ticket["planned_actions"] == [
            {"kind": "create_pull_request", "status": "planned"}
        ]
        assert ticket["evidence"] == [
            {"kind": "test", "status": "not_run", "exit_code": None}
        ]


def test_lease_recovery_is_bounded_and_manual_retry_starts_new_run(
    database: DatabaseFixture,
) -> None:
    with TestClient(create_app(database.settings, database.engine)) as client:
        ticket_id = queue_ticket(client, database, 42)
        for attempt in range(database.settings.max_attempts):
            lease = claim_next(database.engine, database.settings, f"worker-{attempt}")
            assert lease is not None
            expire(database, lease)
            assert recover_expired_once(database.engine, database.settings)
            if attempt + 1 < database.settings.max_attempts:
                release_backoff(database, ticket_id)
        assert not recover_expired_once(database.engine, database.settings)
        assert claim_next(database.engine, database.settings, "unused-worker") is None
        ticket = get_ticket(client, database, ticket_id)
        assert ticket["state"] == "failed"
        assert ticket["reason_code"] == "LEASE_ATTEMPTS_EXHAUSTED"
        headers = {**operator_headers(database), "Idempotency-Key": "retry-expired"}
        response = client.post(
            f"/tickets/{ticket_id}/retry",
            headers=headers,
            json={"expected_version": ticket["version"]},
        )
        assert response.status_code == 200
        assert response.json()["run_number"] == 2
        assert process_once(database.engine, database.settings, "manual-retry")
        assert get_ticket(client, database, ticket_id)["state"] == "shadow_completed"
    with Session(database.engine) as session:
        assignments = session.scalars(
            select(Assignment)
            .where(Assignment.ticket_id == ticket_id)
            .order_by(Assignment.run_number, Assignment.attempt_number)
        ).all()
        assert [(a.run_number, a.attempt_number) for a in assignments] == [
            (1, 1),
            (1, 2),
            (1, 3),
            (2, 1),
        ]


def test_worker_heartbeats_during_simulated_work(
    database: DatabaseFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = replace(database.settings, lease_seconds=4, heartbeat_seconds=1)
    renewed = Event()
    original = worker_module.renew_lease

    def observe_renewal(*args: object) -> bool:
        result = original(*args)
        renewed.set()
        return result

    class WaitingModel:
        def plan(self, repository_id: int, issue_number: int) -> SimulationPlan:
            if not renewed.wait(3):
                raise SimulationFailed("heartbeat did not run")
            return SimulationPlan()

    monkeypatch.setattr(worker_module, "renew_lease", observe_renewal)
    with TestClient(create_app(settings, database.engine)) as client:
        ticket_id = queue_ticket(client, database, 42)
        assert process_once(
            database.engine, settings, "heartbeat-worker", WaitingModel()
        )
        assert renewed.is_set()
        assert get_ticket(client, database, ticket_id)["state"] == "shadow_completed"


def test_unexpected_heartbeat_failure_discards_the_result(
    database: DatabaseFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = replace(database.settings, lease_seconds=4, heartbeat_seconds=1)
    attempted = Event()
    errors = []

    def broken_heartbeat(*args: object) -> bool:
        attempted.set()
        raise RuntimeError("injected heartbeat failure")

    class WaitingModel:
        def plan(self, repository_id: int, issue_number: int) -> SimulationPlan:
            if not attempted.wait(3):
                raise SimulationFailed("heartbeat did not run")
            return SimulationPlan()

    monkeypatch.setattr(worker_module, "renew_lease", broken_heartbeat)
    monkeypatch.setattr(
        threading, "excepthook", lambda args: errors.append(args.exc_type)
    )
    with TestClient(create_app(settings, database.engine)) as client:
        ticket_id = queue_ticket(client, database, 42)
        assert process_once(
            database.engine, settings, "heartbeat-failure", WaitingModel()
        )
        ticket = get_ticket(client, database, ticket_id)
        assert ticket["state"] == "running"
        assert ticket["planned_actions"] == []
        assert errors == [RuntimeError]


def test_failure_retry_is_authenticated_audited_and_idempotent(
    database: DatabaseFixture,
) -> None:
    with TestClient(create_app(database.settings, database.engine)) as client:
        ticket_id = queue_ticket(client, database, 42)
        assert process_once(
            database.engine, database.settings, "failing-worker", FailingModel()
        )
        failed = get_ticket(client, database, ticket_id)
        assert failed["state"] == "failed"
        assert failed["reason_code"] == "SIMULATION_FAILED"
        assert "untrusted detail" not in str(failed)
        path = f"/tickets/{ticket_id}/retry"
        payload = {"expected_version": failed["version"]}
        assert client.post(path, json=payload).status_code == 401
        assert (
            client.post(
                path, json=payload, headers=operator_headers(database)
            ).status_code
            == 400
        )
        retry_headers = {**operator_headers(database), "Idempotency-Key": "retry-one"}
        first = client.post(path, json=payload, headers=retry_headers)
        second = client.post(path, json=payload, headers=retry_headers)
        conflict = client.post(
            path,
            json={"expected_version": failed["version"] + 1},
            headers=retry_headers,
        )
        assert first.status_code == second.status_code == 200
        assert first.json() == second.json()
        assert conflict.status_code == 409
        assert first.json()["run_number"] == 2
        assert process_once(database.engine, database.settings, "retry-worker")
        complete = get_ticket(client, database, ticket_id)
        assert complete["state"] == "shadow_completed"
        audit = client.get(
            f"/tickets/{ticket_id}/audit", headers=operator_headers(database)
        )
        assert audit.status_code == 200
        assert "RETRY_AUTHORIZED" in str(audit.json())
        assert database.settings.operator_token.decode() not in str(audit.json())
    with Session(database.engine) as session:
        assert (
            session.scalar(
                select(func.count())
                .select_from(Assignment)
                .where(Assignment.ticket_id == ticket_id)
            )
            == 2
        )
        assert (
            session.scalar(
                select(func.count())
                .select_from(AuditRecord)
                .where(
                    AuditRecord.ticket_id == ticket_id,
                    AuditRecord.reason_code == "RETRY_AUTHORIZED",
                )
            )
            == 1
        )


def test_concurrent_retries_with_same_key_create_only_one_assignment(
    database: DatabaseFixture,
) -> None:
    with TestClient(create_app(database.settings, database.engine)) as client:
        ticket_id = queue_ticket(client, database, 42)
        assert process_once(database.engine, database.settings, "fail", FailingModel())
        version = get_ticket(client, database, ticket_id)["version"]
        headers = {**operator_headers(database), "Idempotency-Key": "concurrent-retry"}
        with ThreadPoolExecutor(max_workers=10) as pool:
            responses = list(
                pool.map(
                    lambda _: client.post(
                        f"/tickets/{ticket_id}/retry",
                        headers=headers,
                        json={"expected_version": version},
                    ),
                    range(10),
                )
            )
        assert all(response.status_code == 200 for response in responses)
        assert all(response.json() == responses[0].json() for response in responses)
    with Session(database.engine) as session:
        assert (
            session.scalar(
                select(func.count())
                .select_from(Assignment)
                .where(Assignment.ticket_id == ticket_id)
            )
            == 2
        )


def test_cancellation_fences_running_worker_and_checks_version(
    database: DatabaseFixture,
) -> None:
    with TestClient(create_app(database.settings, database.engine)) as client:
        ticket_id = queue_ticket(client, database, 42)
        lease = claim_next(database.engine, database.settings, "cancelled-worker")
        assert lease is not None
        running = get_ticket(client, database, ticket_id)
        path = f"/tickets/{ticket_id}/cancel"
        auth = operator_headers(database)
        bad_version = client.post(
            path,
            headers={**auth, "Idempotency-Key": "wrong-version"},
            json={"expected_version": running["version"] - 1},
        )
        assert bad_version.status_code == 409
        headers = {**auth, "Idempotency-Key": "cancel-one"}
        payload = {"expected_version": running["version"]}
        first = client.post(path, headers=headers, json=payload)
        second = client.post(path, headers=headers, json=payload)
        assert first.status_code == 200
        assert first.json() == second.json()
        assert first.json()["state"] == "cancelled"
        assert not renew_lease(database.engine, database.settings, lease)
        assert not complete_lease(database.engine, lease, SimulationPlan())
        assert get_ticket(client, database, ticket_id)["planned_actions"] == []
        assert client.get(f"/tickets/{uuid4()}", headers=auth).status_code == 404
        assert client.get(f"/tickets/{ticket_id}").status_code == 401


def test_retry_rechecks_current_simulated_policy(database: DatabaseFixture) -> None:
    with TestClient(create_app(database.settings, database.engine)) as client:
        ticket_id = queue_ticket(client, database, 42)
        unavailable = FakePermissionProvider(
            frozenset({1001}), frozenset({2001}), available=False
        )
        assert process_once(
            database.engine, database.settings, "blocked", permissions=unavailable
        )
        blocked = get_ticket(client, database, ticket_id)
        assert blocked["state"] == "blocked"
        assert blocked["reason_code"] == "PERMISSION_UNAVAILABLE"
        changed_settings = replace(database.settings, allowed_user_ids=frozenset())
        denied = manage_ticket(
            database.engine,
            changed_settings,
            ticket_id,
            "retry",
            "denied-retry",
            blocked["version"],
        )
        assert denied.status_code == 403
        assert get_ticket(client, database, ticket_id)["state"] == "blocked"
        allowed = client.post(
            f"/tickets/{ticket_id}/retry",
            headers={**operator_headers(database), "Idempotency-Key": "allowed-retry"},
            json={"expected_version": blocked["version"]},
        )
        assert allowed.status_code == 200


def test_retry_rejects_another_active_ticket_for_the_same_issue(
    database: DatabaseFixture,
) -> None:
    with TestClient(create_app(database.settings, database.engine)) as client:
        original_id = queue_ticket(client, database, 42)
        assert process_once(database.engine, database.settings, "fail", FailingModel())
        failed = get_ticket(client, database, original_id)
        with Session(database.engine) as session, session.begin():
            guard = session.get_one(
                IssueGuard, (database.settings.execution_profile, 1001, 42)
            )
            guard.generation = 2
            other_id = uuid4()
            session.add(
                Ticket(
                    id=other_id,
                    repository_id=1001,
                    issue_number=42,
                    generation=2,
                    state="queued",
                    mode="shadow",
                    version=0,
                    run_number=1,
                    lease_sequence=0,
                )
            )
            session.flush()
            session.add(
                Assignment(
                    ticket_id=other_id,
                    run_number=1,
                    attempt_number=1,
                    state="queued",
                    lease_token=0,
                )
            )
        response = client.post(
            f"/tickets/{original_id}/retry",
            headers={
                **operator_headers(database),
                "Idempotency-Key": "active-ticket-retry",
            },
            json={"expected_version": failed["version"]},
        )
        assert response.status_code == 409
        assert get_ticket(client, database, original_id)["state"] == "failed"
        audit = client.get(
            f"/tickets/{original_id}/audit", headers=operator_headers(database)
        ).json()
        assert any(record["reason_code"] == "ACTIVE_TICKET" for record in audit)


def test_concurrent_claim_and_cancel_do_not_deadlock(database: DatabaseFixture) -> None:
    with TestClient(create_app(database.settings, database.engine)) as client:
        ticket_id = queue_ticket(client, database, 42)
        barrier = Barrier(2)

        def claim() -> Lease | None:
            barrier.wait()
            return claim_next(database.engine, database.settings, "racing-worker")

        def cancel() -> ManagementResult:
            barrier.wait()
            return manage_ticket(
                database.engine,
                database.settings,
                ticket_id,
                "cancel",
                "race-cancel",
                0,
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            claimed = pool.submit(claim)
            cancelled = pool.submit(cancel)
            lease = claimed.result(timeout=8)
            result = cancelled.result(timeout=8)
        if result.status_code == 200:
            assert lease is None
            assert get_ticket(client, database, ticket_id)["state"] == "cancelled"
        else:
            assert result.status_code == 409
            assert lease is not None
            assert get_ticket(client, database, ticket_id)["state"] == "running"


def test_database_rejects_multiple_active_assignments(
    database: DatabaseFixture,
) -> None:
    with TestClient(create_app(database.settings, database.engine)) as client:
        ticket_id = queue_ticket(client, database, 42)
    with (
        pytest.raises(IntegrityError),
        Session(database.engine) as session,
        session.begin(),
    ):
        session.add(
            Assignment(
                ticket_id=ticket_id,
                run_number=1,
                attempt_number=2,
                state="queued",
                lease_token=0,
            )
        )
        session.flush()
    with Session(database.engine) as session:
        assert (
            session.scalar(
                select(func.count())
                .select_from(Assignment)
                .where(Assignment.ticket_id == ticket_id)
            )
            == 1
        )
