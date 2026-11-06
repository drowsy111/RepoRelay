from __future__ import annotations

import os
from dataclasses import dataclass, replace
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import delete, text
from sqlalchemy.engine import Engine

from reporelay.config import PHASE2_PROFILE, DatabaseConfig, Settings
from reporelay.db import create_database_engine
from reporelay.models import (
    Assignment,
    AuditRecord,
    DecisionRecord,
    EventFingerprint,
    EventInbox,
    EventManagementRequest,
    Evidence,
    IssueGuard,
    ManagementRequest,
    Mandate,
    Operation,
    Ticket,
)

ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class DatabaseFixture:
    engine: Engine
    settings: Settings
    schema: str


def _migration_config(connection: object, schema: str) -> Config:
    config = Config(str(ROOT / "alembic.ini"))
    config.attributes["connection"] = connection
    config.attributes["schema"] = schema
    return config


@pytest.fixture(scope="session")
def test_database_config() -> DatabaseConfig:
    if os.environ.get("REPORELAY_TEST_DATABASE_ACK") != "isolated":
        pytest.fail(
            "Set REPORELAY_TEST_DATABASE_ACK=isolated and configure a dedicated PostgreSQL "
            "test database; database tests must not be skipped."
        )
    env = {
        "DATABASE_URL": os.environ.get("REPORELAY_TEST_DATABASE_URL", ""),
        "DATABASE_PASSWORD_FILE": os.environ.get(
            "REPORELAY_TEST_DATABASE_PASSWORD_FILE", ""
        ),
        "REPORELAY_DATABASE_SCHEMA": "public",
    }
    return DatabaseConfig.from_env(env)


@pytest.fixture
def database(test_database_config: DatabaseConfig) -> DatabaseFixture:
    bootstrap_engine = create_database_engine(test_database_config)
    schema = f"reporelay_phase1_test_{uuid4().hex}"
    created = False
    migrated = False
    engine: Engine | None = None
    try:
        with bootstrap_engine.begin() as connection:
            row = connection.execute(
                text(
                    "SELECT current_database(), current_user, rolsuper, rolcreatedb, "
                    "rolcreaterole, current_setting('server_version_num')::integer "
                    "FROM pg_roles WHERE rolname = current_user"
                )
            ).one()
            if row.rolsuper or row.rolcreatedb or row.rolcreaterole:
                raise RuntimeError(
                    "integration tests require a non-administrative database role"
                )
            if row.current_database in {"postgres", "template0", "template1"}:
                raise RuntimeError("integration tests require a dedicated database")
            if not 160000 <= row.current_setting < 170000:
                raise RuntimeError("phase-one acceptance requires PostgreSQL 16")
            connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
            created = True

        config = DatabaseConfig(url=test_database_config.url, schema=schema)
        engine = create_database_engine(config)
        with engine.begin() as connection:
            command.upgrade(_migration_config(connection, schema), "head")
        migrated = True
        settings = Settings(
            database=config,
            webhook_secret=b"It's a Secret to Everybody",
            operator_token=b"phase-one-test-operator-token",
            allowed_repository_ids=frozenset({1001}),
            allowed_user_ids=frozenset({2001}),
        )
        yield DatabaseFixture(engine=engine, settings=settings, schema=schema)
    finally:
        if created:
            if engine is not None and migrated:
                with engine.begin() as connection:
                    owner = connection.execute(
                        text(
                            "SELECT pg_get_userbyid(nspowner) = current_user "
                            "FROM pg_namespace WHERE nspname = :schema"
                        ),
                        {"schema": schema},
                    ).scalar_one()
                    if not owner:
                        raise RuntimeError(
                            "refusing to clean up a schema owned by another role"
                        )
                    foreign_relations = connection.execute(
                        text(
                            "SELECT count(*) FROM pg_class c "
                            "JOIN pg_namespace n ON n.oid = c.relnamespace "
                            "WHERE n.nspname = :schema "
                            "AND pg_get_userbyid(c.relowner) <> current_user"
                        ),
                        {"schema": schema},
                    ).scalar_one()
                    if foreign_relations:
                        raise RuntimeError(
                            "refusing to clean up objects owned by another role"
                        )
                    command.downgrade(_migration_config(connection, schema), "base")
                    connection.exec_driver_sql(
                        f'DROP TABLE IF EXISTS "{schema}".alembic_version'
                    )
            with bootstrap_engine.begin() as connection:
                connection.exec_driver_sql(f'DROP SCHEMA "{schema}" RESTRICT')
        if engine is not None:
            engine.dispose()
        bootstrap_engine.dispose()


@pytest.fixture
def phase2_database(database: DatabaseFixture, tmp_path: Path) -> DatabaseFixture:
    token_file = tmp_path / "installation-token"
    token_file.write_text("synthetic-installation-token", encoding="ascii")
    token_file.chmod(0o600)
    settings = replace(
        database.settings,
        execution_profile=PHASE2_PROFILE,
        source_id="phase2-test",
        github_backend="github_readonly",
        model_backend="disabled",
        github_installation_id=3001,
        github_repository_owner="example-owner",
        github_repository_name="example-repo",
        github_installation_token_file=str(token_file),
        github_token_read_only_attested=True,
    )
    yield DatabaseFixture(database.engine, settings, database.schema)
    with database.engine.begin() as connection:
        owner = connection.execute(
            text(
                "SELECT current_schema() = :schema AND pg_get_userbyid(nspowner) = current_user "
                "FROM pg_namespace WHERE nspname = :schema"
            ),
            {"schema": database.schema},
        ).scalar_one()
        if not owner:
            raise RuntimeError("refusing to clean up a schema owned by another role")
        foreign_relations = connection.execute(
            text(
                "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = :schema AND pg_get_userbyid(c.relowner) <> current_user"
            ),
            {"schema": database.schema},
        ).scalar_one()
        if foreign_relations:
            raise RuntimeError("refusing to clean up objects owned by another role")
        for model in (
            AuditRecord,
            EventManagementRequest,
            ManagementRequest,
            Evidence,
            Operation,
            Assignment,
            Mandate,
            DecisionRecord,
            EventFingerprint,
            Ticket,
            EventInbox,
            IssueGuard,
        ):
            connection.execute(delete(model))
