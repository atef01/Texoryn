"""Versioned, non-secret YAML configuration for Texoryn."""

import os
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Literal

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    StrictStr,
    ValidationError,
    field_validator,
    model_validator,
)

if TYPE_CHECKING:
    from app.core.config import Settings

CONFIG_FILENAME = "texoryn.yaml"
CONFIG_VERSION = 2
MAX_CONFIG_BYTES = 1024 * 1024

Environment = Literal["development", "test", "production"]
LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]


class ConfigurationError(ValueError):
    """A safe, actionable configuration-file error."""


class _UniqueKeyLoader(yaml.SafeLoader):
    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent):
            event = self.peek_event()
            raise yaml.constructor.ConstructorError(
                "while composing configuration",
                None,
                "YAML aliases are not supported",
                event.start_mark,
            )
        return super().compose_node(parent, index)


def _construct_unique_mapping(loader: _UniqueKeyLoader, node: yaml.MappingNode, deep: bool = False):
    mapping = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if not isinstance(key, str):
            raise ConfigurationError(
                f"YAML configuration keys must be strings at line {key_node.start_mark.line + 1}"
            )
        if key in mapping:
            raise ConfigurationError(
                f"duplicate YAML configuration key at line {key_node.start_mark.line + 1}"
            )
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_UniqueKeyLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_unique_mapping,
)


class _ConfigModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AppFileConfig(_ConfigModel):
    environment: Environment = "development"
    host: StrictStr = Field(default="127.0.0.1", min_length=1)
    port: int = Field(default=8000, strict=True, ge=1, le=65535)
    log_level: LogLevel = "INFO"
    data_dir: Path = Field(default_factory=lambda: Path.home() / ".local/share/texoryn")
    max_upload_size_bytes: int = Field(default=25 * 1024 * 1024, strict=True, gt=0)


class DatabaseFileConfig(_ConfigModel):
    provider: Literal["sqlite", "postgresql"] = "sqlite"
    path: Path | None = None


class StorageFileConfig(_ConfigModel):
    provider: Literal["local"] = "local"
    directory: Path | None = None


class ParserFileConfig(_ConfigModel):
    provider: Literal["rust"] = "rust"
    executable: Path | None = None
    pdfium_dir: Path | None = None
    timeout_seconds: int = Field(default=1860, strict=True, ge=1, le=86400)
    output_max_bytes: int = Field(
        default=128 * 1024 * 1024,
        strict=True,
        gt=0,
        le=512 * 1024 * 1024,
    )


class SearchFileConfig(_ConfigModel):
    provider: Literal["sqlite_fts", "postgresql_fts"] = "sqlite_fts"


class JobsFileConfig(_ConfigModel):
    provider: Literal["database"] = "database"
    poll_interval_seconds: float = Field(default=1.0, strict=True, ge=0.1, le=60)
    max_attempts: int = Field(default=3, strict=True, ge=1, le=20)
    lease_seconds: int | None = Field(default=None, strict=True, ge=1, le=172800)


class RagFileConfig(_ConfigModel):
    max_retrieval_pages: int = Field(default=5, strict=True, ge=1, le=20)
    max_context_chars: int = Field(default=12000, strict=True, ge=2048, le=32000)
    max_page_chars: int = Field(default=6000, strict=True, ge=256, le=12000)


class LlmFileConfig(_ConfigModel):
    provider: Literal["openai"] | None = None
    model: StrictStr = Field(default="gpt-4o-mini", min_length=1, max_length=128)
    timeout_seconds: float = Field(default=30.0, strict=True, ge=1, le=120)
    max_output_tokens: int = Field(default=1024, strict=True, ge=64, le=4096)


class SemanticFileConfig(_ConfigModel):
    enabled: bool = False
    embedding_provider: Literal["sentence-transformers", "openai", "ollama"] = (
        "sentence-transformers"
    )
    embedding_model: StrictStr | None = Field(default=None, min_length=1, max_length=256)
    embedding_dimension: int | None = Field(default=None, strict=True, ge=1)
    device: Literal["cpu", "cuda", "mps", "auto"] = "cpu"
    batch_size: int = Field(default=32, strict=True, ge=1, le=256)
    timeout_seconds: float = Field(default=30.0, strict=True, ge=1, le=300)
    max_retries: int = Field(default=5, strict=True, ge=1, le=20)
    vector_store_provider: Literal["pgvector", "qdrant"] | None = None
    qdrant_url: StrictStr = Field(default="http://127.0.0.1:6333", min_length=1, max_length=2048)
    qdrant_timeout_seconds: float = Field(default=5.0, strict=True, ge=0.1, le=60)
    ollama_url: StrictStr = Field(default="http://127.0.0.1:11434", min_length=1, max_length=2048)


class ConfigurationFile(_ConfigModel):
    """Schema v2; v1 files remain readable and secrets are never representable."""

    version: StrictInt
    app: AppFileConfig = Field(default_factory=AppFileConfig)
    database: DatabaseFileConfig = Field(default_factory=DatabaseFileConfig)
    storage: StorageFileConfig = Field(default_factory=StorageFileConfig)
    parser: ParserFileConfig = Field(default_factory=ParserFileConfig)
    search: SearchFileConfig = Field(default_factory=SearchFileConfig)
    jobs: JobsFileConfig = Field(default_factory=JobsFileConfig)
    rag: RagFileConfig = Field(default_factory=RagFileConfig)
    llm: LlmFileConfig = Field(default_factory=LlmFileConfig)
    semantic: SemanticFileConfig = Field(default_factory=SemanticFileConfig)

    @field_validator("version")
    @classmethod
    def require_supported_version(cls, value: int) -> int:
        if value not in {1, CONFIG_VERSION}:
            raise ValueError(
                "unsupported schema version; this application supports versions 1 and 2"
            )
        return value

    @model_validator(mode="after")
    def require_v2_for_semantic_settings(self) -> "ConfigurationFile":
        if self.version == 1 and self.semantic != SemanticFileConfig():
            raise ValueError("semantic settings require configuration schema version 2")
        return self

    def to_settings_values(self) -> dict[str, object]:
        """Map schema values to the existing settings names and defaults."""
        return {
            "environment": self.app.environment,
            "host": self.app.host,
            "port": self.app.port,
            "log_level": self.app.log_level,
            "data_dir": self.app.data_dir,
            "max_upload_size_bytes": self.app.max_upload_size_bytes,
            "database_provider": self.database.provider,
            "database_path": self.database.path,
            "storage_provider": self.storage.provider,
            "document_storage_dir": self.storage.directory,
            "parser_provider": self.parser.provider,
            "parser_executable": self.parser.executable,
            "pdfium_dir": self.parser.pdfium_dir,
            "parser_timeout_seconds": self.parser.timeout_seconds,
            "parser_output_max_bytes": self.parser.output_max_bytes,
            "worker_poll_interval_seconds": self.jobs.poll_interval_seconds,
            "worker_max_attempts": self.jobs.max_attempts,
            "worker_lease_seconds": self.jobs.lease_seconds,
            "search_provider": self.search.provider,
            "jobs_provider": self.jobs.provider,
            "rag_max_retrieval_pages": self.rag.max_retrieval_pages,
            "rag_max_context_chars": self.rag.max_context_chars,
            "rag_max_page_chars": self.rag.max_page_chars,
            "llm_provider": self.llm.provider,
            "llm_model": self.llm.model,
            "llm_timeout_seconds": self.llm.timeout_seconds,
            "llm_max_output_tokens": self.llm.max_output_tokens,
            "semantic_enabled": self.semantic.enabled,
            "embedding_provider": self.semantic.embedding_provider,
            "embedding_model": self.semantic.embedding_model,
            "embedding_dimension": self.semantic.embedding_dimension,
            "embedding_device": self.semantic.device,
            "embedding_batch_size": self.semantic.batch_size,
            "embedding_timeout_seconds": self.semantic.timeout_seconds,
            "embedding_max_retries": self.semantic.max_retries,
            "vector_store_provider": self.semantic.vector_store_provider,
            "qdrant_url": self.semantic.qdrant_url,
            "qdrant_timeout_seconds": self.semantic.qdrant_timeout_seconds,
            "ollama_url": self.semantic.ollama_url,
        }

    @classmethod
    def from_settings(cls, settings: "Settings") -> "ConfigurationFile":
        """Create a secret-free file model from validated application settings."""
        return cls(
            version=CONFIG_VERSION,
            app=AppFileConfig(
                environment=settings.environment,
                host=settings.host,
                port=settings.port,
                log_level=settings.log_level,
                data_dir=settings.data_dir,
                max_upload_size_bytes=settings.max_upload_size_bytes,
            ),
            database=DatabaseFileConfig(
                provider=settings.database_provider,
                path=settings.database_path,
            ),
            storage=StorageFileConfig(
                provider=settings.storage_provider,
                directory=settings.document_storage_dir,
            ),
            parser=ParserFileConfig(
                provider=settings.parser_provider,
                executable=settings.parser_executable,
                pdfium_dir=settings.pdfium_dir,
                timeout_seconds=settings.parser_timeout_seconds,
                output_max_bytes=settings.parser_output_max_bytes,
            ),
            jobs=JobsFileConfig(
                provider=settings.jobs_provider,
                poll_interval_seconds=settings.worker_poll_interval_seconds,
                max_attempts=settings.worker_max_attempts,
                lease_seconds=settings.worker_lease_seconds,
            ),
            search=SearchFileConfig(provider=settings.search_provider),
            rag=RagFileConfig(
                max_retrieval_pages=settings.rag_max_retrieval_pages,
                max_context_chars=settings.rag_max_context_chars,
                max_page_chars=settings.rag_max_page_chars,
            ),
            llm=LlmFileConfig(
                provider=settings.llm_provider,
                model=settings.llm_model,
                timeout_seconds=settings.llm_timeout_seconds,
                max_output_tokens=settings.llm_max_output_tokens,
            ),
            semantic=SemanticFileConfig(
                enabled=settings.semantic_enabled,
                embedding_provider=settings.embedding_provider,
                embedding_model=settings.embedding_model,
                embedding_dimension=settings.embedding_dimension,
                device=settings.embedding_device,
                batch_size=settings.embedding_batch_size,
                timeout_seconds=settings.embedding_timeout_seconds,
                max_retries=settings.embedding_max_retries,
                vector_store_provider=settings.vector_store_provider,
                qdrant_url=settings.qdrant_url,
                qdrant_timeout_seconds=settings.qdrant_timeout_seconds,
                ollama_url=settings.ollama_url,
            ),
        )


def read_configuration(path: Path, *, missing_ok: bool = False) -> ConfigurationFile | None:
    """Read and validate a bounded YAML file without exposing its contents in errors."""
    config_path = path.expanduser().resolve()
    try:
        raw = config_path.read_bytes()
    except FileNotFoundError:
        if missing_ok:
            return None
        raise ConfigurationError(f"configuration file does not exist: {config_path}") from None
    except OSError:
        raise ConfigurationError(f"cannot read configuration file: {config_path}") from None

    if len(raw) > MAX_CONFIG_BYTES:
        raise ConfigurationError(
            f"configuration file exceeds the {MAX_CONFIG_BYTES}-byte size limit: {config_path}"
        )
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ConfigurationError(f"configuration file is not valid UTF-8: {config_path}") from None
    try:
        data = yaml.load(text, Loader=_UniqueKeyLoader)
    except ConfigurationError as exc:
        raise ConfigurationError(f"{exc} in {config_path}") from None
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        location = f" at line {mark.line + 1}" if mark is not None else ""
        raise ConfigurationError(f"invalid YAML{location} in {config_path}") from None
    if not isinstance(data, dict):
        raise ConfigurationError(f"configuration must be a YAML mapping: {config_path}")

    try:
        return ConfigurationFile.model_validate(data)
    except ValidationError as exc:
        messages = []
        for error in exc.errors(include_input=False, include_context=False):
            field = ".".join(str(part) for part in error["loc"]) or "configuration"
            messages.append(f"{field}: {error['msg']}")
        details = "; ".join(messages)
        raise ConfigurationError(f"invalid configuration in {config_path}: {details}") from None


def write_configuration(path: Path, config: ConfigurationFile) -> Path:
    """Atomically create a private YAML file without replacing an existing file."""
    target = path.expanduser().resolve()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        raise ConfigurationError(
            f"cannot create configuration directory: {target.parent}"
        ) from None

    serialized = yaml.safe_dump(
        config.model_dump(mode="json"),
        sort_keys=False,
        allow_unicode=True,
    ).encode("utf-8")
    temp_path: Path | None = None
    try:
        descriptor, name = tempfile.mkstemp(prefix=".texoryn-", suffix=".tmp", dir=target.parent)
        temp_path = Path(name)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(serialized)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temp_path, target)
        return target
    except FileExistsError:
        raise ConfigurationError(
            f"configuration file already exists: {target}; move it or choose another --config path"
        ) from None
    except OSError:
        raise ConfigurationError(f"could not safely create configuration file: {target}") from None
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
