"""Validated application settings loaded from environment variables."""

import os
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import (
    Field,
    SecretStr,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

from app.core.config_file import (
    CONFIG_FILENAME,
    ConfigurationError,
    read_configuration,
)

Environment = Literal["development", "test", "production"]
LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
DatabaseProviderName = Literal["sqlite", "postgresql"]
StorageProviderName = Literal["local"]
ParserProviderName = Literal["rust"]
SearchProviderName = Literal["sqlite_fts", "postgresql_fts"]
JobsProviderName = Literal["database"]
LLMProviderName = Literal["openai"]
EmbeddingProviderName = Literal["sentence-transformers", "openai", "ollama"]
VectorStoreProviderName = Literal["pgvector", "qdrant"]


class Settings(BaseSettings):
    """Application configuration. All environment variables use the TEXORYN_ prefix."""

    model_config = SettingsConfigDict(
        env_prefix="TEXORYN_",
        case_sensitive=False,
        extra="ignore",
    )

    environment: Environment = "development"
    host: str = Field(default="127.0.0.1", min_length=1)
    port: int = Field(default=8000, ge=1, le=65535)
    log_level: LogLevel = "INFO"
    data_dir: Path = Field(default_factory=lambda: Path.home() / ".local" / "share" / "texoryn")
    database_provider: DatabaseProviderName = "sqlite"
    database_url: SecretStr | None = None
    document_storage_dir: Path | None = None
    storage_provider: StorageProviderName = "local"
    database_path: Path | None = None
    max_upload_size_bytes: int = Field(default=25 * 1024 * 1024, gt=0)
    parser_provider: ParserProviderName = "rust"
    parser_executable: Path | None = None
    pdfium_dir: Path | None = None
    parser_timeout_seconds: int = Field(default=1860, ge=1, le=86400)
    parser_output_max_bytes: int = Field(
        default=128 * 1024 * 1024,
        gt=0,
        le=512 * 1024 * 1024,
    )
    worker_poll_interval_seconds: float = Field(default=1.0, ge=0.1, le=60)
    worker_max_attempts: int = Field(default=3, ge=1, le=20)
    worker_lease_seconds: int | None = Field(default=None, ge=1, le=172800)
    search_provider: SearchProviderName = "sqlite_fts"
    jobs_provider: JobsProviderName = "database"
    rag_max_retrieval_pages: int = Field(default=5, ge=1, le=20)
    rag_max_context_chars: int = Field(default=12000, ge=2048, le=32000)
    rag_max_page_chars: int = Field(default=6000, ge=256, le=12000)
    llm_provider: LLMProviderName | None = None
    llm_model: str = Field(default="gpt-4o-mini", min_length=1, max_length=128)
    llm_api_key: SecretStr | None = None
    llm_timeout_seconds: float = Field(default=30.0, ge=1, le=120)
    llm_max_output_tokens: int = Field(default=1024, ge=64, le=4096)
    semantic_enabled: bool = False
    embedding_provider: EmbeddingProviderName = "sentence-transformers"
    embedding_model: str | None = Field(default=None, min_length=1, max_length=256)
    embedding_dimension: int | None = Field(default=None, ge=1)
    embedding_device: Literal["cpu", "cuda", "mps", "auto"] = "cpu"
    embedding_batch_size: int = Field(default=32, ge=1, le=256)
    embedding_timeout_seconds: float = Field(default=30.0, ge=1, le=300)
    embedding_max_retries: int = Field(default=5, ge=1, le=20)
    vector_store_provider: VectorStoreProviderName | None = None
    qdrant_url: str = Field(default="http://127.0.0.1:6333", min_length=1, max_length=2048)
    qdrant_timeout_seconds: float = Field(default=5.0, ge=0.1, le=60)
    embedding_openai_api_key: SecretStr | None = None
    qdrant_api_key: SecretStr | None = None
    ollama_url: str = Field(default="http://127.0.0.1:11434", min_length=1, max_length=2048)

    @field_validator(
        "data_dir",
        "document_storage_dir",
        "database_path",
        "parser_executable",
        "pdfium_dir",
        mode="before",
    )
    @classmethod
    def require_absolute_paths(cls, value: str | Path | None) -> Path | None:
        if value is None:
            return None
        path = Path(value).expanduser()
        if not path.is_absolute():
            raise ValueError("path must be absolute")
        return path

    @model_validator(mode="after")
    def validate_runtime_configuration(self) -> "Settings":
        if self.document_storage_dir is None:
            self.document_storage_dir = self.data_dir / "documents"
        if self.database_provider == "sqlite" and self.database_path is None:
            self.database_path = self.data_dir / "texoryn.sqlite3"
        if self.database_provider == "postgresql":
            if self.database_url is None:
                raise ValueError("TEXORYN_DATABASE_URL is required for PostgreSQL")
            try:
                url = make_url(self.database_url.get_secret_value())
            except (ArgumentError, TypeError, ValueError):
                raise ValueError("TEXORYN_DATABASE_URL must be a valid PostgreSQL URL") from None
            if (
                url.get_backend_name() != "postgresql"
                or url.drivername not in {"postgresql", "postgresql+psycopg"}
                or not url.database
            ):
                raise ValueError(
                    "TEXORYN_DATABASE_URL must use PostgreSQL and include a database name"
                )
            if self.search_provider != "postgresql_fts":
                raise ValueError("PostgreSQL requires search_provider=postgresql_fts")
        else:
            if self.database_url is not None:
                raise ValueError("TEXORYN_DATABASE_URL is only valid for PostgreSQL")
            if self.search_provider != "sqlite_fts":
                raise ValueError("SQLite requires search_provider=sqlite_fts")
        if self.semantic_enabled:
            if self.embedding_model is None:
                if self.embedding_provider == "sentence-transformers":
                    self.embedding_model = "BAAI/bge-m3"
                else:
                    raise ValueError(
                        "semantic search requires an explicit embedding model for "
                        f"provider {self.embedding_provider}"
                    )
            if self.embedding_dimension is None:
                if (
                    self.embedding_provider == "sentence-transformers"
                    and self.embedding_model == "BAAI/bge-m3"
                ):
                    self.embedding_dimension = 1024
                else:
                    raise ValueError(
                        "semantic search requires an explicit embedding dimension for "
                        f"model {self.embedding_model}"
                    )
            if self.vector_store_provider is None:
                self.vector_store_provider = (
                    "pgvector" if self.database_provider == "postgresql" else "qdrant"
                )
            if self.vector_store_provider == "pgvector":
                if self.database_provider != "postgresql":
                    raise ValueError("pgvector requires database_provider=postgresql")
                if self.embedding_dimension > 4000:
                    raise ValueError(
                        "pgvector supports indexed embedding dimensions up to 4000; "
                        "select Qdrant for larger dimensions"
                    )
            self._validate_service_url(self.qdrant_url, "qdrant_url")
            self._validate_service_url(self.ollama_url, "ollama_url")
        if self.worker_lease_seconds is None:
            self.worker_lease_seconds = self.parser_timeout_seconds + 60
        elif self.worker_lease_seconds <= self.parser_timeout_seconds + 1:
            raise ValueError("worker lease must exceed the parser timeout by at least 2 seconds")

        if self.parser_executable is not None:
            if not self.parser_executable.is_file():
                raise ValueError("configured parser executable must be an existing file")
            if not self.parser_executable.stat().st_mode & 0o111:
                raise ValueError("configured parser executable must be executable")

        if self.pdfium_dir is not None and not self.pdfium_dir.is_dir():
            raise ValueError("configured PDFium path must be an existing directory")

        if self.environment == "production":
            missing = [
                name
                for name, value in (
                    ("parser_executable", self.parser_executable),
                    ("pdfium_dir", self.pdfium_dir),
                )
                if value is None
            ]
            if missing:
                raise ValueError(
                    "production requires explicit configuration for: " + ", ".join(missing)
                )

        return self

    @staticmethod
    def _validate_service_url(value: str, field_name: str) -> None:
        from urllib.parse import urlsplit

        parsed = urlsplit(value)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError(
                f"{field_name} must be an absolute HTTP(S) URL without credentials or query data"
            )

    @property
    def api_docs_enabled(self) -> bool:
        """Interactive API documentation is available only in development."""
        return self.environment == "development"


@lru_cache
def get_settings() -> Settings:
    """Return process-wide settings resolved from YAML, environment, and defaults."""
    return load_settings()


def load_settings(
    config_path: Path | None = None,
    *,
    cli_overrides: Mapping[str, object] | None = None,
) -> Settings:
    """Resolve settings with CLI > environment > YAML > application defaults."""
    env_config_path = os.environ.get("TEXORYN_CONFIG")
    if env_config_path == "":
        raise ConfigurationError("TEXORYN_CONFIG cannot be empty")
    explicit_config = config_path is not None or env_config_path is not None
    selected_path = config_path or (
        Path(env_config_path).expanduser() if env_config_path else Path.cwd() / CONFIG_FILENAME
    )
    file_config = read_configuration(selected_path, missing_ok=not explicit_config)

    try:
        values = file_config.to_settings_values() if file_config is not None else {}
        environment_names = {name.casefold(): name for name in os.environ}
        for field_name in Settings.model_fields:
            if cli_overrides and field_name in cli_overrides:
                continue
            environment_name = environment_names.get(f"TEXORYN_{field_name}".casefold())
            if environment_name is not None:
                try:
                    values[field_name] = TypeAdapter(
                        Settings.model_fields[field_name].rebuild_annotation()
                    ).validate_python(os.environ[environment_name])
                except ValidationError as exc:
                    errors = exc.errors(include_input=False, include_context=False)
                    detail = errors[0]["msg"] if errors else "invalid value"
                    raise ConfigurationError(
                        f"invalid environment setting TEXORYN_{field_name.upper()}: {detail}"
                    ) from None

        if cli_overrides:
            if "llm_api_key" in cli_overrides:
                raise ConfigurationError("LLM credentials must be provided through the environment")
            unknown = set(cli_overrides) - Settings.model_fields.keys()
            if unknown:
                raise ConfigurationError(
                    "unknown CLI setting override(s): " + ", ".join(sorted(unknown))
                )
            values.update(cli_overrides)
        return Settings(_env_file=None, **values)
    except ValidationError as exc:
        messages = []
        for error in exc.errors(include_input=False, include_context=False):
            field = ".".join(str(part) for part in error["loc"]) or "configuration"
            messages.append(f"{field}: {error['msg']}")
        raise ConfigurationError("invalid application settings: " + "; ".join(messages)) from None
