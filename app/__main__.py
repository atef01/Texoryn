"""Command-line entry points for the Texoryn API and processing worker."""

import argparse
import asyncio
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import NoReturn

import uvicorn

from app.composition import WorkerDatabaseUnavailable, create_worker_runtime
from app.core.config import ConfigurationError, Settings, get_settings
from app.core.config_file import (
    CONFIG_FILENAME,
    AppFileConfig,
    ConfigurationFile,
    LlmFileConfig,
    ParserFileConfig,
    write_configuration,
)

# PostgreSQL is available through init after its real-service suite passed.
_DATABASE_PROVIDER_CHOICES = ("sqlite", "postgresql")


def main(argv: Sequence[str] | None = None) -> None:
    parser = _argument_parser()
    args = parser.parse_args(argv)
    if args.command == "init":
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
    ):
        parser.error("initialization options are only valid with `init`")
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
    parser.add_argument("command", nargs="?", choices=("api", "worker", "init"), default="api")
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
        parser_executable = args.parser_executable or _prompt_optional_path(
            "Rust parser executable"
        )
        pdfium_dir = args.pdfium_dir or _prompt_optional_path("PDFium directory")

    try:
        configuration = ConfigurationFile(
            version=1,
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
        asyncio.run(runtime.worker.run())
    finally:
        runtime.close()


if __name__ == "__main__":
    main()
