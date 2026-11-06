import os
import platform
import socket
import time
from collections.abc import Callable
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from reporelay.adapters import SimulationFailed, SimulationPlan
from reporelay.api.app import create_app
from reporelay.models import EventInbox, Ticket
from reporelay.router import route_once
from reporelay.worker import process_once
from tests.conftest import DatabaseFixture
from tests.helpers import event_body, operator_headers, send

pytestmark = pytest.mark.e2e


class FailingModel:
    def plan(self, repository_id: int, issue_number: int) -> SimulationPlan:
        raise SimulationFailed()


def test_shadow_flow_never_calls_external_services(
    database: DatabaseFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    original_connect = socket.socket.connect
    external_attempts: list[object] = []

    def guarded_connect(sock: socket.socket, address: object) -> None:
        if sock.family in {socket.AF_INET, socket.AF_INET6} and (
            not isinstance(address, tuple) or address[0] not in {"127.0.0.1", "::1"}
        ):
            external_attempts.append(address)
            raise AssertionError("external network connection attempted")
        original_connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    with TestClient(create_app(database.settings, database.engine)) as client:
        assert client.get("/readyz").status_code == 200
        assert (
            send(
                client, database, event_body(issue_number=42), "successful"
            ).status_code
            == 202
        )
        assert route_once(database.engine, database.settings)
        event = client.get(
            "/events",
            params={
                "source_id": database.settings.source_id,
                "delivery_id": "successful",
            },
            headers=operator_headers(database),
        ).json()
        ticket_id = UUID(event["ticket_id"])
        assert process_once(database.engine, database.settings, "successful-worker")
        result = client.get(
            f"/tickets/{ticket_id}", headers=operator_headers(database)
        ).json()
        assert result["state"] == "shadow_completed"
        assert result["simulation"] is True
        assert result["pull_request"] is None
        assert result["planned_actions"][0]["status"] == "planned"
        assert result["evidence"][0] == {
            "kind": "test",
            "status": "not_run",
            "exit_code": None,
        }

        different_body = event_body(
            issue_number=42, text="新的签名正文，仍是同一个 Issue"
        )
        assert (
            send(client, database, different_body, "finished-issue").status_code == 202
        )
        assert route_once(database.engine, database.settings)
        ignored = client.get(
            "/events",
            params={
                "source_id": database.settings.source_id,
                "delivery_id": "finished-issue",
            },
            headers=operator_headers(database),
        ).json()
        assert ignored["decision"]["reason_code"] == "ISSUE_ALREADY_HANDLED"
        assert ignored["ticket_id"] is None

        assert (
            send(client, database, event_body(issue_number=43), "failed").status_code
            == 202
        )
        assert route_once(database.engine, database.settings)
        failed_event = client.get(
            "/events",
            params={"source_id": database.settings.source_id, "delivery_id": "failed"},
            headers=operator_headers(database),
        ).json()
        failed_id = UUID(failed_event["ticket_id"])
        assert process_once(
            database.engine, database.settings, "failing-worker", FailingModel()
        )
        failed = client.get(
            f"/tickets/{failed_id}", headers=operator_headers(database)
        ).json()
        assert failed["state"] == "failed"
        retry = client.post(
            f"/tickets/{failed_id}/retry",
            headers={**operator_headers(database), "Idempotency-Key": "e2e-retry"},
            json={"expected_version": failed["version"]},
        )
        assert retry.status_code == 200
        assert process_once(database.engine, database.settings, "retry-worker")
        retried = client.get(
            f"/tickets/{failed_id}", headers=operator_headers(database)
        ).json()
        assert retried["state"] == "shadow_completed"
        assert retried["pull_request"] is None
        assert retried["evidence"][0]["exit_code"] is None
    assert external_attempts == []
    with Session(database.engine) as session:
        assert session.scalar(select(func.count()).select_from(Ticket)) == 2


def test_one_hundred_distinct_events_are_acknowledged_within_ten_seconds(
    database: DatabaseFixture, record_property: Callable[[str, object], None]
) -> None:
    with database.engine.connect() as connection:
        postgres_version = connection.exec_driver_sql(
            "SHOW server_version"
        ).scalar_one()
        postgres_config = (
            connection.execute(
                text(
                    "SELECT current_setting('max_connections') AS max_connections, "
                    "current_setting('shared_buffers') AS shared_buffers, "
                    "current_setting('fsync') AS fsync, "
                    "current_setting('synchronous_commit') AS synchronous_commit"
                )
            )
            .mappings()
            .one()
        )
    durations = []
    with TestClient(create_app(database.settings, database.engine)) as client:
        for number in range(100):
            body = event_body(
                issue_number=1000 + number, text=f"synthetic event {number}"
            )
            start = time.monotonic()
            response = send(client, database, body, f"performance-{number}")
            durations.append(time.monotonic() - start)
            assert response.status_code == 202
    assert max(durations) < 10
    with Session(database.engine) as session:
        assert session.scalar(select(func.count()).select_from(EventInbox)) == 100
    record_property("platform", platform.platform())
    record_property("architecture", platform.machine())
    record_property("python", platform.python_version())
    record_property("cpu_count", os.cpu_count())
    record_property("postgresql", postgres_version)
    for name, value in postgres_config.items():
        record_property(f"postgresql_{name}", value)
    record_property("database_connection", "loopback, dedicated PostgreSQL schema")
    record_property("request_count", len(durations))
    record_property("max_request_seconds", max(durations))
