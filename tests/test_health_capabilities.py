"""Health and capability API contracts and safe local probes."""

import asyncio
import time
from pathlib import Path

import httpx
import pytest
from alembic import command
from alembic.config import Config
from httpx import ASGITransport, AsyncClient

from app.core.config import Settings
from app.main import create_app
from app.services.health import SystemStatusService

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _settings(tmp_path: Path, **overrides: object) -> Settings:
    return Settings(
        environment="test",
        data_dir=tmp_path / "data",
        database_path=tmp_path / "db.sqlite3",
        document_storage_dir=tmp_path / "documents",
        **overrides,
    )


def _migrate(path: Path) -> None:
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    config.attributes["database_path"] = path
    command.upgrade(config, "head")


class _DatabaseProbe:
    def __init__(self, *, failure: bool = False, delay: float = 0) -> None:
        self.failure = failure
        self.delay = delay

    def check_connection(self) -> None:
        if self.delay:
            time.sleep(self.delay)
        if self.failure:
            raise RuntimeError("private database detail")

    def check_application_schema(self) -> bool:
        return not self.failure


class _StorageProbe:
    def __init__(self, available: bool = True) -> None:
        self.available = available

    def check_available(self) -> bool:
        return self.available


class _ParserProbe:
    def check_available(self) -> bool:
        return True


class _SearchProbe:
    def check_available(self) -> bool:
        return True


class _JobsProbe:
    def check_available(self) -> bool:
        return True


def _system_status(
    settings: Settings,
    *,
    database: _DatabaseProbe | None = None,
    storage: _StorageProbe | None = None,
    timeout: float = 0.75,
) -> SystemStatusService:
    return SystemStatusService(
        settings,
        database=database or _DatabaseProbe(),
        storage=storage or _StorageProbe(),
        parser=_ParserProbe(),  # type: ignore[arg-type]
        search=_SearchProbe(),  # type: ignore[arg-type]
        jobs=_JobsProbe(),  # type: ignore[arg-type]
        probe_timeout_seconds=timeout,
    )


def test_readiness_checks_required_dependencies_not_optional_llm(tmp_path: Path) -> None:
    settings = _settings(tmp_path, llm_provider="openai")
    system = _system_status(settings)

    readiness = asyncio.run(system.check_readiness())
    dependencies = asyncio.run(system.check_dependencies())

    assert {name: item.status for name, item in readiness.items()} == {
        "database": "healthy",
        "storage": "healthy",
    }
    assert dependencies["llm"].status == "not_configured"
    assert dependencies["llm"].configured is False


def test_capabilities_report_selected_postgresql_provider_pair(tmp_path: Path) -> None:
    settings = _settings(
        tmp_path,
        database_provider="postgresql",
        database_url="postgresql://test@localhost/texoryn",
        search_provider="postgresql_fts",
    )
    capabilities = asyncio.run(_system_status(settings).discover_capabilities())

    assert capabilities["providers"]["database"] == {
        "provider": "postgresql",
        "configured": True,
    }
    assert capabilities["providers"]["search"] == {
        "provider": "postgresql_fts",
        "configured": True,
    }


def test_readiness_reports_required_dependency_failure_safely(tmp_path: Path) -> None:
    system = _system_status(
        _settings(tmp_path),
        database=_DatabaseProbe(failure=True),
        storage=_StorageProbe(available=False),
    )

    readiness = asyncio.run(system.check_readiness())

    assert readiness["database"].status == "unhealthy"
    assert readiness["storage"].status == "unhealthy"
    assert all("private database detail" not in item.message for item in readiness.values())


def test_health_probes_are_bounded(tmp_path: Path) -> None:
    system = _system_status(
        _settings(tmp_path),
        database=_DatabaseProbe(delay=0.1),
        timeout=0.01,
    )

    async def measure():
        started = time.monotonic()
        readiness = await system.check_readiness()
        return time.monotonic() - started, readiness

    elapsed, readiness = asyncio.run(measure())

    assert elapsed < 0.08
    assert readiness["database"].status == "unhealthy"
    assert readiness["database"].message == "Dependency check timed out."


def test_health_and_capabilities_are_sanitized_read_only_and_offline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parser = tmp_path / "parser"
    parser.write_text("parser fixture", encoding="utf-8")
    parser.chmod(0o755)
    pdfium = tmp_path / "pdfium"
    pdfium.mkdir()
    (pdfium / "libpdfium.so").write_bytes(b"fixture")
    settings = _settings(
        tmp_path,
        parser_executable=parser,
        pdfium_dir=pdfium,
        llm_provider="openai",
        llm_api_key="do-not-expose-this",
    )
    _migrate(settings.database_path)
    calls: list[str] = []

    async def forbidden_stream(*args: object, **kwargs: object) -> None:
        calls.append("network")
        raise AssertionError("health endpoints must not use the network")

    monkeypatch.setattr(httpx.AsyncClient, "stream", forbidden_stream)
    app = create_app(settings)

    async def exercise() -> tuple[httpx.Response, httpx.Response, httpx.Response]:
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app),
                base_url="http://test",
            ) as client:
                with app.state.database_engine.connect() as observer:
                    data_version = observer.exec_driver_sql("PRAGMA data_version").scalar_one()
                    ready = await client.get("/health/ready")
                    dependencies = await client.get("/health/dependencies")
                    capabilities = await client.get("/api/v1/capabilities")
                    repeated = await client.get("/api/v1/capabilities")
                    assert capabilities.json() == repeated.json()
                    assert (
                        observer.exec_driver_sql("PRAGMA data_version").scalar_one() == data_version
                    )
                return ready, dependencies, capabilities

    ready, dependencies, capabilities = asyncio.run(exercise())

    assert ready.status_code == 200
    assert ready.json()["status"] == "ready"
    assert dependencies.status_code == 200
    dependency_data = dependencies.json()["data"]
    assert dependency_data["parser"]["status"] == "healthy"
    assert dependency_data["search"]["status"] == "healthy"
    assert dependency_data["jobs"]["status"] == "healthy"
    assert dependency_data["llm"]["configured"] is True
    assert dependency_data["llm"]["status"] == "not_applicable"
    assert dependency_data["text_layer"]["status"] == "healthy"
    assert dependency_data["ocr"]["status"] == "not_applicable"
    assert dependency_data["semantic_search"]["status"] == "not_configured"
    assert dependency_data["semantic_index"]["enabled"] is False

    report = capabilities.json()["data"]
    assert report["version"] == 1
    assert report["providers"]["parser"] == {"provider": "rust", "configured": True}
    assert report["providers"]["llm"] == {"provider": "openai", "configured": True}
    assert report["capabilities"]["pdf_text_extraction"] == {
        "supported": True,
        "configured": True,
        "available": True,
    }
    assert report["capabilities"]["cited_rag_answers"]["available"] is True
    assert report["capabilities"]["semantic_search"] == {
        "supported": True,
        "configured": False,
        "available": False,
    }
    for unsupported in (
        "ocr",
        "hybrid_search",
        "document_collections",
        "multi_user_authentication",
    ):
        assert report["capabilities"][unsupported] == {
            "supported": False,
            "configured": False,
            "available": False,
        }
    serialized = dependencies.text + capabilities.text
    assert "do-not-expose-this" not in serialized
    assert str(tmp_path) not in serialized
    assert calls == []


def test_liveness_remains_independent_of_runtime_dependencies(tmp_path: Path) -> None:
    settings = _settings(tmp_path, llm_provider="openai")
    app = create_app(settings)

    async def request() -> httpx.Response:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            return await client.get("/health")

    response = asyncio.run(request())

    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "data": {"service": "texoryn", "environment": "test"},
    }


def test_readiness_returns_503_when_database_schema_is_not_migrated(tmp_path: Path) -> None:
    app = create_app(_settings(tmp_path))

    async def request() -> httpx.Response:
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app),
                base_url="http://test",
            ) as client:
                return await client.get("/health/ready")

    response = asyncio.run(request())

    assert response.status_code == 503
    assert response.json()["status"] == "not_ready"
    assert response.json()["data"]["dependencies"]["database"]["status"] == "unhealthy"
