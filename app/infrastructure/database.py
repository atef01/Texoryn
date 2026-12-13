"""Relational database engines and SQLAlchemy session lifecycle."""

from pathlib import Path
from typing import Any

from sqlalchemy import URL, Engine, create_engine, event, inspect
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.persistence.contracts import DatabaseProvider


class PostgreSQLDatabase(DatabaseProvider):
    """Process-owned PostgreSQL engine and session factory."""

    def __init__(self, settings: Settings) -> None:
        if settings.database_url is None:
            raise RuntimeError("PostgreSQL connection URL is not configured")
        url = settings.database_url.get_secret_value()
        if url.startswith("postgresql://"):
            url = "postgresql+psycopg://" + url.removeprefix("postgresql://")
        self.engine = create_engine(
            url,
            pool_pre_ping=True,
            pool_size=5,
            max_overflow=10,
            pool_timeout=30,
            connect_args={"connect_timeout": 10},
        )
        try:
            self.sessions = create_session_factory(self.engine)
        except BaseException:
            self.engine.dispose()
            raise

    def check_connection(self) -> None:
        try:
            with self.engine.begin() as connection:
                connection.exec_driver_sql("SET LOCAL statement_timeout = 500")
                connection.exec_driver_sql("SELECT 1")
        except SQLAlchemyError:
            raise RuntimeError("database connection failed") from None

    def check_application_schema(self) -> bool:
        required_tables = {"documents", "document_pages", "processing_jobs"}
        try:
            with self.engine.begin() as connection:
                connection.exec_driver_sql("SET LOCAL statement_timeout = 500")
                found = set(inspect(connection).get_table_names())
        except SQLAlchemyError:
            raise RuntimeError("database schema check failed") from None
        return required_tables <= found

    def verify_processing_schema(self) -> None:
        verify_processing_schema(self.engine)

    def close(self) -> None:
        dispose_database_engine(self.engine)


class SQLiteDatabase(DatabaseProvider):
    """Process-owned SQLite engine and session factory."""

    def __init__(self, settings: Settings) -> None:
        if settings.database_path is None:
            raise RuntimeError("database path is not configured")
        self.engine = create_database_engine(settings.database_path)
        try:
            self.sessions = create_session_factory(self.engine)
        except BaseException:
            self.engine.dispose()
            raise

    def check_connection(self) -> None:
        with self.engine.connect() as connection:
            connection.exec_driver_sql("SELECT 1")

    def check_application_schema(self) -> bool:
        required_tables = {"documents", "document_pages", "processing_jobs"}
        with self.engine.connect() as connection:
            found = set(
                connection.exec_driver_sql(
                    "SELECT name FROM sqlite_master "
                    "WHERE type = 'table' AND name IN "
                    "('documents', 'document_pages', 'processing_jobs')"
                ).scalars()
            )
        return required_tables <= found

    def verify_processing_schema(self) -> None:
        verify_processing_schema(self.engine)

    def close(self) -> None:
        dispose_database_engine(self.engine)


def create_database_provider(settings: Settings) -> SQLiteDatabase | PostgreSQLDatabase:
    """Build the selected relational provider without creating schema objects."""
    if settings.database_provider == "sqlite":
        return SQLiteDatabase(settings)
    if settings.database_provider == "postgresql":
        return PostgreSQLDatabase(settings)
    raise ValueError("unsupported database provider")


def create_database_engine(database_path: Path) -> Engine:
    """Create the configured SQLite database engine without creating schema objects."""
    path = database_path.expanduser()
    if not path.is_absolute():
        raise ValueError("database path must be absolute")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)

    engine = create_engine(
        URL.create("sqlite", database=str(path)),
        connect_args={"check_same_thread": False, "timeout": 30},
        pool_pre_ping=True,
    )

    @event.listens_for(engine, "connect")
    def enable_sqlite_foreign_keys(connection: Any, _record: Any) -> None:
        cursor = connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    return engine


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    """Return a session factory whose objects remain readable after transaction close."""
    return sessionmaker(
        bind=engine,
        class_=Session,
        autoflush=False,
        expire_on_commit=False,
    )


def dispose_database_engine(engine: Engine) -> None:
    """Close pooled database connections during application shutdown."""
    engine.dispose()


def verify_processing_schema(engine: Engine) -> None:
    """Verify the durable worker table exists without exposing ORM details to the CLI."""
    with engine.connect() as connection:
        connection.exec_driver_sql("SELECT id FROM processing_jobs LIMIT 1")
