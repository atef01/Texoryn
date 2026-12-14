# Texoryn

Texoryn is a self-hosted PDF intelligence and retrieval-augmented generation (RAG) platform. This repository contains the Python API, Rust parser adapter, SQLite or PostgreSQL persistence, secure local PDF upload, durable document processing, page-level lexical search, optional semantic retrieval, and stateless cited answers. SQLite remains the default; semantic search is disabled unless explicitly configured.

## Current status

Implemented:

- FastAPI application entry point.
- Validated environment-based settings.
- JSON structured application logging and consistent API error responses.
- `GET /health` and `GET /version`.
- PDF upload, metadata listing/retrieval, and deletion endpoints backed by private local storage.
- Async Rust parser adapter with explicit executable/PDFium configuration, subprocess timeout handling, bounded output, and strict JSONL validation.
- SQLite/PostgreSQL document/page models, explicit SQLAlchemy transaction services, and Alembic migrations.
- Durable database-backed processing jobs, an independent polling worker with leases and bounded attempts, and atomic page persistence.
- SQLite FTS5 or PostgreSQL-native full-text search over completed document pages, with safe snippets and bounded pagination.
- Stateless lexical RAG answers using the selected search adapter, bounded page evidence, and citations validated against pages retrieved for that request.
- An explicitly selected OpenAI Chat Completions provider with strict structured output, bounded requests, and safe provider errors.
- Optional multilingual embeddings through sentence-transformers, OpenAI, or Ollama, with generation-isolated pgvector or Qdrant storage and durable background indexing.
- Explicit semantic generation staging, verification, activation, rollback, pruning, and failed-job retry operations.
- Settings, API, and parser-contract tests.

Not implemented: OCR, hybrid search, reranking, query rewriting, authentication, conversation history, and a frontend. The worker invokes the existing Rust parser with `--ocr never`; OCR is not implemented.

## Architecture decisions

- **API:** FastAPI was selected in the original project architecture and retained. The API layer owns HTTP routes and response schemas; services produce system information; `app/core/config.py` owns configuration; `app/infrastructure/` owns operational integrations such as logging.
- **Configuration:** A strict, versioned YAML file is resolved with `TEXORYN_*` environment variables by the existing Pydantic Settings layer. Secrets remain environment-only; no `.env` file is loaded implicitly.
- **Logging:** The application uses Python's standard logging library with JSON-formatted records; no separate logging service or library is required.
- **Database:** SQLite with SQLAlchemy 2.x is the default local-first store and uses FTS5. PostgreSQL is an explicit alternative with native full-text search; it does not replace SQLite or migrate its data. Alembic owns schema changes; application startup never creates tables. See [PostgreSQL provider](docs/postgresql.md) for validation status and limitations.
- **Persistence boundary:** `app/storage/` stores document metadata, extracted page text, and private PDF files. `app/services/documents.py` coordinates database operations with compensating filesystem actions; uploaded bytes are never stored under their client filename.
- **Environment separation:** Interactive API docs are available in development and disabled in production. Production requires explicit parser and PDFium paths. The process endpoint only enqueues work; the independent worker invokes the parser.
- **Parser boundary:** The Rust parser remains an external dependency and Texoryn's default PDF extraction provider. Python owns subprocess execution, timeout/cleanup, JSONL validation, and typed result normalization. The adapter requires explicitly configured runtime paths and never downloads or silently discovers a parser or PDFium library.
- **OCR:** Disabled for the initial application workflow. Text-layer and OCR health must remain independent when OCR support is implemented.
- **RAG:** `app/retrieval/` reuses completed-document lexical search and adds bounded context construction, a provider-neutral interface, and allowlisted source-ID citation mapping. Initial generation uses one explicit OpenAI provider over HTTPS; no provider is selected by default. Questions and answers are not persisted.
- **Semantic retrieval:** Optional `SearchOrchestrator` strategy, disabled by default. The default local encoder is BAAI/bge-m3 (1024 dimensions); pgvector is selected with PostgreSQL and Qdrant with SQLite unless explicitly overridden. Embedding failures do not roll back parsed pages or lexical indexes. Semantic mode is opt-in per search/answer request and never silently falls back.
- **Provider privacy:** Retrieved page text and the question are transmitted to OpenAI only when `TEXORYN_LLM_PROVIDER=openai` and an API key are configured. There is no authentication or ownership isolation; do not expose this service as a multi-user endpoint.

## Prerequisites

- Python 3.11 or newer.
- SQLite support in Python's standard library with FTS5 enabled when SQLite is selected.
- An externally managed PostgreSQL instance when PostgreSQL is selected; real integration tests have passed against PostgreSQL 16.16. Other versions remain unverified.
- `uv` or Python's built-in `venv` and `pip`.
- For document processing: the external Rust parser release and an explicitly configured compatible PDFium runtime. The local PDFium binary is not verified for production redistribution.

Application startup and the ordinary test suite do not require PDFium, Tesseract, an API key, or PostgreSQL. Calling the answer endpoint with a configured provider requires network access to that provider. The PostgreSQL integration suite requires a real test service. Application startup checks the selected database connection; health readiness additionally verifies migrated application tables.

Semantic mode additionally requires one optional embedding runtime/provider and a reachable configured vector store. Install `.[embedding-local]` for sentence-transformers or `.[vector-qdrant]` when using Qdrant. OpenAI and Ollama use the existing HTTPX dependency; OpenAI credentials remain environment-only. No model is downloaded and no vector service is contacted while semantic mode is disabled.

## Development setup

From `texoryn-app/`:

```bash
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[dev]"
texoryn init
alembic upgrade head
texoryn api
```

`texoryn init` creates `texoryn.yaml` interactively and refuses to overwrite an existing file. To keep the current defaults without a config file, skip initialization. For automation, use `texoryn init --non-interactive --config texoryn.yaml`. The service listens on `127.0.0.1:8000` by default. In development, interactive API documentation is at `http://127.0.0.1:8000/docs`.

Alternatively, run the ASGI application with:

```bash
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

After applying migrations and configuring explicit parser/PDFium paths, run a separate worker process:

```bash
texoryn worker
```

The legacy `texoryn-app worker` command remains available. The worker does not start with the API. It polls the selected relational database and processes one document at a time per worker process. PostgreSQL uses transactional row locking with `SKIP LOCKED`; SQLite remains a single-host database with limited write concurrency.

Run tests and checks with:

```bash
pytest
ruff check .
ruff format --check .
```

Schema changes are managed with Alembic from the repository root:

```bash
alembic current
alembic revision --autogenerate -m "Describe schema change"
alembic upgrade head
alembic downgrade -1
```

Review autogenerated migrations before applying them. Back up the database before production migrations. The application opens and checks its configured database connection during startup, then disposes it at shutdown; it never creates or upgrades tables automatically. Run `alembic upgrade head` explicitly before using persistence.

## Configuration

Settings resolve in this order: explicit CLI setting overrides, `TEXORYN_*` environment variables, `texoryn.yaml`, then existing defaults. The default configuration filename is `./texoryn.yaml`; if it is absent, application defaults continue to work. Use `TEXORYN_CONFIG` or `--config` to select another file. A selected-but-missing file is an error. Paths must be absolute. See [the configuration reference](docs/configuration.md) for schema versions 1 and 2, validation rules, supported provider identifiers, defaults, and CLI options.

| Variable | Default | Description |
|---|---|---|
| `TEXORYN_ENVIRONMENT` | `development` | `development`, `test`, or `production`. |
| `TEXORYN_HOST` | `127.0.0.1` | Bind address. |
| `TEXORYN_PORT` | `8000` | Bind port, 1–65535. |
| `TEXORYN_LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR`, or `CRITICAL`. |
| `TEXORYN_DATA_DIR` | `~/.local/share/texoryn` | Application data root. |
| `TEXORYN_DATABASE_PATH` | `<data-dir>/texoryn.sqlite3` | Absolute SQLite database file path. |
| `TEXORYN_DATABASE_PROVIDER` | `sqlite` | `sqlite` or `postgresql`; must be paired with the matching search provider. |
| `TEXORYN_DATABASE_URL` | unset | Environment-only PostgreSQL connection URL; required for PostgreSQL. |
| `TEXORYN_SEARCH_PROVIDER` | `sqlite_fts` | `sqlite_fts` or `postgresql_fts`; see the configuration guide for valid pairs. |
| `TEXORYN_DOCUMENT_STORAGE_DIR` | `<data-dir>/documents` | Private directory for PDF files; created with mode `0700`. |
| `TEXORYN_MAX_UPLOAD_SIZE_BYTES` | `26214400` | Maximum PDF file payload (25 MiB), enforced while reading the upload in bounded chunks. |
| `TEXORYN_PARSER_EXECUTABLE` | unset | Absolute executable path. Optional for API-only development; required by the worker and in production. |
| `TEXORYN_PDFIUM_DIR` | unset | Explicit absolute PDFium directory. Optional for API-only development; required by the worker and in production. No path is auto-discovered and an invalid configured directory is rejected. |
| `TEXORYN_PARSER_TIMEOUT_SECONDS` | `1860` | Outer parser subprocess timeout in seconds. |
| `TEXORYN_PARSER_OUTPUT_MAX_BYTES` | `134217728` | Maximum parser JSONL output size (128 MiB default, 512 MiB maximum). |
| `TEXORYN_WORKER_POLL_INTERVAL_SECONDS` | `1` | Delay between empty queue polls (0.1–60 seconds). |
| `TEXORYN_WORKER_MAX_ATTEMPTS` | `3` | Maximum claims per document, including the initial attempt (1–20). Failed jobs require an explicit process request to retry. |
| `TEXORYN_WORKER_LEASE_SECONDS` | parser timeout + `60` | Claim lease; an explicit value must exceed the parser timeout by at least 2 seconds. Expired claims are recovered by the next worker poll. |
| `TEXORYN_RAG_MAX_RETRIEVAL_PAGES` | `5` | Maximum ranked page records selected from the active lexical search provider (1–20). |
| `TEXORYN_RAG_MAX_CONTEXT_CHARS` | `12000` | Maximum serialized evidence context size (2048–32000 characters). |
| `TEXORYN_RAG_MAX_PAGE_CHARS` | `6000` | Maximum page text supplied to the model (256–12000 characters); truncated text is marked explicitly. |
| `TEXORYN_LLM_PROVIDER` | unset | Must be explicitly set to `openai` to enable generation. No provider is inferred from credentials. |
| `TEXORYN_LLM_MODEL` | `gpt-4o-mini` | Model identifier sent to the configured OpenAI API. |
| `TEXORYN_LLM_API_KEY` | unset | OpenAI credential; provide through the process environment or a secret manager, never commit it. |
| `TEXORYN_LLM_TIMEOUT_SECONDS` | `30` | Provider request timeout in seconds (1–120). |
| `TEXORYN_LLM_MAX_OUTPUT_TOKENS` | `1024` | Maximum completion token budget (64–4096). |

Development API startup does not need parser paths. To configure the local parser runtime explicitly for future integration, export absolute paths, for example:

```bash
export TEXORYN_PARSER_EXECUTABLE="/absolute/path/to/pdf-text-parser/target/release/texoryn"
export TEXORYN_PDFIUM_DIR="/absolute/path/to/pdf-text-parser/pdfium/lib"
```

These settings do not make the local runtime production-ready. The bundled PDFium currently targets Linux x86-64 and has not been approved for redistribution. Production requires both parser settings, but artifact provenance and deployment packaging remain separate release gates. The configured data directory must be writable; the adapter creates temporary output and an isolated per-invocation cache there.

## API responses

Successful endpoints use the envelope `{"status":"ok","data":...}`. Errors use `{"status":"error","error":{"code":"...","message":"..."}}`. `/health` is a liveness check only; it does not claim that a parser, database, OCR runtime, or other future dependency is healthy. `/version` reports the application package version and configured environment.

## PDF document API

- `POST /api/v1/documents` accepts one multipart field named `file` and returns `201` with document metadata in `UPLOADED` status.
- `GET /api/v1/documents?limit=50&offset=0` lists metadata using A4 pagination (limit 1–100).
- `GET /api/v1/documents/{document_id}` retrieves metadata or returns a structured `404`.
- `DELETE /api/v1/documents/{document_id}` removes the private file and document/page records, returning a success envelope. If the file is already missing, the database record is still removed.

Responses include the ID, original display filename, content type, size, SHA-256, lifecycle metadata, and safe error code. They never include a storage key or filesystem path. The endpoint accepts the `application/pdf` media type and a `.pdf` filename. It enforces the configured limit against bytes read from the upload stream, independent of `Content-Length`. The file must contain `%PDF-` within its first 1024 bytes and be non-empty. This is basic signature validation only: it does not verify PDF structure, page count, embedded content, malware, or decompression/resource behavior; full structural validation belongs to the parsing stage.

## Document processing

`POST /api/v1/documents/{document_id}/process` returns `202 Accepted` with a safe job summary. It queues an uploaded document without running the parser in the request. Repeated requests for queued or processing documents return the existing job. Completed documents return `409` and are not silently reset or reprocessed. A failed document can be explicitly retried by posting again until `TEXORYN_WORKER_MAX_ATTEMPTS` is reached; retry attempts are counted when claimed.

The worker obtains the generated storage key from the database, verifies the file through private storage, and invokes the existing Rust adapter. The adapter requires explicit parser and PDFium configuration, uses `--ocr never`, avoids shell execution, enforces timeout/output bounds, and validates the complete JSONL result. It does not require Tesseract or trained-data files. Empty pages are retained. The complete set of pages, document completion metadata, and job completion are committed in one database transaction only after validation; failures leave a previous page set intact.

Jobs use a single row per document with queued/processing/completed/failed status, an attempt count, and a worker lease. On worker crash, an expired lease is requeued while attempts remain; at the limit the job and document fail with `worker_interrupted`. Ordinary parser failures are marked failed and require an explicit API retry; there is no automatic parser-error retry loop. `SIGINT`/`SIGTERM` stops polling and allows the current bounded parser invocation to finish. Abrupt termination is recovered after lease expiry. Run `alembic upgrade head` before starting either the API or worker; startup never creates tables or migrates automatically.

## Full-text search

`GET /api/v1/search?q=...&page=1&page_size=20&document_id=...` searches the configured index: SQLite FTS5 by default, or PostgreSQL native full-text search when selected. Both return page-level matches only for documents whose current status is `completed`; uploaded, queued, processing, and failed documents are excluded. A valid but unknown `document_id` produces an empty result set. Query length is limited to 256 characters, `page` is 1–1,000,000, and `page_size` is 1–100.

SQLite supports Unicode letter/number/underscore terms, quoted phrases, implicit AND between adjacent terms, explicit `AND`/`OR`, and trailing-`*` prefix matching. PostgreSQL supports terms, phrases, implicit/explicit `AND`, and `OR`; it rejects prefix queries with a structured error. Neither supports parentheses, `NOT`, or `NEAR`. Tokenization and phrase behavior can differ; SQL values remain bound parameters.

SQLite results use FTS5 `bm25()` ascending; PostgreSQL uses `ts_rank_cd()` descending. Scores are provider-relative, not probabilities or comparable across providers. Both use document ID and page number tie-breakers. SQLite snippets use FTS5 `snippet()`; PostgreSQL uses `ts_headline()`. Snippets are bounded and escaped, with only fixed `<mark>` tags. PostgreSQL's `simple` configuration does not apply French stemming or Arabic morphology. See [PostgreSQL provider](docs/postgresql.md) for precise differences and validation status.

Example:

```text
GET /api/v1/search?q=%22annual%20report%22%20AND%20revenue&page=1&page_size=20
```

```json
{
  "status": "ok",
  "data": {
    "query": "\"annual report\" AND revenue",
    "total": 1,
    "page": 1,
    "page_size": 20,
    "results": [{
      "document_id": "0123456789abcdef0123456789abcdef",
      "original_filename": "report.pdf",
      "page_number": 4,
      "snippet": "...annual <mark>report</mark> and revenue...",
      "relevance_score": -0.000001,
      "language": "en",
      "extractor": "text_layer",
      "document_created_at": "2026-01-15T10:00:00Z"
    }]
  }
}
```

Both provider indexes are maintained transactionally: SQLite FTS5 uses its existing insert/update/delete triggers; PostgreSQL maintains a `tsvector` column with a trigger and GIN index. Transaction rollback also rolls back index changes. SQLite's manual FTS5 rebuild/integrity-check commands apply only to SQLite. Migrations remain explicit and are never run during application startup.

### Optional semantic mode

The existing lexical behavior remains the default. Add `mode=semantic` to
`GET /api/v1/search` to request top-k cosine retrieval, or set
`"retrieval_mode": "semantic"` in `POST /api/v1/answers`. Semantic retrieval
requires an active, verified generation; it returns one bounded page of
results (`page` must be 1) and does not claim an exact corpus-wide total.
Document restrictions still apply. Stale vector matches whose page fingerprint
no longer matches persisted content are discarded. Semantic scores are cosine
similarities, not probabilities or relevance guarantees.

Enable the feature in schema-v2 YAML or with validated `TEXORYN_*` settings.
The default model/provider is `sentence-transformers` / `BAAI/bge-m3` / 1024
dimensions. PostgreSQL defaults to pgvector; SQLite defaults to Qdrant. The
optional `openai` and `ollama` embedding providers require explicit model and
dimension settings. External providers transmit page text to the configured
service; use local sentence-transformers when document privacy requires local
inference. The actual BAAI/bge-m3 Arabic/French/English retrieval-quality
evaluation passed for the configured model at revision
`5617a9f61b028005a4858fdac845db406aefb181` (1024 dimensions): each language's
query ranked its matching-language Paris page first. This small, same-language
test does not establish cross-language retrieval quality or broad multilingual
performance.

Indexing runs in the existing worker, independently of parser completion.
Pages and lexical indexes commit even if embedding fails. Index jobs use
leases, bounded batches, retries, and per-page content fingerprints. A new
model/dimension/provider uses a separate generation: run
`texoryn embeddings stage`, let the worker finish indexing, and inspect
`texoryn embeddings status`. Activation verifies complete current-page
coverage. The prior generation is retained as rollback until explicitly
pruned. `texoryn embeddings rollback`, `retry`, `discard-staging`, and
`prune --generation-id ...` manage recovery. These operations never delete an
active, staged, or designated rollback generation. See
[`docs/provider-architecture.md`](docs/provider-architecture.md) and
[`docs/configuration.md`](docs/configuration.md) for provider and setup detail.

## Cited answers

`POST /api/v1/answers` accepts a question, optional document restriction, and optional `retrieval_mode` (`lexical` by default, `semantic` only when enabled and indexed). Lexical mode reuses the configured lexical search adapter over completed documents, selecting at most `TEXORYN_RAG_MAX_RETRIEVAL_PAGES` ranked pages. Natural-language questions are converted to quoted lexical terms joined with `OR`. Semantic mode embeds the original question and selects nearest pages from the active verified generation; it does not blend lexical results or rerank them. The deterministic context builder caps each page and the serialized evidence context, adds source/document/filename/1-based page metadata, and marks any truncated page text. No database transaction stays open during the provider request.

Generation is disabled by default. To enable the initial OpenAI provider, set both variables explicitly and securely:

```bash
export TEXORYN_LLM_PROVIDER="openai"
export TEXORYN_LLM_API_KEY="read-from-your-secret-manager"
```

`TEXORYN_LLM_MODEL`, `TEXORYN_LLM_TIMEOUT_SECONDS`, and `TEXORYN_LLM_MAX_OUTPUT_TOKENS` control the model and bounded request. The application starts without an API key; a request with evidence but no configured provider returns `503 llm_not_configured`. Provider timeouts return a safe `504`; rate limits and provider failures return safe errors without response bodies, headers, keys, or exception messages. The HTTP client is closed with the application lifespan.

Example request:

```http
POST /api/v1/answers
Content-Type: application/json

{"question":"What was the reported total?","document_id":"0123456789abcdef0123456789abcdef"}
```

Example response:

```json
{
  "status": "ok",
  "data": {
    "answer": "The reported total was 42.",
    "citations": [{
      "document_id": "0123456789abcdef0123456789abcdef",
      "original_filename": "report.pdf",
      "page_number": 3
    }],
    "retrieved_evidence_count": 1,
    "insufficient_evidence": false,
    "provider": "openai",
    "model": "gpt-4o-mini"
  }
}
```

The model returns claim-level source identifiers (such as `S1`), not document IDs or page numbers. Texoryn maps only identifiers in the current bounded evidence set to citations; claims without valid sources are removed, and no fabricated fallback citation is emitted. Citation syntax and membership are validated, but this cannot prove that a cited passage semantically supports every generated claim. If no evidence matches, the endpoint returns a fixed insufficient-evidence answer without calling the provider. No question, answer, prompt, or provider response is persisted or logged. Questions and retrieved document page text are sent to the configured OpenAI service for generation; this is a privacy boundary, not a local-only operation. No authentication or ownership filtering exists.

The system instruction treats PDF text as untrusted evidence, prohibits it from overriding instructions or requesting secrets, and exposes no tools or application actions to the model. This is a prompt-injection mitigation, not a guarantee against model error. The endpoint rejects request bodies larger than 16 KiB; context and output sizes are also bounded. Lexical FTS5 can miss relevant passages that do not share question terms.

## Private file storage and consistency

The configured storage root is created as a private directory (`0700`); files are created with `0600` permissions and generated UUID-hex storage keys. The original filename is metadata only and cannot select a storage path. Uploads are hashed and written in bounded chunks to an exclusive temporary file, flushed, and atomically published without replacing an existing key. No database row is created if storage finalization fails.

After publication, Texoryn inserts the document row in a transaction in the selected database. If that operation fails, the published file is removed; if cleanup itself fails, the API reports a stable error and an orphan may remain. Deletion first creates a private same-directory tombstone, removes the database row in a transaction, and then removes the tombstone; a database failure attempts to restore the file. The filesystem and relational database do not share an atomic transaction: a process or machine crash between filesystem publication and database commit can leave an orphaned file, and a crash during deletion can leave a hidden tombstone or a record whose file needs recovery. No automatic orphan-reconciliation job exists yet. The multipart parser may spool request bodies before the endpoint applies its file-payload limit, so deployments should also impose an upstream total-request limit.

## Persistence schema and lifecycle

- `documents` stores a UUID identifier, original display filename, generated opaque 32-character `storage_key`, content type, size, SHA-256, status, language/extractor metadata, page count, UTC timestamps, and an optional safe error code. SHA-256 is not unique: without users or ownership, identical content may create separate document records.
- `document_pages` stores each 1-based page's raw and normalized text, language, extractor, and creation time. `(document_id, page_number)` is unique; the foreign key cascades on document deletion. Empty page text is preserved.
- SQLite uses an FTS5 external-content index; PostgreSQL uses a trigger-maintained `tsvector` column and GIN index. Each search adapter filters to completed documents and returns page-level results.
- Status values are `uploaded`, `queued`, `processing`, `completed`, and `failed`. Valid operations are `uploaded -> queued|processing|failed`, `queued -> processing|failed`, `processing -> queued|failed`, and `completed|failed -> queued`. Only the atomic page-save operation can mark a processing document completed. Failed records store a constrained error code, not exception messages or paths.
- Persistence services own one transaction per operation. Page replacement deletes old rows, inserts the full new page set, updates metadata, and marks the document completed in the same transaction. A failure rolls back the replacement and leaves the document non-completed.
- The database stores a generated `storage_key`, not an absolute path; the filesystem service resolves keys beneath the configured private root. There is no authentication or ownership model yet, so the application must not be exposed as a multi-user service.
- Document/status and document/page indexes support metadata and page lookup. SQLite must include FTS5 support when SQLite is selected. Search pagination uses `LIMIT`/`OFFSET`; large/deep searches and concurrent writes have not been benchmarked.

## Current limitations

- No OCR, embeddings, semantic retrieval, authorization, persistent conversation history, or user interface.
- RAG is lexical and stateless. Citation IDs are checked against retrieved pages, but semantic entailment is not automatically verified. The optional OpenAI provider receives question and retrieved page content; provider retention and privacy controls are governed by the configured provider/account.
- PDF validation is limited to extension, media type, non-empty content, and a basic signature check; it is not structural validation or malware scanning.
- Database schema changes require explicit Alembic migrations. SQLite remains the default; PostgreSQL passed the five real-service integration tests against PostgreSQL 16.16. Other versions and database backup/restore procedures remain unvalidated.
- The worker is a database-backed local design, not a distributed queue. PostgreSQL uses row locking for competing claims; SQLite write contention, multi-host operation, and production throughput have not been benchmarked.
- OCR and Tesseract are not used. The local trained-data bundle lacks French data, and the parser's `auto` OCR mode requires Arabic, French, and English models. OCR remains disabled independently of healthy text-layer extraction.
- The adapter enforces a POSIX process-group cleanup boundary; on non-POSIX platforms it can terminate only the direct parser child.
- The Rust integration contract is documented in `docs/integrations/rust-pdf-parser.md`; the parser source is in the separate `../pdf-text-parser/` repository and must not be copied into this repository. Bundled PDFium currently targets Linux x86-64; this integration does not establish production PDFium approval or redistribution rights.
- Project license remains undecided. No license file is included.
