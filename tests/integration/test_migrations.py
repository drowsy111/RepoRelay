from uuid import uuid4

import pytest
from alembic import command
from sqlalchemy import inspect, text

from reporelay.db import SCHEMA_REVISION, database_ready
from reporelay.models import Base
from tests.conftest import DatabaseFixture, _migration_config

pytestmark = pytest.mark.integration


def test_fresh_schema_migrates_with_constraints(database: DatabaseFixture) -> None:
    inspector = inspect(database.engine)
    assert set(Base.metadata.tables).issubset(inspector.get_table_names())
    assert database_ready(database.engine)
    indexes = inspector.get_indexes("ticket")
    assert any(
        index["name"] == "uq_ticket_active_issue" and index["unique"]
        for index in indexes
    )
    assert any(
        constraint["name"] == "ck_decision_permission_source"
        for constraint in inspector.get_check_constraints("decision")
    )
    with database.engine.connect() as connection:
        revision = connection.exec_driver_sql(
            "SELECT version_num FROM alembic_version"
        ).scalar_one()
        command.check(_migration_config(connection, database.schema))
    assert revision == SCHEMA_REVISION


def test_existing_decisions_keep_unknown_permission_source_on_upgrade(
    database: DatabaseFixture,
) -> None:
    event_id = uuid4()
    with database.engine.begin() as connection:
        config = _migration_config(connection, database.schema)
        command.downgrade(config, "0003_retry_backoff")
        connection.execute(
            text(
                "INSERT INTO event_inbox "
                "(id, source_id, delivery_id, body_sha256, event_type, payload, state) "
                "VALUES (:id, 'local', 'legacy', :digest, 'issues', CAST('{}' AS jsonb), "
                "'processed')"
            ),
            {"id": event_id, "digest": "0" * 64},
        )
        connection.execute(
            text(
                "INSERT INTO decision (id, event_id, policy_version, outcome, reason_code) "
                "VALUES (:id, :event_id, 'phase1-v1', 'accepted', 'AUTHORIZED_SIMULATION')"
            ),
            {"id": uuid4(), "event_id": event_id},
        )
        command.upgrade(config, "head")
        source = connection.execute(
            text("SELECT permission_source FROM decision WHERE event_id = :event_id"),
            {"event_id": event_id},
        ).scalar_one()
    assert source == "unknown"


def test_phase_one_snapshots_and_evidence_survive_profile_migration(
    database: DatabaseFixture,
) -> None:
    event_id, ticket_id = uuid4(), uuid4()
    with database.engine.begin() as connection:
        config = _migration_config(connection, database.schema)
        command.downgrade(config, "0004_permission_source")
        connection.execute(
            text(
                "INSERT INTO event_inbox "
                "(id, source_id, delivery_id, body_sha256, event_type, payload, state) "
                "VALUES (:id, 'legacy-source', 'legacy', :digest, 'issues', "
                "CAST('{}' AS jsonb), 'processed')"
            ),
            {"id": event_id, "digest": "1" * 64},
        )
        connection.execute(
            text(
                "INSERT INTO issue_guard (repository_id, issue_number, generation) "
                "VALUES (1001, 42, 1)"
            )
        )
        connection.execute(
            text(
                "INSERT INTO ticket "
                "(id, repository_id, issue_number, generation, state, mode, version, "
                "run_number, lease_sequence) VALUES (:id, 1001, 42, 1, 'shadow_completed', "
                "'shadow', 2, 1, 1)"
            ),
            {"id": ticket_id},
        )
        connection.execute(
            text(
                "INSERT INTO mandate (ticket_id, event_id, actor_id, policy_version, mode, snapshot) "
                "VALUES (:ticket_id, :event_id, 2001, 'phase1-v1', 'shadow', "
                "CAST(:snapshot AS jsonb))"
            ),
            {
                "ticket_id": ticket_id,
                "event_id": event_id,
                "snapshot": '{"authorization":{"simulation":true}}',
            },
        )
        connection.execute(
            text(
                "INSERT INTO evidence (id, ticket_id, kind, status, exit_code) "
                "VALUES (:id, :ticket_id, 'test', 'not_run', NULL)"
            ),
            {"id": uuid4(), "ticket_id": ticket_id},
        )
        command.upgrade(config, "head")
        record = connection.execute(
            text(
                "SELECT ticket.execution_profile, ticket.source_id, mandate.snapshot, "
                "evidence.status, evidence.exit_code FROM ticket "
                "JOIN mandate ON mandate.ticket_id = ticket.id "
                "JOIN evidence ON evidence.ticket_id = ticket.id WHERE ticket.id = :id"
            ),
            {"id": ticket_id},
        ).one()
    assert record.execution_profile == "phase1_simulation"
    assert record.source_id == "legacy-source"
    assert record.snapshot == {"authorization": {"simulation": True}}
    assert record.status == "not_run"
    assert record.exit_code is None
