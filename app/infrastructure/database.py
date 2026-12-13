"""SQLite engine and SQLAlchemy session lifecycle."""

from pathlib import Path
from typing import Any

from sqlalchemy import URL, Engine, create_engine, event
from sqlalchemy.orm import Session, sessionmaker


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
