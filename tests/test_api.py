"""System endpoint and error response tests."""

import asyncio
from pathlib import Path

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app import __version__
from app.core.config import Settings
from app.main import create_app


def _settings(tmp_path: Path, environment: str = "test") -> Settings:
    return Settings(environment=environment, data_dir=tmp_path)


def _get(app: FastAPI, path: str) -> tuple[int, dict[str, object]]:
    async def request() -> tuple[int, dict[str, object]]:
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
        ) as client:
            response = await client.get(path)
            return response.status_code, response.json()

    return asyncio.run(request())


def test_health_endpoint_returns_consistent_envelope(tmp_path: Path) -> None:
    status_code, body = _get(create_app(_settings(tmp_path)), "/health")
    assert status_code == 200
    assert body == {
        "status": "ok",
        "data": {"service": "texoryn", "environment": "test"},
    }


def test_version_endpoint_returns_application_version(tmp_path: Path) -> None:
    status_code, body = _get(create_app(_settings(tmp_path)), "/version")
    assert status_code == 200
    assert body == {
        "status": "ok",
        "data": {
            "service": "texoryn",
            "version": __version__,
            "environment": "test",
        },
    }


def test_not_found_uses_error_envelope(tmp_path: Path) -> None:
    status_code, body = _get(create_app(_settings(tmp_path)), "/missing")
    assert status_code == 404
    assert body == {
        "status": "error",
        "error": {"code": "not_found", "message": "Not Found"},
    }


def test_internal_error_uses_safe_error_envelope(tmp_path: Path) -> None:
    app = create_app(_settings(tmp_path))

    def fail() -> None:
        raise RuntimeError("sensitive internal detail")

    app.add_api_route("/internal-error", fail)
    status_code, body = _get(app, "/internal-error")
    assert status_code == 500
    assert body == {
        "status": "error",
        "error": {
            "code": "internal_error",
            "message": "An unexpected error occurred.",
        },
    }


def test_production_hides_interactive_api_documentation(tmp_path: Path) -> None:
    parser = tmp_path / "parser"
    parser.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    parser.chmod(0o755)
    pdfium_dir = tmp_path / "pdfium"
    pdfium_dir.mkdir()
    settings = Settings(
        environment="production",
        data_dir=tmp_path,
        parser_executable=parser,
        pdfium_dir=pdfium_dir,
    )
    status_code, _ = _get(create_app(settings), "/docs")
    assert status_code == 404
