# Texoryn Provider Architecture

## Status and goals

This document records the A9 provider architecture, A10 PostgreSQL extension,
A11 retrieval orchestration, and A12 optional semantic retrieval. SQLite
remains the default and fully supported local option; PostgreSQL is an
alternative relational provider paired with PostgreSQL native full-text
search. See
[`postgresql.md`](postgresql.md) for validation details.

Design principles:

- Keep SQLite as the default and fully working local option; PostgreSQL is an
  explicit alternative, not a fallback.
- Preserve the external Rust parser as the default and only current PDF parser.
- Keep database state authoritative for documents and durable job lifecycle.
- Keep OpenAI optional; application startup must never require AI credentials.
- Inject concrete dependencies at the application composition root.
- Add the smallest stable interfaces needed to support a tested second adapter.
- Do not use dynamic plugin discovery or automatic provider fallback in the
  initial architecture.
- Preserve existing API schemas, endpoints, status transitions, ranking, and
  error contracts unless a separately approved API version explicitly changes
  them.
- Do not couple provider choices to container choices.

## Current component diagram (SQLite baseline; A11 search path)

```text
                  +------------------------------+
                  | FastAPI API: search/answers  |
                  +-----------+------------------+
                              |
               +--------------+---------------+
               |                              |
               v                              v
         Search route                  AnswerService
               |                              |
               +------> SearchOrchestrator <--+
                              |
                        SearchAdapter
                         /         \
              SQLite FTS5        PostgreSQL FTS
                         \         /
                       configured DB

         DocumentWorkflow       ProcessingQueue
                |                    |
        LocalFileStorage       SQLAlchemy DB
                                     ^
                                     |
        DocumentWorker -> RustParserAdapter
                          (external Rust executable)
                |
       optional semantic index jobs
          /                 \
 EmbeddingProvider       VectorStore
 (local/OpenAI/Ollama) (pgvector/Qdrant)
```

The worker is a separate process and independently constructs the configured
database engine/session factory, local file storage, queue, and Rust parser
adapter through `app/composition.py`. The API constructs the retrieval and
document services and optional LLM provider in its FastAPI lifespan. A9.2 adds
application protocols for persistence, storage, parsing, search, and jobs; the
LLM protocol was already present.

## Proposed component diagram

```text
                    texoryn.yaml / texoryn init
                                   |
                                   v
                    Application composition root
                    (API and worker use same config)
                                   |
       +-------------+-------------+--------------+-------------+
       |             |             |              |             |
       v             v             v              v             v
 Relational DB     Document store  PDF parser    Search index       LLM provider
 SQLite [default]  Local [now]     Rust [default] SQLite FTS5       OpenAI [now]
 PostgreSQL [A10]  Object store    Compatible     PostgreSQL native  Ollama/remote
                                   parsers [future] FTS [A10]         [future]
       |             |             |              |
       +-------------+-------------+--------------+
                                   |
                          RAG / ingestion services
                    direct Python orchestration [now]
                      LangChain/LangGraph [future]
                                   |
             +---------------------+-------------------+
             |                     |                   |
       Database job queue     Optional broker       Frontend client
       [now, source of truth]  RabbitMQ/Kafka        API only [now]
                              [future delivery]      Web/Chainlit [future]
```

Semantic indexing and vector retrieval are optional components, separate from
page-level lexical FTS. They must not be implied by selecting an LLM or
orchestration library. Semantic search remains disabled by default.

## Interface responsibilities

These are application-owned contracts. A9.2 implemented the initial
`DocumentRepository`, `DatabaseProvider`, `DocumentStorage`, `ParserProvider`,
`SearchProvider`, and `ProcessingJobProvider` protocols alongside the existing
`LLMProvider`. A11 refines the search boundary into `SearchProvider` and
`SearchAdapter`; A12 adds embedding and vector-store contracts. Public methods
use typed application values and stable errors rather than vendor SDK objects,
subprocess output, or HTTP response types.

| Contract | Minimum responsibility | Current implementation / notes |
|---|---|---|
| `DatabaseProvider` / database factory | Check connectivity and required worker schema; own process-level database cleanup. `DocumentRepository` exposes transactional document/page operations. Alembic remains explicit and separate. | The shared factory selects `SQLiteDatabase` (default) or `PostgreSQLDatabase`. Both use existing SQLAlchemy models, service interfaces, engine/session lifecycle, and explicit Alembic migrations. |
| `DocumentStorage` | Store an upload under an opaque key; resolve a worker-readable file; prepare/finalize/restore deletion or provide equivalent explicit compensation. | `LocalFileStorage` implements private local files and tombstone operations. Object storage must stage data to a private path for the existing parser and must not expose bucket/key internals through the API. |
| `ParserProvider` | Accept a PDF path; return normalized page records and parser metadata; use safe parser error categories. | `RustParserAdapter` implements the protocol as the default adapter, unchanged in CLI/protocol behavior. Alternate parsers must normalize into the same `ParserResult` and pass equivalent tests. |
| `SearchProvider` / `SearchAdapter` | The provider-independent retrieval service accepts typed `SearchRequest` values and returns typed page results, pagination, ranking, and capability metadata. The adapter protocol owns query execution and availability. | `SearchOrchestrator` translates requests; `SearchService` uses SQLite FTS5 and `PostgreSQLSearchService` uses `tsvector`, `websearch_to_tsquery`, GIN, `ts_rank_cd`, and `ts_headline`. Query behavior and ranking are not identical. |
| `EmbeddingProvider` | Embed bounded document/query batches and expose stable provider/model identity, dimensions, and normalized finite vectors. | `sentence-transformers`, OpenAI, and Ollama adapters are selected explicitly; sentence-transformers loads lazily. Provider failures do not fail lexical retrieval or parsed-page persistence. |
| `VectorStore` | Initialize a generation, upsert/delete/query vectors with source document/page metadata, dimension checks, bounded retrieval, and health. | pgvector and Qdrant adapters isolate their storage APIs. Each generation records embedding identity and page fingerprints; incompatible vectors are never mixed. |
| `LLMProvider` | Generate a bounded structured completion from explicit system/user inputs and output limits; return provider/model identifiers and safe typed errors. | Current `app/llm/provider.py:LLMProvider` and `OpenAIChatProvider` form the existing seam. Preserve explicit opt-in and current API behavior. |
| `ProcessingJobProvider` | Enqueue, query, claim with a lease, complete, fail, interrupt, retry, and recover stale jobs while preserving DB-authoritative state. | `ProcessingQueue` implements the protocol using the existing database transactions. The worker's polling loop remains orchestration; this is not a broker. |
| Frontend client | Consume the versioned HTTP API; own its UI/session state separately. | API only today. A web frontend or Chainlit integration is a client/deployment choice, not a backend data provider. |
| Orchestration strategy | Run the application-owned retrieval/context/generation pipeline and preserve domain policies. Frameworks may wrap or compose that pipeline, not replace provider contracts or database state. | `SearchOrchestrator` and `AnswerService` are direct Python services. LangChain and LangGraph are optional future integrations and not configured providers today. |

### Contract sketches

The original A9.1 signatures below describe the intent; later status sections
describe implemented methods and current method names. A12 embedding and
vector-store contracts are implemented in `app/embeddings/` and
`app/vectorstores/`.

```python
class ParserProvider(Protocol):
    async def parse(self, pdf_path: Path, options: ParseOptions) -> ParsedDocument: ...


class DocumentStore(Protocol):
    def store(self, source: BinaryIO, metadata: UploadMetadata) -> StoredObject: ...
    def stage_for_processing(self, key: StorageKey, workspace: Path) -> Path: ...
    def prepare_delete(self, key: StorageKey) -> DeleteToken: ...
    def finish_delete(self, token: DeleteToken) -> None: ...
    def restore_delete(self, token: DeleteToken) -> None: ...


class SearchProvider(Protocol):
    def retrieve(self, request: SearchRequest) -> SearchPage: ...


class SearchAdapter(Protocol):
    def search(self, query: str, *, page: int, page_size: int, ...) -> SearchPage: ...


class EmbeddingProvider(Protocol):
    async def embed(self, texts: Sequence[str]) -> EmbeddingBatch: ...


class VectorStore(Protocol):
    async def upsert(self, chunks: Sequence[EmbeddedChunk]) -> None: ...
    async def query(self, vector: Sequence[float], limit: int) -> Sequence[PageEvidence]: ...


class JobStore(Protocol):
    def enqueue(self, document_id: DocumentId) -> Job: ...
    def claim(self, worker_id: WorkerId, lease: timedelta) -> Job | None: ...
    def complete(self, job_id: JobId, pages: Sequence[ParsedPage]) -> None: ...
    def fail(self, job_id: JobId, error: SafeErrorCode) -> None: ...
```

The database factory should provide engine/session resources and deterministic
disposal rather than exposing a vendor-specific connection to domain services.
The existing `LLMProvider.generate(...)` contract remains the reference for
bounded asynchronous calls and safe provider errors. A common mandatory
`health()` method is not needed on every provider: probe only the selected
runtime capabilities and distinguish a capability declaration from a live
probe. Frontend and orchestration are configuration strategies, not
infrastructure APIs that require a universal `Provider` base class.

### Health and capabilities

Separate three concepts:

1. **Capability declaration:** static facts such as parser supports text-layer
   extraction, search supports phrase queries, or a provider supports
   structured output. It describes adapter functionality, not live health.
2. **Health probe:** bounded observation of a configured dependency (for
   example, database connection, parser executable/PDFium asset presence, or
   local LLM credential configuration). Probes must not disclose secrets or
   document contents; Texoryn does not probe OpenAI connectivity.
3. **Application readiness:** whether required dependencies for the selected
   mode are available. An optional, unused LLM must not prevent API startup.

`/health` remains process liveness. A9.4 adds `/health/ready`,
`/health/dependencies`, and `/api/v1/capabilities`; the exact status semantics
and response contracts are in [`health-and-capabilities.md`](health-and-capabilities.md).
Readiness requires only the database and local storage. Detailed status keeps
text-layer extraction separate from OCR: extraction continues to force
`--ocr never`, while OCR remains disabled and blocked by PNG encoding failure,
missing bundled French trained data, and `auto` requiring Arabic, French, and
English data.

## Initial adapter mapping and support status

| Category | Current default and status | Future candidates, not implemented |
|---|---|---|
| Relational database | SQLite / SQLAlchemy / Alembic — **implemented, default**; PostgreSQL / SQLAlchemy / Alembic — **A10 adapter; validation status in PostgreSQL guide** | None in this milestone |
| PDF parser | External Rust parser — **implemented and default** | Compatible external parsers such as PyMuPDF, Docling, Marker |
| Document storage | Private local filesystem — **implemented** | S3-compatible/object storage |
| Search | SQLite FTS5 — **implemented**; PostgreSQL native full-text — **A10 adapter; validation status in PostgreSQL guide** | External search services |
| Vector database | pgvector with PostgreSQL; Qdrant by default with SQLite — **A12 implemented, optional and disabled by default** | No additional backends |
| Embeddings | sentence-transformers / BAAI-bge-m3 by default; OpenAI and Ollama alternatives — **A12 implemented, optional and disabled by default** | No additional providers |
| LLM | OpenAI Chat Completions — **implemented, opt-in** | Ollama, compatible remote providers |
| Message broker | Database-backed polling queue — **implemented** | RabbitMQ, Kafka |
| Frontend | API only — **implemented** | Texoryn Web, Chainlit |
| AI orchestration | Direct Python — **implemented** | LangChain, LangGraph |

The first adapter refactors wrapped existing implementations with minimal
behavior changes. Do not fork or reimplement the Rust parser. It remains the
default parser when optional parser adapters are later introduced.

## A9.3 versioned configuration and `texoryn init`

Status: A9.3 implemented versioned configuration; A10 adds the PostgreSQL
provider pair. The canonical reference, including fields, defaults,
environment mapping and CLI invocation, is
[`configuration.md`](configuration.md).

The application accepts schema version 1 YAML only. Database/search pairs are
`sqlite` + `sqlite_fts` (default) or `postgresql` + `postgresql_fts`; secrets
are environment-only. Other provider identifiers remain limited to `local`,
`rust`, `database`, and optional `openai`; an absent/null LLM provider disables
generation. API-only frontend
and direct Python orchestration are fixed behavior, not configurable providers.
Unknown versions, providers, fields, duplicate keys and invalid values fail
before the API or worker constructs resources.

```yaml
version: 1
database: {provider: sqlite, path: null}
storage: {provider: local, directory: null}
parser: {provider: rust, executable: null, pdfium_dir: null}
search: {provider: sqlite_fts}
jobs: {provider: database}
llm: {provider: null, model: gpt-4o-mini}
```

CLI setting overrides take precedence over `TEXORYN_*` environment values,
which override YAML, which overrides existing application defaults. Secrets,
including the OpenAI API key, are environment-only and are not representable
in the schema. `texoryn init` offers interactive and deterministic
non-interactive modes, atomically creates new files without overwriting, and
does not migrate data or change provider runtime behavior.

### Compatibility matrix

This matrix describes architectural compatibility, not current support.

| Combination | Compatibility / constraints |
|---|---|
| SQLite + FTS5 + database-backed worker | Current working local profile. FTS5 must exist in the SQLite build. The queue and API/worker share one database file; use a single host and account for SQLite write contention. |
| SQLite + external search service | Possible later, but introduces a second index and consistency/rebuild problem. SQL document state remains authoritative; indexing needs retries/reconciliation and must not silently replace current FTS behavior. |
| PostgreSQL + FTS5 | Invalid configuration: FTS5 is SQLite-specific. The application rejects this provider combination. |
| PostgreSQL + PostgreSQL full-text search | A10 adapter pairing. Uses a `simple`-configuration `tsvector`, GIN index, `ts_rank_cd`, and `ts_headline`; query syntax, tokenization, snippets, and ranking differ from FTS5. Real-service validation and supported server versions are recorded in the PostgreSQL guide. |
| PostgreSQL + pgvector | pgvector requires PostgreSQL plus the extension and compatible schema/migrations. It does not replace lexical search or the relational source of truth. |
| SQLite + Qdrant or Chroma | Architecturally possible as a local DB plus separate vector service, but both must be kept consistent with SQL document/page lifecycle and embedding identity. Neither is currently implemented. |
| Any database + RabbitMQ | Possible as a broker-assisted delivery design. SQL remains the job state source of truth; outbox, duplicate delivery, idempotency, retry, and recovery semantics are prerequisites. |
| Any database + Kafka | Possible for event streaming, but it is not automatically a task queue or workflow engine. Consumer offsets/replay and outbox semantics need separate design. |
| Rust parser + local or object storage | Compatible only if the worker materializes the object into a private local path visible to the parser process. Keep parser arguments absolute and cache/output paths isolated. |
| BGE-M3 + vector store | Requires fixed model/revision, dimensions, preprocessing, chunk identity, and model metadata. Changing these requires a new index/re-embedding plan. No current adapter exists. |
| OpenAI or remote LLM + any supported local data store | Technically composable, but retrieved document content leaves the deployment boundary. Explicit user/admin selection and privacy disclosure are required; missing credentials must not prevent startup. |
| Ollama + local model | Requires an available Ollama endpoint, model pull/storage, resource allocation, bounded timeouts, and structured-output compatibility. Not currently implemented. |
| Direct Python + providers | Current orchestration. Framework selection must not change service contracts, security policies, or persistence semantics. LangChain and LangGraph are alternatives, not additive defaults. |
| Frontend + API | Web/Chainlit clients consume the API and may run separately. Their choice does not imply a backend provider or authentication/ownership model. |

## Dependency injection and lifecycle

1. Parse and validate configuration once at process startup; avoid route-level
   environment reads and global client construction.
2. Resolve the supported fixed provider identifiers to the existing adapters.
   There is no dynamic registry or plugin discovery.
3. Construct the API graph in `create_app`/lifespan. Construct the worker graph
   in its process entry point. Share factory logic and configuration, not
   process-owned engine or async-client instances.
4. Inject protocols into application services. Close HTTP clients, database
   engines, subprocess workspaces, and any future long-lived provider handles
   in their owning lifecycle.
5. Unit tests inject fake implementations at protocol boundaries. Integration
   tests exercise each claimed adapter against its real local/test runtime.
6. Do not run network health probes during import or unconditional startup.
   The app must start without LLM credentials; a request requiring an
   unconfigured provider continues to receive a safe configuration error.

## Data and migration strategy

Provider selection never triggers automatic data migration or destructive
reset.

### Relational database

- Keep Alembic as the versioned schema authority; migrations must be reviewed,
  tested from supported starting revisions, and run explicitly.
- PostgreSQL selection changes the active relational backend but does not
  migrate existing SQLite data. SQLite-to-PostgreSQL export/import remains a
  separate operation with row-count, checksum, lifecycle, backup, and rollback
  verification.
- Both providers use the same SQLAlchemy document/page/job models and
  application services. PostgreSQL uses transactional row locking with
  `FOR UPDATE SKIP LOCKED` for queue claims; SQLite retains its conditional
  update behavior.
- SQLite migration history keeps FTS5 tables/triggers. PostgreSQL migrations
  create a `tsvector` column, its maintenance trigger, and GIN index. The
  search index remains derived from committed page text; schema initialization
  remains an explicit Alembic operation.
- Preserve the source database until row counts, document/page/job references,
  checksums, and lifecycle invariants are verified in the target. Provide a
  backup and rollback plan before cutover.
- Do not let API startup apply migrations or silently create a fresh database
  after a configuration typo.

### Search and vectors

- SQLite FTS5 and PostgreSQL `tsvector` indexes are derived from
  `document_pages` and maintained transactionally by database triggers. Their
  query syntax, tokenization, ranking, and snippets are intentionally not
  identical; see [`postgresql.md`](postgresql.md).
- Vector indexes are derived data. Record model/provider/revision, vector
  dimensions, chunking version, and source page identity. Re-embedding or
  changing dimensions creates a new index generation; do not mix vectors or
  delete the old generation until verified cutover.
- Document deletion must propagate to every derived index. A reconciliation
  job should detect missing/stale records.

### Storage and jobs

- Storage migration copies opaque objects and verifies size/checksum before
  metadata is switched; filesystem paths and object keys are not public IDs.
- For a broker, keep job state and lifecycle transitions in the database.
  Use an outbox or a documented recovery scan to cover commit/publish gaps.
  Workers must tolerate duplicate message delivery and check the authoritative
  claim/lease before processing.
- Pause/drain workers during migrations that alter job state or payload
  contracts. Version job payloads if broker messages are introduced.

## Compatibility, versioning, and failure policy

- Version the generated configuration schema independently from the HTTP API
  and database schema. Provide explicit validation and migration for config
  files; never reinterpret an unknown field/provider as a different backend.
- Keep provider identifiers stable and adapter behavior contract-tested. The
  adapter contract includes failure categories, timeouts, pagination/search
  semantics, metadata provenance, and resource lifecycle.
- Persist provenance for parser name/version/options and (when implemented)
  embedding model/chunking/index generation so that data can be interpreted
  after upgrades.
- Provider changes require explicit operator action, a data compatibility
  assessment, backup, migration/reindex plan, and rollback path.
- Do not silently downgrade providers or erase indexes when a service is
  unavailable. Return safe errors and mark readiness separately from liveness.
- Existing API fields and lifecycle behavior remain stable. Any incompatible
  behavior needs an explicit API version or migration plan rather than a
  provider-specific response shape.

## Docker and process boundaries

Provider interfaces are code boundaries; Docker containers are deployment and
process boundaries. Selecting a provider does not require one container per
interface.

| Component | Local development | Possible production deployment |
|---|---|---|
| FastAPI | One application process. | API container/process. |
| Worker | Separate process using the same DB/data paths. | Separate worker container using the same application image and compatible mounted storage/runtime. Scale independently only after DB and lease behavior are validated. |
| SQLite + FTS5 | Embedded in Python; database file on persistent local volume. | Keep single-host unless a separately validated shared-storage design exists; do not put SQLite on an arbitrary network filesystem. |
| Local storage | Embedded filesystem directory. | Persistent private volume with permissions/backup; API and worker must see the intended same files or worker must stage them. |
| Rust parser + PDFium | External executable/library runtime invoked by the worker. | Initially package with the worker image or mount an approved runtime; a separate parser container is unnecessary. Bundle targets Linux x86-64 today. Matching library ABI, absolute paths and licensing are required. |
| OpenAI | HTTP client inside API process, created only when explicitly configured. | No provider container. Outbound network and secret injection are required; document text is transmitted externally. |
| PostgreSQL / RabbitMQ / Qdrant / Ollama | Not current runtime components. | If implemented/selected, typically separate services/containers with their own persistence, secrets, health checks, and backup procedures. |
| Frontend | API only today. | Texoryn Web or Chainlit could run as separate clients/processes; no current frontend image exists. |
| Embedding model | None today. | A local model runtime may be embedded in a worker or run as a separate service based on measured memory/GPU isolation needs. |

Containers do not remove the need for compatible CPU architecture, PDFium
libraries, Tesseract data, writable private directories, secrets management,
migrations, or persistent backups. The current OCR path is not production
ready: PNG encoding fails, bundled French trained data is missing, and `auto`
OCR requires Arabic, French, and English data. Keep OCR independently disabled
and unhealthy until recovered and validated.

## Incremental implementation phases

These are separately approvable tasks. A9.1 design and A9.2 injection are
complete; future provider support is not implemented by this document.

### A9.2 — Injection seams for existing providers

Status: implemented; details and deviations are recorded below.

- Added narrow protocols for database lifecycle, document persistence,
  storage, parser, search, durable jobs, and LLM generation.
- Injected existing adapters into API/worker services without changing
  defaults, migrations, API contracts, parser flags, or data.
- Preserved OpenAI's existing protocol and opt-in behavior.
- Added substitution tests/fakes and adapter contract tests.
- Added no new provider, Docker service, configuration selection, or migration.

### A9.3 — Versioned configuration and `texoryn init`

Status: implemented. Added strict v1 YAML validation, current-adapter-only
provider fields, environment-over-YAML precedence, environment-only secrets,
interactive and deterministic non-interactive initialization, atomic
no-overwrite file creation, and shared API/worker configuration loading.
Unknown versions are rejected; configuration migrations are not implemented.
See `docs/configuration.md`.

### A9.4 — Health and capability discovery

Status: implemented without changing existing endpoints or data behavior.

- Preserved `/health` as dependency-independent liveness; added bounded
  `/health/ready` and detailed `/health/dependencies` checks.
- Added versioned `/api/v1/capabilities`, deriving provider identifiers from
  validated runtime settings and reporting supported, configured, and locally
  available features separately.
- Extended existing adapter protocols with narrow read-only availability
  probes and composed `SystemStatusService` through the existing API runtime.
- OpenAI configuration is reported without making network calls; worker
  process liveness is not inferred from the database queue.
- Text-layer and OCR statuses remain independent; OCR is not supported or
  available in this runtime.
- Added fake-probe and API tests for bounded checks, sanitization,
  configuration, deterministic output, and offline behavior.
- No migration, third-party dependency, worker registry, or alternate provider
  was added. See [`health-and-capabilities.md`](health-and-capabilities.md).

### A9.5+ — Add providers one at a time

Each proposal selects one adapter and defines tests, privacy, compatibility,
deployment, operational support, and data migration before code changes.
Potential independent workstreams include PostgreSQL, object storage, alternate
search, an LLM provider such as Ollama, or a message broker. There is no
commitment to support every named candidate.

### Future embeddings, vector retrieval, and orchestration

Treat chunking/embeddings/vector storage as a separate data model and index
migration. Select one embedding runtime and one vector backend at a time.
Consider LangChain or LangGraph only for a demonstrated orchestration
requirement; keep domain logic and provider contracts application-owned.
Frontend work remains a separate API-client milestone.

## Risks and unresolved decisions

1. **Configuration evolution:** A9.3 established strict version 1 YAML and
   precedence. Config migration is not implemented; define and test explicit
   schema upgrades before introducing a later version.
2. **PostgreSQL need and scope:** no current measured requirement justifies
   implementation. Establish deployment/concurrency needs and decide search
   semantics before selecting PostgreSQL.
3. **Search portability:** choose between per-database search adapters,
   retaining SQLite/FTS as a mode, or an external search system. The existing
   API ranking and supported syntax may not map exactly.
4. **Broker role:** determine whether broker delivery is warranted at all.
   Define outbox, retry, idempotency, duplicate handling, and recovery before
   selecting RabbitMQ or Kafka.
5. **Object storage semantics:** specify object lifecycle, versioning,
   consistency, private staging, compensation, and recovery before adding an
   adapter.
6. **Vector stack/model:** no vector DB or embedding model is selected. Evaluate
   BGE-M3 hardware/model distribution, licensing, dimensions, chunking, and
   data retention before committing to a backend.
7. **LLM provider policy:** OpenAI is the only implemented provider. For
   Ollama/remote alternatives, decide supported structured output, privacy
   defaults, retry/rate-limit behavior, and model identifiers.
8. **Frontend and orchestration:** decide whether Texoryn Web or Chainlit is
   needed and whether direct Python is insufficient before adding frameworks.
9. **Health contract:** A9.4 makes sanitized dependency status and capabilities
   public. Worker process liveness is intentionally not observable; adding
   authenticated or distributed operational telemetry would require a
   separately scoped design.
10. **Deployment and support matrix:** validate OS/CPU/PDFium and license
    provenance. The existing bundle targets Linux x86-64; no other runtime is
    implied.
11. **Authorization/tenancy:** A1–A8 have no authentication or ownership
    boundary. Provider modularity does not make shared deployments private or
    tenant-isolated.

## A9.2 implementation: interfaces and dependency flow

### Implemented interfaces and adapters

| Interface | Location | Current adapter |
|---|---|---|
| `DatabaseProvider` | `app/persistence/contracts.py` | `SQLiteDatabase` (default) or `PostgreSQLDatabase` via the shared factory in `app/infrastructure/database.py`; each owns connection/schema checks and engine cleanup. |
| `DocumentRepository`, `DocumentRecord`, `DocumentPageRecord` | `app/persistence/contracts.py` | `DocumentService` in `app/storage/documents.py`; SQLAlchemy transactions, document/page changes, and status invariants remain in this adapter. |
| `DocumentStorage` | `app/storage/contracts.py` | `LocalFileStorage` in `app/storage/files.py`; includes a non-mutating accessibility probe; existing generated keys, permissions, atomic publication, path checks, tombstone/restore, and cleanup remain intact. |
| `ParserProvider` | `app/parsers/contracts.py` | `RustParserAdapter` in `app/parsers/rust.py`; includes a local executable/PDFium check without launching the parser; extraction behavior remains unchanged. |
| `SearchProvider`, `SearchAdapter`, `SearchRequest`, `SearchPage`, `SearchResult` | `app/search/contracts.py` | `SearchOrchestrator` in `app/search/orchestrator.py` consumes typed requests; `SearchService` provides SQLite FTS5 and `PostgreSQLSearchService` provides PostgreSQL native search. Both preserve completed-only filtering; ranking/query differences are represented in typed capabilities and documented. |
| `ProcessingJobProvider`, `ClaimedJob`, `JobSnapshot` | `app/ingestion/contracts.py` | `ProcessingQueue` in `app/ingestion/queue.py`; includes a read-only queue-schema probe; transactions, leases, retries, completion, failure, and stale-claim recovery are unchanged. |
| `LLMProvider` | `app/llm/provider.py` | `OpenAIChatProvider` in `app/llm/openai.py`; explicit selection, timeout, token bounds, structured output, and safe errors remain unchanged. |

`DocumentWorkflow`, `AnswerService`, and `DocumentWorker` now accept protocol
types. The worker requires its job, storage, and parser dependencies at
construction and no longer silently builds concrete providers itself.
Application code uses the existing search result/page models and typed
retrieval request; no parallel parser or answer data model was introduced.

### Composition roots and lifecycle

- `create_api_runtime` and `create_worker_runtime` in `app/composition.py` are
  the composition roots for API and worker processes. Both use the same
  `TEXORYN_*` settings and shared database factory, selecting SQLite or
  PostgreSQL without exposing provider IDs to application services.
- `SystemStatusService` is constructed in the existing API composition root
  using the same adapters as normal API operations. It runs bounded checks in
  worker threads and emits sanitized result messages; it has no infrastructure
  construction, SQLAlchemy, filesystem path, or network-client details.
- `create_app` in `app/main.py` starts the API runtime inside FastAPI lifespan,
  publishes composed services on `app.state`, and always awaits runtime
  shutdown. `ApiRuntime.close()` closes its owned HTTP client and database.
- `app/api/dependencies.py` supplies route dependencies. Routes use `Depends`
  and can be replaced using FastAPI's `app.dependency_overrides`; this adds no
  endpoint or response-schema change.
- `app/__main__.py` delegates worker construction to the worker composition
  root. `WorkerRuntime` owns database cleanup; worker shutdown and polling
  semantics remain unchanged.
- Partial API initialization closes any client already created and disposes
  its database engine. Worker database/schema initialization failures also
  dispose the engine before returning the existing safe CLI failure.
- No provider instances are constructed globally. The module-level ASGI app
  remains a factory product; resources are created only within lifespan.

### Service boundaries and deliberate deviations

- API/business services receive repository, storage, parser, retrieval, job,
  and LLM protocols rather than engine/session factories or provider-specific
  clients. `SearchOrchestrator` is the API and RAG boundary; only it depends on
  the lexical adapter protocol. The composition root passes a SQLAlchemy session factory only to
  persistence adapters; SQLAlchemy queries and database-specific search
  expressions remain within those adapters.
- `DocumentRecord` and `DocumentPageRecord` are structural protocols. The
  current SQLAlchemy repository returns its mapped objects, avoiding a second
  copy/conversion of A1–A8 data models; consumers depend only on the documented
  record fields. The ORM mapping itself remains confined to persistence code.
- `DatabaseProvider` is intentionally limited to connection/schema checks and
  resource cleanup. Use-case-specific document operations live in
  `DocumentRepository`; a generic session/UoW abstraction would expose
  SQLAlchemy or duplicate the existing transaction operations.
- `ProcessingQueue` remains a separate job contract, even though its SQLAlchemy
  implementation calls the atomic page-persistence helper as part of the same
  transaction. This preserves current all-or-nothing page/document/job
  completion semantics.
- SQLite FTS5 and PostgreSQL native search remain database-specific adapters.
  No provider registry, external broker, or new API was added.

## A11 provider-independent retrieval orchestration

`app/search/contracts.py` now defines immutable search requests, document
filters, pagination requests and metadata, ranking metadata, capabilities,
results, and the adapter/provider protocols. `SearchOrchestrator` accepts the
same typed request regardless of the configured database and delegates to the
selected lexical adapter. It contains no SQL and does not normalize or
reinterpret provider query syntax, score ordering, snippets, or errors.

The API search route and cited-answer retrieval both depend on
`SearchProvider.retrieve(SearchRequest)`. API composition selects the existing
SQLite FTS5 or PostgreSQL native search adapter from the validated
database/search configuration, then wraps it once. Health checks probe that
same composed provider; worker composition remains otherwise unchanged.
Existing `GET /api/v1/search` and `POST /api/v1/answers` request/response
contracts, filtering, pagination, evidence limits, and citation behavior are
preserved.

Ranking metadata identifies each provider's score direction: SQLite FTS5
`bm25` is lower-is-better; PostgreSQL `ts_rank_cd` is higher-is-better.
Capabilities accurately record SQLite prefix support versus PostgreSQL's
explicitly rejected prefix syntax and describe each provider's lexical
configuration. SQLite's `unicode61` and PostgreSQL's `simple` configuration
remain distinct; PostgreSQL exact-token Arabic and French behavior is tested,
not stemming or morphology.

At A11, semantic/vector retrieval, hybrid search, reranking, and query
transformation remained unimplemented. A12 adds optional semantic retrieval
without changing lexical defaults; hybrid search, reranking, and query
transformation remain unimplemented.

### Testing and validation strategy

- Runtime-checkable protocol tests verify each existing concrete adapter
  satisfies its contract.
- Service tests inject in-memory repository/storage/search/LLM/parser/job
  fakes; they do not require external parser services or network calls.
- API tests override a FastAPI provider dependency. Composition tests verify
  API startup without LLM credentials, worker graph creation, and resource
  cleanup after successful and failed initialization.
- Existing integration/regression tests continue to exercise migrated SQLite,
  upload/storage compensation, parser fixtures, worker leases/retries, FTS5,
  and fake-LLM RAG.

## A10 PostgreSQL provider

The A10 design keeps SQLite as the default and adds an explicit PostgreSQL
database/search pair. API and worker composition share the same provider
factory; SQLAlchemy models, document transactions, queue state machine, and
application services remain shared. PostgreSQL uses psycopg 3, a pooled
SQLAlchemy engine, a trigger-maintained `tsvector` built with the `simple`
configuration, a GIN index, `ts_rank_cd`, `ts_headline`, and
`FOR UPDATE SKIP LOCKED` queue claims.

Connection details are exclusively supplied through
`TEXORYN_DATABASE_URL`. Version-1 YAML stores only `database.provider:
postgresql` and `search.provider: postgresql_fts`; invalid combinations fail
before resource construction. PostgreSQL migrations retain the SQLite
migration path and install only PostgreSQL-specific search objects when the
active dialect is PostgreSQL. Existing SQLite databases are not migrated or
copied automatically.
`texoryn init` exposes both providers now that the PostgreSQL real-service
integration suite has passed; SQLite remains the default.

The PostgreSQL adapter deliberately does not claim FTS5 equivalence.
PostgreSQL uses `simple` tokenization without Arabic morphology or French
stemming, `ts_rank_cd` ranking, `ts_headline` snippets, and does not support
the SQLite adapter's trailing-asterisk prefix query. The adapter rejects
prefix syntax explicitly. See [`postgresql.md`](postgresql.md) for the
PostgreSQL 16.16 validation status and remaining limits.

SQLite remains the default. Local storage, Rust parsing, database-backed jobs,
direct Python orchestration, API-only frontend, and optional OpenAI generation
remain unchanged. OCR recovery, brokers, object storage, alternate parsers,
and frontend frameworks remain out of scope.

## A12 optional embedding and semantic retrieval

Semantic search is opt-in (`semantic.enabled: true`) and is not required for
API startup, lexical search, document processing, or lexical RAG. The
default embedding is sentence-transformers `BAAI/bge-m3` with 1024 dimensions;
OpenAI and Ollama are separate alternatives. Provider outputs are validated
for dimension and finite values. Local and Qdrant dependencies are optional
extras; a lexical-only install does not load an ML runtime or require a vector
service. External embedding providers receive page text, so provider privacy
and retention policies apply.

PostgreSQL defaults to pgvector and SQLite to Qdrant. Qdrant can also be
explicitly selected with PostgreSQL. pgvector uses the configured relational
database, requires its extension, and supports indexed dimensions up to 4000;
Qdrant is the supported choice above that dimension. The vector adapters own
upsert, nearest-neighbor queries, filtering, cleanup, and health checks.

The worker embeds persisted pages in bounded batches through durable,
retryable jobs. Parser/page transactions and lexical indexes do not depend on
embedding success. Staging a model/provider/dimension change creates a
separate generation; activation requires verifying current-page coverage.
The prior generation remains available for rollback until explicit pruning.
Semantic search is an explicit request option on `/api/v1/search` and
`/api/v1/answers`; lexical remains the default. Semantic search returns
bounded top-k results with cosine similarity and does not provide an exact
global total, relevance guarantee, hybrid merge, or reranking.

`/health/dependencies` reports semantic provider availability, active-index
readiness, and pending/failed indexing and cleanup work. It does not download
models or make provider inference calls. Capability discovery reports
semantic search as supported, configured only when enabled, and available
only when an active generation and its dependencies are ready. Hybrid search
remains unsupported. The BAAI/bge-m3 evaluation passed using revision
`5617a9f61b028005a4858fdac845db406aefb181` at 1024 dimensions. Each of the
three same-language Paris queries ranked its matching page first. This small
retrieval check does not establish cross-language or broad multilingual
quality.
