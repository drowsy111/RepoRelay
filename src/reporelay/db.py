from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from reporelay.config import DatabaseConfig

SCHEMA_REVISION = "0010_pr_evidence_validity"


def create_database_engine(config: DatabaseConfig) -> Engine:
    return create_engine(
        config.url,
        connect_args={
            "connect_timeout": 3,
            "options": f"-csearch_path={config.schema} -cstatement_timeout=5000",
        },
        pool_pre_ping=True,
        pool_timeout=3,
        pool_size=10,
        max_overflow=10,
        hide_parameters=True,
    )


def session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, expire_on_commit=False)


def database_ready(engine: Engine) -> bool:
    with engine.connect() as connection:
        versions: tuple[str, ...] = tuple(
            connection.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalars()
        )
    return versions == (SCHEMA_REVISION,)
