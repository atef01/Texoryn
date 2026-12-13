"""Command-line entry points for the Texoryn API and processing worker."""

import argparse
import asyncio
import sys

import uvicorn

from app.composition import WorkerDatabaseUnavailable, create_worker_runtime
from app.core.config import Settings, get_settings


def main() -> None:
    parser = argparse.ArgumentParser(prog="texoryn-app")
    parser.add_argument("command", nargs="?", choices=("api", "worker"), default="api")
    command = parser.parse_args().command
    settings = get_settings()
    if command == "worker":
        _run_worker(settings)
        return
    uvicorn.run(
        "app.main:app",
        host=settings.host,
        port=settings.port,
        reload=settings.environment == "development",
    )


def _run_worker(settings: Settings) -> None:
    if settings.parser_executable is None or settings.pdfium_dir is None:
        print(
            "The worker requires explicit TEXORYN_PARSER_EXECUTABLE and TEXORYN_PDFIUM_DIR.",
            file=sys.stderr,
        )
        raise SystemExit(2)
    if settings.database_path is None:
        print("The worker requires TEXORYN_DATABASE_PATH.", file=sys.stderr)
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
