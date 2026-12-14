"""Command-line entry points for the Texoryn API and processing worker."""

import argparse
import asyncio
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import NoReturn

import httpx
import uvicorn
from sqlalchemy import inspect

from app.composition import WorkerDatabaseUnavailable, create_worker_runtime
from app.core.config import ConfigurationError, Settings, get_settings
from app.core.config_file import (
    CONFIG_FILENAME,
    CONFIG_VERSION,
    AppFileConfig,
    ConfigurationFile,
    LlmFileConfig,
    ParserFileConfig,
    SemanticFileConfig,
    write_configuration,
)
from app.embeddings.generations import GenerationManager, GenerationOperationError
from app.embeddings.providers import SemanticProviders
from app.infrastructure.database import create_database_provider

# PostgreSQL is available through init after its real-service suite passed.
_DATABASE_PROVIDER_CHOICES = ("sqlite", "postgresql")


def main(argv: Sequence[str] | None = None) -> None:
    parser = _argument_parser()
    args = parser.parse_args(argv)
    if args.command == "init":
        if args.embedding_action is not None or args.generation_id is not None:
            parser.error("embedding management options are not valid with `init`")
        try:
            _initialize(args)
        except EOFError:
            _report_error("input ended before initialization completed")
        except ConfigurationError as exc:
            _report_error(str(exc))
        return

    if (
        args.non_interactive
        or args.environment
        or args.data_dir
        or args.database_provider
        or args.llm_provider
        or args.parser_executable
        or args.pdfium_dir
        or args.semantic_search is not None
        or args.embedding_provider
        or args.embedding_model
        or args.embedding_dimension
        or args.vector_store_provider
    ):
        parser.error("initialization options are only valid with `init`")
    if args.command == "embeddings" and args.embedding_action is None:
        parser.error("`embeddings` requires an action")
    if args.command != "embeddings" and args.embedding_action is not None:
        parser.error("embedding actions are only valid with `embeddings`")
    if args.command != "embeddings" and args.generation_id is not None:
        parser.error("--generation-id is only valid with `embeddings`")
    if (
        args.command == "embeddings"
        and args.embedding_action not in {"prune", "retry"}
        and args.generation_id is not None
    ):
        parser.error("--generation-id is only valid with `embeddings prune` or `retry`")
    if args.command == "worker" and (args.host is not None or args.port is not None):
        parser.error("`--host` and `--port` are only valid with `api` or `init`")

    managed_environment = ("TEXORYN_CONFIG", "TEXORYN_HOST", "TEXORYN_PORT")
    previous_environment = {name: os.environ.get(name) for name in managed_environment}
    try:
        if args.config is not None:
            os.environ["TEXORYN_CONFIG"] = str(args.config.expanduser().resolve())
        if args.host is not None:
            os.environ["TEXORYN_HOST"] = args.host
        if args.port is not None:
            os.environ["TEXORYN_PORT"] = str(args.port)
        get_settings.cache_clear()
        settings = get_settings()

        if args.command == "worker":
            _run_worker(settings)
            return
        if args.command == "embeddings":
            _run_embeddings(settings, args.embedding_action, args.generation_id)
            return
        uvicorn.run(
            "app.main:app",
            host=settings.host,
            port=settings.port,
            reload=settings.environment == "development",
        )
    except ConfigurationError as exc:
        _report_error(str(exc))
    finally:
        for name, value in previous_environment.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        get_settings.cache_clear()


def _argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="texoryn")
    parser.add_argument(
        "command",
        nargs="?",
        choices=("api", "worker", "init", "embeddings"),
        default="api",
    )
    parser.add_argument(
        "embedding_action",
        nargs="?",
        choices=("stage", "rollback", "discard-staging", "prune", "retry", "status"),
    )
    parser.add_argument("--generation-id", help="generation ID for prune or retry")
    parser.add_argument("--config", type=Path, help="configuration path (default: texoryn.yaml)")
    parser.add_argument("--host", help="API bind host, or host to write during init")
    parser.add_argument("--port", type=int, help="API bind port, or port to write during init")
    parser.add_argument(
        "--non-interactive", action="store_true", help="use init defaults without prompts"
    )
    parser.add_argument(
        "--environment",
        choices=("development", "test", "production"),
        help="environment to write during init",
    )
    parser.add_argument(
        "--data-dir", type=Path, help="application data directory to write during init"
    )
    parser.add_argument(
        "--database-provider",
        choices=_DATABASE_PROVIDER_CHOICES,
        help="relational database provider to write during init",
    )
    parser.add_argument(
        "--llm-provider",
        choices=("disabled", "openai"),
        help="optional LLM provider to write during init",
    )
    parser.add_argument(
        "--parser-executable",
        type=Path,
        help="Rust parser executable to write during init",
    )
    parser.add_argument("--pdfium-dir", type=Path, help="PDFium directory to write during init")
    parser.add_argument(
        "--semantic-search",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="enable or disable optional semantic search during init",
    )
    parser.add_argument(
        "--embedding-provider",
        choices=("sentence-transformers", "openai", "ollama"),
        help="embedding provider to write during init",
    )
    parser.add_argument("--embedding-model", help="embedding model identifier to write during init")
    parser.add_argument(
        "--embedding-dimension",
        type=int,
        help="expected embedding dimension to write during init",
    )
    parser.add_argument(
        "--vector-store-provider",
        choices=("pgvector", "qdrant"),
        help="vector-storage provider to write during init",
    )
    return parser


def _initialize(args: argparse.Namespace) -> None:
    target = args.config or (Path.cwd() / CONFIG_FILENAME)
    if target.expanduser().exists():
        _report_error(
            f"configuration file already exists: {target.expanduser().resolve()}; "
            "move it or choose another --config path"
        )

    if args.non_interactive:
        environment = args.environment or "development"
        data_dir = args.data_dir or Path.home() / ".local/share/texoryn"
        database_provider = args.database_provider or "sqlite"
        llm_provider = args.llm_provider or "disabled"
        parser_executable = args.parser_executable
        pdfium_dir = args.pdfium_dir
        semantic_enabled = args.semantic_search is True
        embedding_provider = args.embedding_provider or "sentence-transformers"
        embedding_model = args.embedding_model
        embedding_dimension = args.embedding_dimension
        vector_store_provider = args.vector_store_provider
    else:
        if not sys.stdin.isatty():
            _report_error(
                "interactive initialization needs a terminal; use `init --non-interactive` "
                "for automation"
            )
        print("Texoryn setup writes non-secret configuration for the existing local stack.")
        print(
            "Current defaults: SQLite database, local files, Rust parser, SQLite FTS5, "
            "database-backed jobs, and no LLM."
        )
        environment = _prompt_choice(
            "Environment",
            ("development", "test", "production"),
            args.environment or "development",
        )
        default_data_dir = args.data_dir or Path.home() / ".local/share/texoryn"
        data_dir = _prompt_path("Application data directory", default_data_dir)
        database_provider = _prompt_choice(
            "Database provider",
            _DATABASE_PROVIDER_CHOICES,
            args.database_provider or "sqlite",
        )
        llm_provider = _prompt_choice(
            "Optional LLM", ("disabled", "openai"), args.llm_provider or "disabled"
        )
        semantic_enabled = (
            args.semantic_search
            if args.semantic_search is not None
            else _prompt_choice("Optional semantic search", ("disabled", "enabled"), "disabled")
            == "enabled"
        )
        embedding_provider = "sentence-transformers"
        embedding_model = args.embedding_model
        embedding_dimension = args.embedding_dimension
        vector_store_provider = args.vector_store_provider
        if semantic_enabled:
            embedding_provider = args.embedding_provider or _prompt_choice(
                "Embedding provider",
                ("sentence-transformers", "openai", "ollama"),
                "sentence-transformers",
            )
            if embedding_model is None:
                embedding_model = (
                    "BAAI/bge-m3"
                    if embedding_provider == "sentence-transformers"
                    else _prompt_required("Embedding model")
                )
            if embedding_dimension is None:
                embedding_dimension = (
                    1024
                    if embedding_provider == "sentence-transformers"
                    and embedding_model == "BAAI/bge-m3"
                    else _prompt_positive_integer("Embedding dimension")
                )
            vector_choices = (
                ("qdrant",)
                if database_provider == "sqlite"
                else (
                    "pgvector",
                    "qdrant",
                )
            )
            vector_store_provider = vector_store_provider or _prompt_choice(
                "Vector store",
                vector_choices,
                "qdrant" if database_provider == "sqlite" else "pgvector",
            )
        parser_executable = args.parser_executable or _prompt_optional_path(
            "Rust parser executable"
        )
        pdfium_dir = args.pdfium_dir or _prompt_optional_path("PDFium directory")

    try:
        if not semantic_enabled and (
            args.embedding_provider
            or embedding_model
            or embedding_dimension
            or vector_store_provider
        ):
            raise ConfigurationError("embedding options require semantic search to be enabled")
        configuration = ConfigurationFile(
            version=CONFIG_VERSION,
            app=AppFileConfig(
                environment=environment,
                host=args.host if args.host is not None else "127.0.0.1",
                port=args.port if args.port is not None else 8000,
                data_dir=_absolute_path(data_dir),
            ),
            database={
                "provider": database_provider,
                "path": (
                    _absolute_path(data_dir) / "texoryn.sqlite3"
                    if database_provider == "sqlite"
                    else None
                ),
            },
            search={
                "provider": "sqlite_fts" if database_provider == "sqlite" else "postgresql_fts"
            },
            parser=ParserFileConfig(
                executable=_absolute_path(parser_executable) if parser_executable else None,
                pdfium_dir=_absolute_path(pdfium_dir) if pdfium_dir else None,
            ),
            llm=LlmFileConfig(provider=None if llm_provider == "disabled" else "openai"),
            semantic=SemanticFileConfig(
                enabled=semantic_enabled,
                embedding_provider=embedding_provider,
                embedding_model=embedding_model,
                embedding_dimension=embedding_dimension,
                vector_store_provider=vector_store_provider,
            ),
        )
        values = configuration.to_settings_values()
        if database_provider == "postgresql" and not os.environ.get("TEXORYN_DATABASE_URL"):
            values["database_url"] = "postgresql+psycopg://init:placeholder@localhost/texoryn_init"
        settings = Settings(_env_file=None, **values, llm_api_key=None)
        configuration = ConfigurationFile.from_settings(settings)
        path = write_configuration(target, configuration)
    except ValueError as exc:
        _report_error(str(exc))

    print(f"Created {path}")
    print("Set TEXORYN_LLM_API_KEY in the process environment if OpenAI is enabled.")
    if database_provider == "postgresql":
        print("Set TEXORYN_DATABASE_URL to the PostgreSQL connection URL before startup.")
    if semantic_enabled:
        if embedding_provider == "openai":
            print("Set TEXORYN_EMBEDDING_OPENAI_API_KEY in the process environment.")
        if vector_store_provider == "qdrant":
            print("Set TEXORYN_QDRANT_API_KEY in the process environment if Qdrant requires it.")
    print("Run `alembic upgrade head`, then `texoryn api` and (when configured) `texoryn worker`.")


def _prompt_choice(label: str, choices: tuple[str, ...], default: str) -> str:
    value = input(f"{label} [{'/'.join(choices)}] (default {default}): ").strip()
    selected = value or default
    if selected not in choices:
        raise ConfigurationError(
            f"invalid {label.lower()} selection; choose one of: {', '.join(choices)}"
        )
    return selected


def _prompt_path(label: str, default: Path) -> Path:
    value = input(f"{label} [{default}]: ").strip()
    return _absolute_path(Path(value)) if value else _absolute_path(default)


def _prompt_optional_path(label: str) -> Path | None:
    value = input(f"{label} [optional; blank for API-only setup]: ").strip()
    return _absolute_path(Path(value)) if value else None


def _prompt_required(label: str) -> str:
    value = input(f"{label} (required): ").strip()
    if not value:
        raise ConfigurationError(f"{label.lower()} is required")
    return value


def _prompt_positive_integer(label: str) -> int:
    value = _prompt_required(label)
    try:
        parsed = int(value)
    except ValueError:
        raise ConfigurationError(f"{label.lower()} must be a positive integer") from None
    if parsed < 1:
        raise ConfigurationError(f"{label.lower()} must be a positive integer")
    return parsed


def _absolute_path(path: Path) -> Path:
    return path.expanduser().resolve()


def _report_error(message: str) -> NoReturn:
    print(f"texoryn: {message}", file=sys.stderr)
    raise SystemExit(2)


def _run_worker(settings: Settings) -> None:
    if settings.parser_executable is None or settings.pdfium_dir is None:
        print(
            "The worker requires parser.executable and parser.pdfium_dir in texoryn.yaml "
            "or TEXORYN_PARSER_EXECUTABLE and TEXORYN_PDFIUM_DIR.",
            file=sys.stderr,
        )
        raise SystemExit(2)
    if settings.database_provider == "sqlite" and settings.database_path is None:
        print(
            "The worker requires database.path in texoryn.yaml or TEXORYN_DATABASE_PATH.",
            file=sys.stderr,
        )
        raise SystemExit(2)

    try:
        runtime = create_worker_runtime(settings)
    except WorkerDatabaseUnavailable:
        print(
            "The worker database is unavailable or not migrated; run `alembic upgrade head`.",
            file=sys.stderr,
        )
        raise SystemExit(2) from None
    try:

        async def run_worker() -> None:
            try:
                await runtime.worker.run()
            finally:
                if runtime.provider_client is not None:
                    await runtime.provider_client.aclose()

        asyncio.run(run_worker())
    finally:
        runtime.close()


def _run_embeddings(settings: Settings, action: str, generation_id: str | None) -> None:
    if not settings.semantic_enabled:
        _report_error("semantic search is disabled; enable it before managing embedding indexes")
    database = create_database_provider(settings)
    provider_client: httpx.AsyncClient | None = None
    try:
        database.check_connection()
        required_tables = {
            "embedding_generations",
            "semantic_index_state",
            "embedding_index_jobs",
            "embedding_cleanup_outbox",
        }
        if not required_tables <= set(inspect(database.engine).get_table_names()):
            _report_error("semantic schema is not migrated; run `alembic upgrade head`")

        async def execute() -> None:
            nonlocal provider_client
            if settings.embedding_provider in {"openai", "ollama"}:
                provider_client = httpx.AsyncClient(
                    timeout=httpx.Timeout(settings.embedding_timeout_seconds),
                    limits=httpx.Limits(max_connections=5, max_keepalive_connections=2),
                    follow_redirects=False,
                )
            providers = SemanticProviders(
                settings,
                database.engine,
                http_client=provider_client,
            )
            manager = GenerationManager(settings, database.sessions, providers)
            try:
                if action == "stage":
                    identifier = manager.stage()
                    print(f"Generation staged: {identifier}")
                elif action == "rollback":
                    verification = manager.rollback()
                    if not verification.complete:
                        _report_error("rollback generation is incomplete; it was not activated")
                    print("Rollback generation activated.")
                elif action == "discard-staging":
                    print(f"Staging generation discarded: {manager.discard_staging()}")
                elif action == "prune":
                    if generation_id is None:
                        _report_error("`embeddings prune` requires --generation-id")
                    manager.prune(generation_id)
                    print(f"Generation pruned: {generation_id}")
                elif action == "retry":
                    index_jobs, cleanup_jobs = manager.retry_failed(generation_id)
                    print(f"Requeued {index_jobs} indexing jobs and {cleanup_jobs} cleanup jobs.")
                elif action == "status":
                    generations = manager.status()
                    if not generations:
                        print("No semantic generations have been created.")
                    for item in generations:
                        pointers = ",".join(
                            name
                            for name, selected in (
                                ("active", item.active),
                                ("staging", item.staging),
                                ("rollback", item.rollback),
                            )
                            if selected
                        )
                        print(
                            f"{item.id} {item.state} {item.embedding_provider}/"
                            f"{item.embedding_model} dim={item.embedding_dimension} "
                            f"store={item.vector_store_provider} "
                            f"pages={item.indexed_page_count}/{item.expected_page_count} "
                            f"{pointers}"
                        )
            finally:
                if provider_client is not None:
                    await provider_client.aclose()

        asyncio.run(execute())
    except GenerationOperationError as exc:
        _report_error(str(exc))
    finally:
        database.close()


if __name__ == "__main__":
    main()
