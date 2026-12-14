"""Alembic environment for the explicitly configured relational database."""

from logging.config import fileConfig
from pathlib import Path
from typing import Any

from alembic import context
from sqlalchemy import URL, create_engine, event, pool
from sqlalchemy.engine import make_url

from app.core.config import load_settings
from app.storage.models import Base

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def include_object(
    obj: Any,
    name: str | None,
    object_type: str,
    reflected: bool,
    compare_to: Any,
) -> bool:
    if object_type == "column" and name == "search_vector":
        return False
    if object_type == "index" and name == "ix_document_pages_search_vector":
        return False
    if (
        object_type == "table"
        and name is not None
        and (
            name == "document_pages_fts"
            or name.startswith("document_pages_fts_")
            or name.startswith("texoryn_vectors_")
        )
    ):
        return False
    return True


def _database_url() -> URL:
    configured_url = config.attributes.get("database_url")
    if configured_url is not None:
        url = make_url(configured_url) if isinstance(configured_url, str) else configured_url
        if url.drivername == "postgresql":
            return url.set(drivername="postgresql+psycopg")
        return url

    settings = load_settings()
    if settings.database_provider == "postgresql":
        if settings.database_url is None:
            raise RuntimeError("PostgreSQL connection URL is not configured")
        url = make_url(settings.database_url.get_secret_value())
        return url.set(drivername="postgresql+psycopg")

    configured_path = config.attributes.get("database_path")
    database_path = Path(configured_path) if configured_path else settings.database_path
    if database_path is None:
        raise RuntimeError("database path is not configured")
    database_path = database_path.expanduser()
    if not database_path.is_absolute():
        raise ValueError("database path must be absolute")
    database_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    return URL.create("sqlite", database=str(database_path))


def _set_foreign_keys(connection: Any, _record: Any) -> None:
    cursor = connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


def run_migrations_offline() -> None:
    url = _database_url()
    sqlite = url.get_backend_name() == "sqlite"
    context.configure(
        url=url.render_as_string(hide_password=True),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=sqlite,
        compare_type=True,
        include_object=include_object,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    url = _database_url()
    sqlite = url.get_backend_name() == "sqlite"
    connect_args = {"check_same_thread": False} if sqlite else {"connect_timeout": 10}
    connectable = create_engine(url, poolclass=pool.NullPool, connect_args=connect_args)
    try:
        if sqlite:
            event.listen(connectable, "connect", _set_foreign_keys)
        with connectable.connect() as connection:
            context.configure(
                connection=connection,
                target_metadata=target_metadata,
                render_as_batch=sqlite,
                compare_type=True,
                include_object=include_object,
            )
            with context.begin_transaction():
                context.run_migrations()
    finally:
        connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
