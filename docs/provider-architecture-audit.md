# Texoryn A9.1 Provider Architecture Audit

## Scope and evidence

This is a documentation-only audit of the A1–A8 implementation in `texoryn-app/`.
The audit does not change application code, dependencies, migrations, or the
external `pdf-text-parser/` repository. The audit baseline is A8 commit
`251fae04357148eeaf523e96107633ad8d9b9db4`.

The proposed provider architecture is described separately in
[`provider-architecture.md`](provider-architecture.md). References below are
to the current implementation, not a claim that future adapters exist.

## Current architecture findings

| Area | What exists in A1–A8 | Current coupling and boundary |
|---|---|---|
| API and composition | FastAPI routes for health/version, document upload/list/detail/process/delete, search, and answers. Consistent response envelopes and error handlers are in `app/api/`. | `app/main.py:create_app` is the composition root, but it constructs the SQLite engine, session factory, queue, search service, local storage workflow, and optional OpenAI provider itself. Only `LLMProvider` can currently be injected into `create_app`. Existing routes and response schemas are public contracts to preserve. |
| Relational database | SQLAlchemy models and transaction services; Alembic migrations; SQLite database path under the configured data directory. | `app/infrastructure/database.py:create_database_engine` accepts a path and always builds a SQLite URL, enables SQLite foreign keys, and uses SQLite connection settings. `UTCDateTime` has SQLite-specific conversion. Models and migration history have not been verified against PostgreSQL. |
| Document and job state | `documents`, `document_pages`, and `processing_jobs`; explicit status transitions; page replacement and completion in a transaction; jobs persisted in the database. | `app/storage/documents.py` and `app/ingestion/queue.py` use SQLAlchemy sessions and current schema directly. The database is the durable source of truth for document and job state. |
| Search | The existing SQLite FTS5 external-content page index and triggers; `SearchService` implements safe query compilation, completed-document filtering, BM25 ranking, snippets, and SQL pagination. | `app/search/service.py` contains FTS5 SQL (`MATCH`, `snippet`, `bm25`) and SQLite-specific assumptions. There is no `SearchProvider` protocol or backend selector. FTS5 is not a portable SQLAlchemy search backend. |
| PDF parsing | `RustParserAdapter` invokes the external Rust executable with explicit paths, no shell, OCR disabled, isolated temporary/cache paths, bounded process output, strict JSONL validation, and normalized typed page models. | The adapter is concrete: `DocumentWorker` defaults directly to `RustParserAdapter`. No parser protocol or alternate parser adapter exists. This Rust parser is the default and only implemented parser. OCR remains disabled; text-layer and OCR health are not independent probes today. |
| Document storage | `LocalFileStorage` stores generated-key PDFs under a private local directory, resolves a verified path for parser use, and provides tombstone/restore operations around database deletion. | `DocumentWorkflow` coordinates local filesystem operations and SQL-backed `DocumentService` transactions. File/database consistency requires compensation because they cannot share a transaction. No object-storage adapter exists. |
| Processing | Separate `texoryn-app worker` process polls the database queue, claims jobs with leases, executes one parser task at a time, and persists completion atomically. | Queue transitions and worker lifecycle are tightly coupled to SQLAlchemy models and the local parser/storage implementations. The current worker is a database-backed local queue, not a message broker or general workflow engine. |
| RAG and LLM | `AnswerService` reuses `SearchService`, builds bounded page context, maps only retrieved source IDs to citations, and calls the async `LLMProvider` protocol. `OpenAIChatProvider` is the sole concrete provider. | This is the one established provider seam. `app/main.py` selects OpenAI only when both `TEXORYN_LLM_PROVIDER=openai` and a key are configured; application startup without credentials is supported. Provider errors map to safe API errors. |
| Embeddings and vector search | None. | No chunking, embedding model, vector schema, or vector database is implemented. |
| Frontend and orchestration | API only; RAG is direct Python orchestration in `AnswerService`. | No Texoryn Web or Chainlit client, LangChain, or LangGraph integration is present. These are not interchangeable infrastructure providers. |
| Health and capability discovery | `/health` is liveness; `/version` reports application version/environment. Startup checks the configured SQLite connection. | There is no provider readiness endpoint, parser health probe, capability registry, or independent OCR health. Liveness must not be presented as dependency health. |
| Configuration and dependencies | Pydantic Settings reads `TEXORYN_*`; paths are validated as absolute; selected values have bounded validation. Dependencies are declared in `pyproject.toml`. | Configuration is environment-only; there is no `texoryn init` command or provider configuration file. SQLite is the only selectable database/search backend; OpenAI is explicit and optional. The dependency list does not include PostgreSQL, vector, broker, frontend, or orchestration integrations. |
| Deployment | No Dockerfile or Compose file exists. API and worker are separate processes; the Rust parser and PDFium are external runtime dependencies. | Current documented parser/PDFium bundle targets Linux x86-64. Container boundaries and runtime packaging have not been implemented or verified. |

### API and data behavior to preserve

- Existing endpoints and their envelope, status codes, validation, and
  response fields are documented in `README.md` and implemented in
  `app/api/routes/` and `app/api/schemas.py`.
- FTS5 searches only documents currently in `completed` status. Search uses
  bounded page/page-size pagination and stable BM25/document/page ordering.
- Answer retrieval uses that same search service. It does not open a database
  transaction across the LLM request; no conversation state is persisted.
- The database remains authoritative for document/job lifecycle. The queue
  broker, if ever introduced, must not become a competing source of truth.
- The Rust parser adapter is the default PDF extraction path. Python owns
  subprocess execution and strict output validation. The parser repository
  remains external and unchanged.
- Text-layer extraction and OCR are distinct capabilities. The current worker
  requests `--ocr never`; this proves neither OCR availability nor health.

## Coupling assessment

The code is a small, explicit composition rather than a plugin system. Its
primary provider coupling is at concrete constructor calls in `app/main.py`
and `app/ingestion/worker.py`. Infrastructure-specific SQL also reaches
services: FTS5 statements live in the search service, and queue methods
transition ORM records directly. Storage workflow code spans the database
service and filesystem compensation protocol.

The most useful first abstractions are therefore narrow application-owned
contracts at those call sites, not a universal plugin framework:

1. Isolate engine/session construction behind a database factory, while keeping
   Alembic migrations dialect-aware and explicitly operated.
2. Formalize the existing LLM protocol as the template for dependency
   injection, preserving the existing OpenAI behavior.
3. Add a parser protocol over the existing typed `ParserResult` contract and
   inject it into the worker; keep `RustParserAdapter` as the default.
4. Define search and storage seams only when there is an implemented second
   adapter to exercise them. In particular, do not claim portable FTS behavior
   while SQL uses FTS5 directly.
5. Keep durable job state transitions in the relational database. A future
   broker is a delivery/wakeup transport around that state, not the workflow
   definition or system of record.

## Provider implementation status

| Category | Implemented and exercised | Not implemented |
|---|---|---|
| Database | SQLite + SQLAlchemy + Alembic | PostgreSQL |
| Parser | External Rust parser adapter | PyMuPDF, Docling, Marker, or other parser adapters |
| Document storage | Private local filesystem | S3-compatible/object storage |
| Search | SQLite FTS5 | PostgreSQL full-text, hosted/local search service |
| Vector database | None | Qdrant, pgvector, Chroma |
| Embeddings | None | BGE-M3 or any embedding provider |
| LLM | Explicit optional OpenAI Chat Completions | Ollama and other remote/local providers |
| Job delivery | Database-backed queue and polling worker | RabbitMQ, Kafka |
| Frontend | API only | Texoryn Web, Chainlit |
| AI orchestration | Direct Python | LangChain, LangGraph |

Names in the right column are target choices only. They are not supported
providers until an adapter is implemented, integration-tested, documented, and
included in dependency/runtime setup.

## Principal risks and constraints

- **Data/backend switching:** existing Alembic revisions, SQL expressions,
  database connection settings, FTS5 triggers, and job-claim behavior are
  SQLite-oriented. A provider selector alone cannot make PostgreSQL compatible.
- **Search mismatch:** FTS5 is part of the current data schema and search
  contract. A different relational database may need a distinct index,
  migrations, tokenizer/query semantics, ranking behavior, and index rebuild.
- **Job delivery guarantees:** publishing to a broker and updating SQL state
  cannot be made atomic without an outbox or equivalent protocol. Duplicate
  delivery and worker idempotency need explicit handling.
- **Storage consistency:** local storage has compensating tombstone operations.
  Object storage has different visibility, retry, and delete semantics; do not
  imply it participates in SQL transactions.
- **Model/index compatibility:** vectors are not present. Future embedding
  model changes may alter dimensions and semantic space; existing vectors
  cannot be safely reinterpreted as a new model.
- **Secrets and privacy:** generated configuration must contain provider names,
  non-secret settings, and environment-variable references only. The optional
  OpenAI provider transmits the question and selected document text externally.
- **Runtime health:** a dependency's configured name or static capability is
  not proof that its runtime is reachable or its data assets are complete.
  Text-layer and OCR health must remain independent.
- **Platform packaging:** the existing bundled PDFium targets Linux x86-64.
  Parser/PDFium compatibility and redistribution must be checked for each
  image/architecture; Docker does not make an incompatible binary portable.
- **API compatibility:** provider selection must not silently change existing
  response contracts, document lifecycle, search ranking semantics, or the
  behavior of an unconfigured LLM.

## Audit conclusion

Keep the current SQLite + FTS5 + local storage + Rust parser + database worker +
optional OpenAI combination as the known local profile. Introduce explicit
construction/injection seams incrementally, but do not add configuration
choices for providers that cannot yet pass the existing contracts. The next
implementation should first make the current concrete components injectable
without changing defaults or behavior; independent provider adapters follow
only when their compatibility and data migration are designed and tested.
