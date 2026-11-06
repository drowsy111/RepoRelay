from logging.config import fileConfig
from typing import Any

from alembic import context
from sqlalchemy.engine import Connection

from reporelay.config import DatabaseConfig
from reporelay.db import create_database_engine
from reporelay.models import Base

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)


def include_object(
    obj: Any, name: str | None, type_: str, reflected: bool, compare_to: Any
) -> bool:
    return not (type_ == "table" and reflected and name not in Base.metadata.tables)


def migrate(connection: Connection, schema: str) -> None:
    context.configure(
        connection=connection,
        target_metadata=Base.metadata,
        version_table_schema=schema,
        compare_type=True,
        include_object=include_object,
    )
    with context.begin_transaction():
        context.run_migrations()


if context.is_offline_mode():
    raise RuntimeError("RepoRelay migrations require an online PostgreSQL connection")

provided_connection = config.attributes.get("connection")
if provided_connection is not None:
    migrate(provided_connection, config.attributes["schema"])
else:
    database = DatabaseConfig.from_env()
    engine = create_database_engine(database)
    try:
        with engine.connect() as connection:
            migrate(connection, database.schema)
    finally:
        engine.dispose()
