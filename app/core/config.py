"""Validated application settings loaded from environment variables."""

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

Environment = Literal["development", "test", "production"]
LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
LLMProviderName = Literal["openai"]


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
    document_storage_dir: Path | None = None
    database_path: Path | None = None
    max_upload_size_bytes: int = Field(default=25 * 1024 * 1024, gt=0)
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
    rag_max_retrieval_pages: int = Field(default=5, ge=1, le=20)
    rag_max_context_chars: int = Field(default=12000, ge=2048, le=32000)
    rag_max_page_chars: int = Field(default=6000, ge=256, le=12000)
    llm_provider: LLMProviderName | None = None
    llm_model: str = Field(default="gpt-4o-mini", min_length=1, max_length=128)
    llm_api_key: SecretStr | None = None
    llm_timeout_seconds: float = Field(default=30.0, ge=1, le=120)
    llm_max_output_tokens: int = Field(default=1024, ge=64, le=4096)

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
        if self.database_path is None:
            self.database_path = self.data_dir / "texoryn.sqlite3"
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

    @property
    def api_docs_enabled(self) -> bool:
        """Interactive API documentation is available only in development."""
        return self.environment == "development"


@lru_cache
def get_settings() -> Settings:
    """Return process-wide settings loaded from the environment."""
    return Settings()
