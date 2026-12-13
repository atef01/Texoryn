"""Configuration validation tests."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from app.core.config import Settings


def _runtime_paths(tmp_path: Path) -> dict[str, Path]:
    parser = tmp_path / "texoryn-parser"
    parser.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    parser.chmod(0o755)
    pdfium_dir = tmp_path / "pdfium"
    pdfium_dir.mkdir()
    return {"parser_executable": parser, "pdfium_dir": pdfium_dir}


def test_loads_settings_from_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("TEXORYN_ENVIRONMENT", "test")
    monkeypatch.setenv("TEXORYN_HOST", "0.0.0.0")
    monkeypatch.setenv("TEXORYN_PORT", "8123")
    monkeypatch.setenv("TEXORYN_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("TEXORYN_DATABASE_PATH", str(tmp_path / "data" / "app.sqlite3"))
    settings = Settings(_env_file=None)
    assert settings.environment == "test"
    assert settings.host == "0.0.0.0"
    assert settings.port == 8123
    assert settings.document_storage_dir == tmp_path / "data" / "documents"
    assert settings.database_path == tmp_path / "data" / "app.sqlite3"


def test_development_can_start_without_parser_runtime(tmp_path: Path) -> None:
    settings = Settings(environment="development", data_dir=tmp_path)
    assert settings.parser_executable is None
    assert settings.pdfium_dir is None
    assert settings.database_path == tmp_path / "texoryn.sqlite3"
    assert settings.api_docs_enabled


def test_llm_provider_is_opt_in_and_credentials_are_optional(tmp_path: Path) -> None:
    settings = Settings(environment="test", data_dir=tmp_path)
    assert settings.llm_provider is None
    assert settings.llm_api_key is None

    selected_without_key = Settings(
        environment="test",
        data_dir=tmp_path,
        llm_provider="openai",
    )
    assert selected_without_key.llm_provider == "openai"
    assert selected_without_key.llm_api_key is None

    configured = Settings(
        environment="test",
        data_dir=tmp_path,
        llm_provider="openai",
        llm_api_key="secret-value",
    )
    assert configured.llm_api_key is not None
    assert "secret-value" not in repr(configured.llm_api_key)
    with pytest.raises(ValidationError):
        Settings(environment="test", llm_timeout_seconds=0)


def test_production_requires_explicit_parser_runtime(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="production requires explicit configuration"):
        Settings(environment="production", data_dir=tmp_path)

    settings = Settings(
        environment="production",
        data_dir=tmp_path,
        **_runtime_paths(tmp_path),
    )
    assert not settings.api_docs_enabled


@pytest.mark.parametrize(
    "overrides",
    [
        {"port": 0},
        {"max_upload_size_bytes": 0},
        {"parser_timeout_seconds": 0},
        {"data_dir": Path("relative-data")},
        {"database_path": Path("relative.sqlite3")},
    ],
)
def test_rejects_invalid_settings(overrides: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        Settings(**overrides)


def test_rejects_invalid_explicit_pdfium_directory(tmp_path: Path) -> None:
    not_a_directory = tmp_path / "pdfium-file"
    not_a_directory.write_text("not a directory", encoding="utf-8")
    with pytest.raises(ValidationError, match="PDFium path must be an existing directory"):
        Settings(pdfium_dir=not_a_directory)


def test_rejects_non_executable_parser(tmp_path: Path) -> None:
    parser = tmp_path / "parser"
    parser.write_text("not executable", encoding="utf-8")
    with pytest.raises(ValidationError, match="must be executable"):
        Settings(parser_executable=parser, pdfium_dir=tmp_path)


def test_worker_lease_exceeds_outer_parser_timeout() -> None:
    settings = Settings(environment="test", parser_timeout_seconds=10)
    assert settings.worker_lease_seconds == 70
    with pytest.raises(ValidationError, match="worker lease must exceed"):
        Settings(
            environment="test",
            parser_timeout_seconds=10,
            worker_lease_seconds=11,
        )
