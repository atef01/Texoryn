"""Versioned YAML configuration and runtime integration tests."""

import asyncio
import os
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config

from app.composition import create_api_runtime, create_worker_runtime
from app.core.config import ConfigurationError, load_settings
from app.core.config_file import (
    AppFileConfig,
    ConfigurationFile,
    DatabaseFileConfig,
    ParserFileConfig,
    StorageFileConfig,
    read_configuration,
    write_configuration,
)
from app.ingestion.queue import ProcessingQueue
from app.parsers.rust import RustParserAdapter
from app.search.orchestrator import SearchOrchestrator

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _clear_texoryn_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.casefold().startswith("texoryn_"):
            monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def isolate_texoryn_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_texoryn_environment(monkeypatch)


def test_loads_valid_versioned_yaml_and_defaults(tmp_path: Path) -> None:
    path = tmp_path / "texoryn.yaml"
    path.write_text(
        f"""
version: 1
app:
  environment: test
  data_dir: {tmp_path / "data"}
database:
  provider: sqlite
""",
        encoding="utf-8",
    )

    settings = load_settings(path)

    assert settings.environment == "test"
    assert settings.data_dir == tmp_path / "data"
    assert settings.database_path == tmp_path / "data" / "texoryn.sqlite3"
    assert settings.document_storage_dir == tmp_path / "data" / "documents"
    assert settings.database_provider == "sqlite"
    assert settings.storage_provider == "local"
    assert settings.parser_provider == "rust"
    assert settings.search_provider == "sqlite_fts"
    assert settings.jobs_provider == "database"
    assert settings.llm_provider is None
    assert settings.llm_model == "gpt-4o-mini"


def test_missing_default_config_uses_existing_application_defaults(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_texoryn_environment(monkeypatch)
    monkeypatch.chdir(tmp_path)

    settings = load_settings()

    assert settings.environment == "development"
    assert settings.host == "127.0.0.1"
    assert settings.database_path == Path.home() / ".local/share/texoryn/texoryn.sqlite3"


def test_explicit_missing_config_fails_clearly(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError, match="configuration file does not exist"):
        load_settings(tmp_path / "missing.yaml")


def test_empty_config_path_environment_variable_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEXORYN_CONFIG", "")

    with pytest.raises(ConfigurationError, match="TEXORYN_CONFIG cannot be empty"):
        load_settings()


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("app: {}\n", "version"),
        ("version: 2\n", "unsupported schema version"),
        ("version: '1'\n", "version"),
        ("version: 1\nunknown: true\n", "unknown"),
        ("version: 1\ndatabase:\n  provider: postgres\n", "database.provider"),
        ("version: 1\nstorage:\n  provider: s3\n", "storage.provider"),
        ("version: 1\nparser:\n  provider: pymupdf\n", "parser.provider"),
        ("version: 1\nsearch:\n  provider: elasticsearch\n", "search.provider"),
        ("version: 1\njobs:\n  provider: rabbitmq\n", "jobs.provider"),
        ("version: 1\nllm:\n  provider: ollama\n", "llm.provider"),
        ("version: 1\napp:\n  port: 0\n", "app.port"),
        ("version: 1\ndatabase:\n  path: relative.sqlite3\n", "absolute"),
    ],
)
def test_rejects_unsupported_or_invalid_yaml(
    tmp_path: Path,
    text: str,
    message: str,
) -> None:
    path = tmp_path / "texoryn.yaml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ConfigurationError, match=message):
        load_settings(path)


def test_rejects_invalid_yaml_and_duplicate_keys_without_echoing_content(
    tmp_path: Path,
) -> None:
    path = tmp_path / "texoryn.yaml"
    path.write_text('version: 1\nllm_api_key: "private-token\n', encoding="utf-8")
    with pytest.raises(ConfigurationError, match="invalid YAML") as raised:
        load_settings(path)
    assert "private-token" not in str(raised.value)

    path.write_text("version: 1\nversion: 1\n", encoding="utf-8")
    with pytest.raises(ConfigurationError, match="duplicate YAML configuration key"):
        load_settings(path)


def test_rejects_yaml_aliases(tmp_path: Path) -> None:
    path = tmp_path / "texoryn.yaml"
    path.write_text("version: 1\napp: &app {}\ncopy: *app\n", encoding="utf-8")

    with pytest.raises(ConfigurationError, match="invalid YAML"):
        load_settings(path)


def test_environment_and_cli_overrides_precede_yaml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    path = tmp_path / "texoryn.yaml"
    path.write_text(
        (
            "version: 1\napp:\n  host: 127.0.0.1\n  port: 8001\n"
            f"  data_dir: {tmp_path / 'yaml-data'}\n"
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("TEXORYN_HOST", "0.0.0.0")
    monkeypatch.setenv("TEXORYN_PORT", "8100")
    monkeypatch.setenv("TEXORYN_DATA_DIR", str(tmp_path / "env-data"))

    settings = load_settings(path, cli_overrides={"port": 8200})

    assert settings.host == "0.0.0.0"
    assert settings.port == 8200
    assert settings.data_dir == tmp_path / "env-data"
    assert settings.database_path == tmp_path / "env-data" / "texoryn.sqlite3"

    monkeypatch.setenv("TEXORYN_PORT", "not-a-port")
    overridden = load_settings(path, cli_overrides={"port": 8300})
    assert overridden.port == 8300


def test_existing_texoryn_environment_variables_and_secret_redaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_texoryn_environment(monkeypatch)
    monkeypatch.setenv("TEXORYN_ENVIRONMENT", "test")
    monkeypatch.setenv("TEXORYN_PORT", "8123")
    monkeypatch.setenv("TEXORYN_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("TEXORYN_LLM_PROVIDER", "openai")
    monkeypatch.setenv("TEXORYN_LLM_API_KEY", "do-not-print-this")

    monkeypatch.chdir(tmp_path)
    settings = load_settings(cli_overrides={"host": "localhost"})

    assert settings.environment == "test"
    assert settings.port == 8123
    assert settings.host == "localhost"
    assert settings.llm_provider == "openai"
    assert settings.llm_api_key is not None
    assert "do-not-print-this" not in repr(settings.llm_api_key)
    assert "do-not-print-this" not in repr(ConfigurationFile.from_settings(settings))


def test_postgresql_requires_url_and_native_search_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEXORYN_DATABASE_PROVIDER", "postgresql")
    monkeypatch.setenv("TEXORYN_SEARCH_PROVIDER", "postgresql_fts")
    with pytest.raises(ConfigurationError, match="TEXORYN_DATABASE_URL is required"):
        load_settings()

    secret_url = "postgresql://texoryn:do-not-print-this@localhost/texoryn"
    monkeypatch.setenv("TEXORYN_DATABASE_URL", secret_url)
    settings = load_settings()

    assert settings.database_provider == "postgresql"
    assert settings.search_provider == "postgresql_fts"
    assert settings.database_path is None
    assert settings.database_url is not None
    assert "do-not-print-this" not in repr(settings.database_url)


@pytest.mark.parametrize(
    ("database_provider", "search_provider"),
    [("sqlite", "postgresql_fts"), ("postgresql", "sqlite_fts")],
)
def test_database_and_search_provider_combinations_are_validated(
    monkeypatch: pytest.MonkeyPatch,
    database_provider: str,
    search_provider: str,
) -> None:
    monkeypatch.setenv("TEXORYN_DATABASE_PROVIDER", database_provider)
    monkeypatch.setenv("TEXORYN_SEARCH_PROVIDER", search_provider)
    if database_provider == "postgresql":
        monkeypatch.setenv(
            "TEXORYN_DATABASE_URL",
            "postgresql://texoryn:secret-value@localhost/texoryn",
        )

    with pytest.raises(ConfigurationError) as raised:
        load_settings()

    assert "requires search_provider" in str(raised.value)
    assert "secret-value" not in str(raised.value)


def test_postgresql_url_validation_redacts_invalid_input(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEXORYN_DATABASE_PROVIDER", "postgresql")
    monkeypatch.setenv("TEXORYN_SEARCH_PROVIDER", "postgresql_fts")
    monkeypatch.setenv("TEXORYN_DATABASE_URL", "not-a-url-with-secret-value")

    with pytest.raises(ConfigurationError) as raised:
        load_settings()

    assert "secret-value" not in str(raised.value)
    assert "not-a-url-with-secret-value" not in str(raised.value)


def test_yaml_rejects_secret_fields_and_redacts_values(tmp_path: Path) -> None:
    path = tmp_path / "texoryn.yaml"
    path.write_text(
        "version: 1\nllm:\n  provider: openai\n  api_key: highly-sensitive\n",
        encoding="utf-8",
    )

    with pytest.raises(ConfigurationError) as raised:
        load_settings(path)

    assert "api_key" in str(raised.value)
    assert "highly-sensitive" not in str(raised.value)


def test_secret_cannot_be_supplied_as_a_cli_setting_override() -> None:
    with pytest.raises(
        ConfigurationError,
        match="credentials must be provided through the environment",
    ):
        load_settings(cli_overrides={"llm_api_key": "do-not-print-this"})


def test_version_and_provider_defaults_are_explicit_and_secret_free(tmp_path: Path) -> None:
    config = ConfigurationFile(version=1)
    path = write_configuration(tmp_path / "generated.yaml", config)
    loaded = read_configuration(path)

    assert loaded is not None
    assert loaded.version == 1
    assert loaded.database.provider == "sqlite"
    assert loaded.storage.provider == "local"
    assert loaded.parser.provider == "rust"
    assert loaded.search.provider == "sqlite_fts"
    assert loaded.jobs.provider == "database"
    assert loaded.llm.provider is None
    assert path.stat().st_mode & 0o777 == 0o600


def test_api_and_worker_load_the_same_yaml_selected_adapters(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parser = tmp_path / "rust-parser"
    parser.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    parser.chmod(0o755)
    pdfium = tmp_path / "pdfium"
    pdfium.mkdir()
    (pdfium / "libpdfium.so").write_bytes(b"fixture")
    database_path = tmp_path / "runtime.sqlite3"
    document_dir = tmp_path / "documents"
    config_path = tmp_path / "texoryn.yaml"
    config = ConfigurationFile(
        version=1,
        app=AppFileConfig(environment="test", data_dir=tmp_path / "data"),
        database=DatabaseFileConfig(path=database_path),
        storage=StorageFileConfig(directory=document_dir),
        parser=ParserFileConfig(executable=parser, pdfium_dir=pdfium),
    )
    write_configuration(config_path, config)
    settings = load_settings(config_path)

    monkeypatch.setenv("TEXORYN_CONFIG", str(config_path))
    migration_config = Config(str(PROJECT_ROOT / "alembic.ini"))
    command.upgrade(migration_config, "head")

    async def build_api():
        return await create_api_runtime(settings)

    api_runtime = asyncio.run(build_api())
    try:
        assert isinstance(api_runtime.search_service, SearchOrchestrator)
        assert api_runtime.search_service.capabilities.provider == "sqlite_fts"
        assert api_runtime.engine.url.database == str(database_path)
    finally:
        asyncio.run(api_runtime.close())

    worker_runtime = create_worker_runtime(settings)
    try:
        assert isinstance(worker_runtime.worker._queue, ProcessingQueue)
        assert isinstance(worker_runtime.worker._parser, RustParserAdapter)
        assert worker_runtime.engine.url.database == str(database_path)
    finally:
        worker_runtime.close()


def test_settings_validation_errors_do_not_include_secret_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEXORYN_LLM_API_KEY", "hidden-secret-value")
    monkeypatch.setenv("TEXORYN_PORT", "not-a-port")

    with pytest.raises(ConfigurationError) as raised:
        load_settings()

    assert "hidden-secret-value" not in str(raised.value)
    assert "not-a-port" not in str(raised.value)
    assert isinstance(raised.value.__cause__, type(None))
