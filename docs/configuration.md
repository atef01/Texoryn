# Texoryn Configuration

Texoryn reads an optional versioned YAML file named `texoryn.yaml`, then
resolves settings using this precedence:

1. Explicit CLI setting overrides (`--host` and `--port` for the API).
2. `TEXORYN_*` process environment variables.
3. Values in `texoryn.yaml`.
4. Existing application defaults.

The CLI option `--config` selects the YAML file. `TEXORYN_CONFIG` selects it
for direct ASGI, worker, or Alembic startup. Without either, the application
checks `./texoryn.yaml`; if that default file is absent, existing application
defaults are used. A selected but missing file is an error. `.env` files are
not loaded implicitly.

## Schema version 1 (legacy)

Version 1 remains readable for compatibility. Unknown versions, fields,
provider identifiers, invalid types, duplicate YAML keys, and invalid values
are rejected before API or worker resources are constructed. Paths use the
existing absolute-path validation. YAML files larger than 1 MiB are rejected.
Loading a version 1 file does not rewrite it; `texoryn init` writes version 2.

```yaml
version: 1

app:
  environment: development
  host: 127.0.0.1
  port: 8000
  log_level: INFO
  data_dir: /home/user/.local/share/texoryn
  max_upload_size_bytes: 26214400

database:
  provider: sqlite
  path: null

storage:
  provider: local
  directory: null

parser:
  provider: rust
  executable: null
  pdfium_dir: null
  timeout_seconds: 1860
  output_max_bytes: 134217728

search:
  provider: sqlite_fts

jobs:
  provider: database
  poll_interval_seconds: 1.0
  max_attempts: 3
  lease_seconds: null

rag:
  max_retrieval_pages: 5
  max_context_chars: 12000
  max_page_chars: 6000

llm:
  provider: null
  model: gpt-4o-mini
  timeout_seconds: 30.0
  max_output_tokens: 1024
```

## Schema version 2 and semantic search

Version 2 adds an optional `semantic` section. Semantic search is disabled by
default; when disabled, model credentials and vector services are not required
or contacted. Example local defaults:

```yaml
version: 2
semantic:
  enabled: true
  embedding_provider: sentence-transformers
  embedding_model: BAAI/bge-m3
  embedding_dimension: 1024
  device: cpu
  batch_size: 32
  timeout_seconds: 30.0
  max_retries: 5
  vector_store_provider: qdrant
  qdrant_url: http://127.0.0.1:6333
  qdrant_timeout_seconds: 5.0
  ollama_url: http://127.0.0.1:11434
```

The sentence-transformers provider and BAAI/bge-m3 model (1024-dimensional
output) are the defaults when semantic search is explicitly enabled. The
model loads lazily on the first semantic request or indexing job. Install the
`embedding-local` optional dependency for that runtime. OpenAI and Ollama
providers require an explicit model and dimension; their responses are checked
for the configured dimension, finite numeric values, and nonzero norm.
`TEXORYN_EMBEDDING_OPENAI_API_KEY` is environment-only. Ollama uses
`TEXORYN_OLLAMA_URL`; Texoryn does not install or start Ollama.

The vector-store provider defaults to `pgvector` with PostgreSQL and `qdrant`
with SQLite. Qdrant may also be selected with PostgreSQL. pgvector is rejected
with SQLite and supports indexed dimensions up to 4000; select Qdrant above
that limit. pgvector reuses the configured PostgreSQL database and requires
the pgvector extension. Install the `vector-qdrant` optional dependency for
Qdrant; configure `TEXORYN_QDRANT_URL` and, if required,
`TEXORYN_QDRANT_API_KEY` through the process environment. Credentials and
the PostgreSQL connection URL are never stored in YAML; Qdrant and Ollama
service base URLs are non-secret settings and may be configured there.
Selecting a provider does not start or provision its external service.

`texoryn init --semantic-search` exposes the implemented provider choices;
`--no-semantic-search` keeps the default lexical-only configuration. The
interactive wizard asks for embedding provider/model/dimension and vector
store only when semantic search is enabled. Existing files are never
overwritten. Environment variables override YAML as before.

The initial indexing generation is created explicitly with
`texoryn embeddings stage`. The worker indexes persisted completed pages in
bounded batches. Use `texoryn embeddings status`, `retry`,
`rollback`, `discard-staging`, and `prune --generation-id <id>` to inspect and
operate recoverably. A model/provider/dimension change does not overwrite the
active vectors; staging, coverage verification, and activation happen as a
separate generation.

The example shows the schema fields and defaults. A SQLite `database.path`
and storage paths derive from `app.data_dir`; PostgreSQL connection details
are not stored in YAML. `null` `jobs.lease_seconds` derives from the parser
timeout plus 60 seconds. `llm.provider: null` disables generation.
Choose `openai` to select the implemented OpenAI Chat Completions adapter.
The application still starts without an API key; answer requests remain
unconfigured until `TEXORYN_LLM_API_KEY` is supplied.

## Supported providers and fields

Only current adapters can be selected. Provider identifiers are fixed:

| Field | Supported value | Notes |
|---|---|---|
| `database.provider` | `sqlite`, `postgresql` | SQLite uses `database.path`; PostgreSQL uses `TEXORYN_DATABASE_URL`. |
| `storage.provider` | `local` | Private filesystem storage; root is `storage.directory`. |
| `parser.provider` | `rust` | Existing external Rust parser; paths are `parser.executable` and `parser.pdfium_dir`. |
| `search.provider` | `sqlite_fts`, `postgresql_fts` | Must match the selected database provider. |
| `jobs.provider` | `database` | Durable queue stored in the selected relational database. |
| `llm.provider` | `null`, `openai` | Optional OpenAI integration; secrets are environment-only. |
| `semantic.embedding_provider` | `sentence-transformers`, `openai`, `ollama` | Used only when `semantic.enabled` is true. |
| `semantic.vector_store_provider` | `pgvector`, `qdrant` | Defaults from the relational database provider when semantic mode is enabled. |

`app.environment` accepts `development`, `test`, or `production`.
`app.log_level` accepts `DEBUG`, `INFO`, `WARNING`, `ERROR`, or `CRITICAL`.
Application paths are absolute. `production` requires an existing executable
parser and PDFium directory. The worker requires both parser paths and a
migrated database; API-only development does not require the parser runtime.

Secrets, including the PostgreSQL connection URL, are environment-only. The
valid combinations are `sqlite` + `sqlite_fts` (the default) and `postgresql`
+ `postgresql_fts`; mismatches fail configuration loading. Selecting
PostgreSQL never silently falls back to SQLite.

All non-secret runtime settings can be written to YAML:

| YAML field | Existing environment variable | Default |
|---|---|---|
| `app.environment` | `TEXORYN_ENVIRONMENT` | `development` |
| `app.host` | `TEXORYN_HOST` | `127.0.0.1` |
| `app.port` | `TEXORYN_PORT` | `8000` |
| `app.log_level` | `TEXORYN_LOG_LEVEL` | `INFO` |
| `app.data_dir` | `TEXORYN_DATA_DIR` | `~/.local/share/texoryn` |
| `app.max_upload_size_bytes` | `TEXORYN_MAX_UPLOAD_SIZE_BYTES` | `26214400` |
| `database.provider` | `TEXORYN_DATABASE_PROVIDER` | `sqlite` |
| `database.path` | `TEXORYN_DATABASE_PATH` | `<data_dir>/texoryn.sqlite3` |
| PostgreSQL connection URL (environment-only) | `TEXORYN_DATABASE_URL` | unset; required for PostgreSQL |
| `storage.provider` | `TEXORYN_STORAGE_PROVIDER` | `local` |
| `storage.directory` | `TEXORYN_DOCUMENT_STORAGE_DIR` | `<data_dir>/documents` |
| `parser.provider` | `TEXORYN_PARSER_PROVIDER` | `rust` |
| `parser.executable` | `TEXORYN_PARSER_EXECUTABLE` | unset |
| `parser.pdfium_dir` | `TEXORYN_PDFIUM_DIR` | unset |
| `parser.timeout_seconds` | `TEXORYN_PARSER_TIMEOUT_SECONDS` | `1860` |
| `parser.output_max_bytes` | `TEXORYN_PARSER_OUTPUT_MAX_BYTES` | `134217728` |
| `jobs.poll_interval_seconds` | `TEXORYN_WORKER_POLL_INTERVAL_SECONDS` | `1.0` |
| `jobs.max_attempts` | `TEXORYN_WORKER_MAX_ATTEMPTS` | `3` |
| `jobs.lease_seconds` | `TEXORYN_WORKER_LEASE_SECONDS` | parser timeout + `60` |
| `search.provider` | `TEXORYN_SEARCH_PROVIDER` | `sqlite_fts` |
| `jobs.provider` | `TEXORYN_JOBS_PROVIDER` | `database` |
| `rag.max_retrieval_pages` | `TEXORYN_RAG_MAX_RETRIEVAL_PAGES` | `5` |
| `rag.max_context_chars` | `TEXORYN_RAG_MAX_CONTEXT_CHARS` | `12000` |
| `rag.max_page_chars` | `TEXORYN_RAG_MAX_PAGE_CHARS` | `6000` |
| `llm.provider` | `TEXORYN_LLM_PROVIDER` | unset |
| `llm.model` | `TEXORYN_LLM_MODEL` | `gpt-4o-mini` |
| `llm.timeout_seconds` | `TEXORYN_LLM_TIMEOUT_SECONDS` | `30` |
| `llm.max_output_tokens` | `TEXORYN_LLM_MAX_OUTPUT_TOKENS` | `1024` |
| `semantic.enabled` | `TEXORYN_SEMANTIC_ENABLED` | `false` |
| `semantic.embedding_provider` | `TEXORYN_EMBEDDING_PROVIDER` | `sentence-transformers` |
| `semantic.embedding_model` | `TEXORYN_EMBEDDING_MODEL` | `BAAI/bge-m3` when enabled |
| `semantic.embedding_dimension` | `TEXORYN_EMBEDDING_DIMENSION` | `1024` for default model |
| `semantic.device` | `TEXORYN_EMBEDDING_DEVICE` | `cpu` |
| `semantic.batch_size` | `TEXORYN_EMBEDDING_BATCH_SIZE` | `32` |
| `semantic.timeout_seconds` | `TEXORYN_EMBEDDING_TIMEOUT_SECONDS` | `30` |
| `semantic.max_retries` | `TEXORYN_EMBEDDING_MAX_RETRIES` | `5` |
| `semantic.vector_store_provider` | `TEXORYN_VECTOR_STORE_PROVIDER` | Database-dependent when enabled |
| `semantic.qdrant_url` | `TEXORYN_QDRANT_URL` | `http://127.0.0.1:6333` |
| `semantic.qdrant_timeout_seconds` | `TEXORYN_QDRANT_TIMEOUT_SECONDS` | `5` |
| `semantic.ollama_url` | `TEXORYN_OLLAMA_URL` | `http://127.0.0.1:11434` |

`TEXORYN_LLM_API_KEY`, `TEXORYN_EMBEDDING_OPENAI_API_KEY`, and
`TEXORYN_QDRANT_API_KEY` are deliberately not YAML fields. Environment
variables continue to override YAML so existing deployments remain
compatible. The environment-only `TEXORYN_CONFIG` variable chooses the
configuration file and is not an application setting.

For PostgreSQL, configure the YAML providers explicitly:

```yaml
database:
  provider: postgresql
search:
  provider: postgresql_fts
```

Then set `TEXORYN_DATABASE_URL` in the API, worker, and Alembic process
environments, for example to a URL with the `postgresql://` scheme and a
database name. The application uses the `psycopg` 3 driver. Do not put
credentials in YAML, command-line arguments, logs, or capability responses.
SQLite continues to use `TEXORYN_DATABASE_PATH`; that setting is not used by
PostgreSQL.

The validated `database.provider`, `storage.provider`, `parser.provider`,
`search.provider`, `jobs.provider`, `llm.provider`, embedding provider, and
vector-store provider are exposed by `/api/v1/capabilities`. Environment
overrides cannot select unsupported providers or an incompatible database /
vector-store combination.

## Secrets and generated files

API keys, passwords, and other secrets must be injected into the process
environment or a secret manager. The schema rejects secret fields; the
initializer never reads a key into the generated file. Error messages omit
input values and do not echo malformed YAML contents. Do not commit credentials
or environment files.

`texoryn init` creates a new file atomically with private file permissions and
refuses to overwrite an existing file. There is no overwrite flag; choose
another `--config` path or handle the existing file deliberately yourself.
The initializer does not touch `.env`, application data, migrations, or parser
files.

## Initialization and startup

Interactive setup:

```bash
texoryn init
```

The wizard presents SQLite (the default) and PostgreSQL, prompts for
environment, data directory, optional OpenAI generation, optional semantic
search and its supported providers, and optional parser runtime paths. It
writes the matching
`sqlite`/`sqlite_fts` or `postgresql`/`postgresql_fts` provider pair. The
wizard never prompts for or writes connection credentials; set
`TEXORYN_DATABASE_URL` separately.

Non-interactive setup is deterministic and uses development/local defaults:

```bash
texoryn init --non-interactive --config texoryn.yaml
```

Available initialization options include `--environment`,
`--data-dir`, `--llm-provider {disabled,openai}`, `--parser-executable`,
`--pdfium-dir`, `--host`, and `--port`. Invalid or incomplete production
configuration fails without creating the file. Non-interactive mode does not
wait for terminal input.

Apply database migrations explicitly, then start the API and worker as needed:

```bash
alembic upgrade head
texoryn api
texoryn worker
```

The API and worker use the same configuration loader, schema validation,
environment precedence and existing A9.2 composition root. Direct startup
works as well:

```bash
TEXORYN_CONFIG=/absolute/path/texoryn.yaml uvicorn app.main:app
```

The legacy `texoryn-app` command remains an alias. Alembic migrations are
never applied automatically.

## Scope and limitations

SQLite and PostgreSQL are relational database choices. SQLite uses FTS5;
PostgreSQL uses native full-text search and does not use or require FTS5.
PostgreSQL support and its tested version range are subject to the real-service
integration validation recorded in [`postgresql.md`](postgresql.md).
Provider selection does not migrate data between databases. Alternative
parsers, object storage, brokers, vector databases, embeddings, other LLMs,
frontend integrations, and orchestration frameworks remain unsupported
outside the explicitly listed semantic providers. Hybrid retrieval,
reranking, and query transformation are not implemented. Configuration does
not enable OCR; the worker continues to invoke the Rust parser with OCR disabled.

Health and capability endpoint semantics, including the distinction between
configuration and runtime availability, are documented in
[`health-and-capabilities.md`](health-and-capabilities.md).
