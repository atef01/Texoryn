# Texoryn Implementation Roadmap

## Current implementation status

Phase 0 repository setup is complete. Tasks A2 and A3 established the FastAPI foundation and Rust parser adapter. Task A4 added SQLite document/page persistence and Alembic migrations. Task A5 added PDF upload and private storage. Task A6 added a durable SQLite processing queue, a separate worker process, Rust parser execution, and atomic page persistence. Task A7 added SQLite FTS5 page-level search. Task A8 added stateless lexical RAG answers with validated page citations and an explicitly configured OpenAI provider. A12 adds opt-in embeddings and semantic retrieval. OCR, hybrid search, reranking, authentication, conversation history, and the user interface remain unimplemented.

Task A9.1 completed a documentation-only provider architecture audit and
design in `docs/provider-architecture-audit.md` and
`docs/provider-architecture.md`. At that milestone it added no source
adapters. A10 added PostgreSQL alongside the preserved SQLite default.

Task A9.2 has since introduced typed contracts and dependency injection around
those existing implementations only. No alternative provider has been added.
Task A9.3 has added versioned YAML configuration and the `texoryn init` CLI;
it exposes only those existing adapters.
Task A9.4 has added readiness, sanitized dependency health, and versioned
capability discovery without changing the existing liveness or business API
contracts.

A11 introduced provider-independent retrieval requests and orchestration for
the existing SQLite and PostgreSQL lexical adapters. It preserves lexical API,
ranking, pagination, evidence, and citation behavior. A12 adds opt-in semantic
retrieval without replacing that lexical default.

## Task A9.1: provider architecture audit and design

Status: design complete; no implementation authorized by this task.

Deliverables:

- Audited coupling and current provider support against A1–A8 code.
- Defined proposed narrow contracts, composition/lifecycle, health/capability
  concepts, compatibility constraints, migration approach, and Docker process
  boundaries.
- Added a future versioned configuration example for `texoryn init`; current
  A1–A8 at the audit baseline used `TEXORYN_*` settings and did not implement
  `texoryn init`. This is a historical audit finding; A9.3 now implements it.
- Recorded risks, unresolved choices, and incremental implementation phases.

The detailed design is in `docs/provider-architecture.md`. At the A9.1
checkpoint, A9.2 was the proposed next implementation; it is now completed
below.

## Task A9.2: dependency injection for existing components

Status: implemented. No provider-selection configuration, new provider,
dependency, endpoint, or database migration was introduced.

Completed:

- Added native `typing.Protocol` contracts for database lifecycle,
  document/page persistence, private storage, parser, search, durable jobs, and
  LLM generation. Existing concrete adapters satisfy those contracts.
- Updated `DocumentWorkflow`, `AnswerService`, and `DocumentWorker` to receive
  application-level contracts. Worker dependencies are explicit rather than
  constructed as hidden defaults.
- Added API and worker composition roots in `app/composition.py`, preserving
  the existing `TEXORYN_*` settings and SQLite/local/Rust/FTS5/database-job/
  optional-OpenAI defaults.
- Added FastAPI dependency providers and route-level override support without
  changing endpoint contracts.
- Added explicit cleanup for API/worker database resources and the owned LLM
  client, including partial initialization failure.
- Added adapter contract, fake-service, dependency-override, worker
  composition, optional-LLM startup, and resource-cleanup tests.

SQLAlchemy models remain the concrete persistence adapter's objects and are
consumed through structural record protocols; no parallel document/page model
conversion was added. The database lifecycle protocol stays deliberately
narrow, while use-case-specific transactions remain in the document repository
and separate job provider. See `docs/provider-architecture.md` for exact
interfaces and implementation details.

## Task A9.3: versioned configuration and `texoryn init`

Status: implemented. No new infrastructure provider, API endpoint, database
migration, or processing behavior was introduced.

Completed:

- Added strict schema version 1 YAML at `texoryn.yaml`. At A9.3 it exposed
  SQLite, local storage, Rust parsing, FTS5, database jobs, and optional
  OpenAI; A10 adds the PostgreSQL/native-search pair.
- Kept secrets environment-only and preserved `TEXORYN_*` compatibility.
  Resolution is CLI override, environment, YAML, then existing defaults.
- Added one shared loader used by API and worker settings before composition
  creates runtime resources. Explicit `--config`/`TEXORYN_CONFIG` selection,
  unknown versions/providers/fields, invalid values and duplicate YAML keys
  fail with redacted errors.
- Added interactive and deterministic non-interactive initialization with
  private atomic no-overwrite file creation. The wizard does not create
  secrets, run migrations, or modify application data.
- Added config, CLI, secret-redaction, precedence, API/worker adapter
  selection, and initialization safety tests.
- Documented the complete schema and startup process in
  `docs/configuration.md`.

The API-only frontend and direct Python RAG orchestration remain fixed
application behavior rather than misleading provider selections. Config
migrations are not implemented; unknown versions fail explicitly. See
`docs/provider-architecture.md` and `docs/configuration.md`.

## Task A9.4: health checks and capability discovery

Status: implemented. No provider, database schema, worker registry, network
health call, or existing business endpoint contract was added or changed.

Completed:

- Preserved `/health` as dependency-independent liveness; added
  `/health/ready` for required database/storage checks and
  `/health/dependencies` for read-only component probes.
- Added `/api/v1/capabilities`, schema version 1, with explicit supported,
  configured, and locally available fields and provider IDs from validated
  settings.
- Added bounded probes for SQLite connectivity, local storage accessibility,
  Rust executable/PDFium assets, SQLite FTS5, and job-table availability.
  OpenAI is checked only for local selection/credential configuration; no
  network request is made.
- Kept text-layer extraction and OCR health distinct. OCR remains disabled,
  unsupported, and unavailable; known blockers are PNG encoding failure,
  missing bundled French trained data, and `auto` requiring Arabic, French,
  and English data.
- Does not claim that a worker is running; queue health indicates schema
  availability only. Readiness does not depend on optional OpenAI or the
  parser, which is not needed to serve basic API operations.
- Added adapter contract probes, service and endpoint tests for failures,
  bounded timeouts, redaction, deterministic capabilities, read-only
  behavior, and no outbound network requests.
- No migrations or dependencies were added. The existing API and worker
  composition roots remain the resource owners.

See `docs/health-and-capabilities.md` for endpoint contracts, probe semantics,
and availability definitions.

## Task A10: PostgreSQL and native full-text search

Status: implementation and real-service integration validation are complete.
All five PostgreSQL integration tests passed against an isolated PostgreSQL
16.16 container. This validates the tested configuration only; other server
versions remain unverified.

The implementation adds a SQLAlchemy/psycopg PostgreSQL database provider,
selectable by both API and worker composition while retaining SQLite as the
default. Version-1 configuration pairs `postgresql` only with
`postgresql_fts`; secrets remain in `TEXORYN_DATABASE_URL`. PostgreSQL
migrations create a trigger-maintained `tsvector`/GIN index and native search
adapter. PostgreSQL queue claims use `FOR UPDATE SKIP LOCKED`; no external
broker or vector search is added.

The PostgreSQL search adapter returns the existing result contract but is not
FTS5-equivalent: it uses the `simple` text-search configuration, PostgreSQL
ranking/snippet generation, and explicitly rejects trailing-asterisk prefix
queries. Real tests confirmed exact-token searches for Arabic and French;
language-aware stemming and morphology remain unsupported. `texoryn init` now
offers both SQLite and PostgreSQL, with SQLite remaining the default.

SQLite-to-PostgreSQL data migration remains separate and is not automatic.
Docker Compose deployment remains a later milestone. The Rust parser, its
default selection, parser adapter behavior, and OCR state are unchanged.

## Phase 0: repository setup

Status: complete.

Objectives:

- Create a sibling `texoryn-app/` Git repository beside the existing `pdf-text-parser/` project.
- Do not initialize Git inside or modify `pdf-text-parser/`.
- Record the parser location, release binary, package version, PDFium platform, and runtime data inventory.
- Add a project `.gitignore` covering `.env`, virtual environments, cache/build output, uploaded PDFs, database files, model weights, and temporary artifacts.
- Define the Python package layout and modern Python version.
- Define and document licensing decisions.
- Add test, lint, and formatting configuration.
- Keep `pdf-text-parser/` outside the application repository and consume a documented external artifact or pinned source revision.

Acceptance criteria:

- A clean `texoryn-app/` Git baseline exists.
- `pdf-text-parser/` remains untouched and external.
- No secrets or generated runtime assets are tracked.
- Documentation describes the Rust parser location and version.

Proposed Phase 0 layout:

```text
<workspace>/
  pdf-text-parser/  # existing Rust repository/project; unchanged
  texoryn-app/      # new application repository
```

## Phase 1: application foundation and Rust parser adapter

Status: foundation, parser adapter, upload API, and text-layer ingestion workflow implemented.

Completed:

- FastAPI application bootstrap, validated settings, structured logging, and health/version endpoints.
- Async Rust adapter using explicit parser and PDFium paths, an argument array without a shell, `--ocr never`, and `--lang auto`.
- Python-managed timeout/cancellation handling, bounded process streams and JSONL output, temporary workspace cleanup, and typed parser result/error models.
- Strict JSONL validation for exact fields and types, UTF-8/JSON validity, 1-based contiguous pages, consistent page count and record count, normalization, and text-layer/OCR consistency.
- Fake-executable tests that do not need PDFium, Tesseract, network access, or external services.

Health and capability statuses were added in A9.4; `/health` remains
liveness-only. See `docs/health-and-capabilities.md`.

Remaining deployment gates:

- Establish and verify the external parser artifact identity and digest for deployable environments.
- Add deployment packaging only after the parser/PDFium artifact and licensing gates are resolved.

The adapter contract is tested using fake executables, not a real parser/PDFium
runtime. The user-facing process route and worker are implemented, but actual
runtime/artifact verification remains a deployment gate. Text-layer and OCR
health are separate: the health endpoint reports text-layer asset availability
and reports OCR as not applicable because the application keeps it disabled.

## Future OCR recovery work

OCR recovery is separate from the completed text-layer adapter work and requires its own approved implementation and runtime validation.

Current limitations and validation gates:

- The current Rust parser documentation reports PNG support enabled and covered by an image round-trip test, and Arabic OCR manually verified. This is not a Texoryn-managed runtime verification; repeat against an approved parser release before enabling OCR.
- `tessdata_best/` lacks `fra.traineddata`.
- `--lang auto` requires `ara`, `fra`, and `eng` Tesseract data.

Until resolved:

- The initial application workflow uses `--ocr never`; it does not require Tesseract or trained data.
- OCR must be fail-fast or explicitly feature-gated.
- It must not appear healthy unless all OCR runtime and data probes succeed.
- French OCR cannot rely on `tessdata_best/fra.traineddata`.
- OCR recovery must not alter or rebuild `pdf-text-parser/` as part of the application implementation.

## Phase 2: database foundation and document intake

Status: database schema, migrations, transaction services, upload API,
private storage, durable processing jobs, local Rust-parser worker, and
SQLite full-text search implemented; A10 adds PostgreSQL persistence/search
subject to real-service validation.

Completed:

- Established SQLite as the default local-first SQLAlchemy 2.x provider.
  PostgreSQL is now an explicit alternative from A10; it does not replace
  SQLite or migrate existing data.
- Added Alembic migrations for documents and extracted pages.
- Added document lifecycle, safe error codes, page-level persistence, explicit status transitions, pagination, atomic page replacement, and cascading deletion.
- Added an FTS5 page-text index maintained transactionally by SQLite triggers. Query behavior was out of scope at A4 and is delivered in Task A7 below.
- Added migration upgrade/downgrade and isolated-database tests.
- Application startup opens and disposes the database connection but does not create schema objects or apply migrations.
- Added multipart PDF upload with bounded byte counting, basic signature/media-type/extension validation, SHA-256 calculation, and `UPLOADED` metadata.
- Added private generated-key local storage, compensating cleanup on database failures, safe metadata/list/detail/delete endpoints, and deletion rollback using a private tombstone.
- Documented that signature checks are not structural validation and that filesystem/database operations have a residual crash-consistency window.
- Added one durable processing job per document with transactional enqueue/claim, worker leases, stale-claim recovery, bounded attempts, safe error codes, and cascading deletion.
- Added `POST /api/v1/documents/{id}/process`; queued/processing requests are idempotent, completed documents are not silently reprocessed, and failed documents can be explicitly retried while attempts remain.
- Added the independent `texoryn-app worker` process. It resolves the stored PDF through private storage and calls the existing Rust parser adapter with OCR disabled and explicit PDFium configuration.
- Persisted all validated pages, document completion metadata, and job completion in one transaction. Empty pages are retained; failed replacement transactions preserve earlier page rows.

Still required:

- Define ownership if/when authentication is introduced; do not globally deduplicate identical checksums without an ownership scope.
- Benchmark SQLite write contention and worker throughput on representative local workloads.
- Establish approved parser/PDFium artifact identity, platform support, license and redistribution review before deployment.
- Implement OCR only as a separate task after its runtime and trained-data gates are resolved.

Acceptance criteria:

- A valid upload creates a document record and generated storage key without persisting user-provided paths.
- Reprocessing is reproducible and explicitly tracked.
- Deleting a document removes persisted page data.
- Parser or worker failures leave actionable status and safe error codes.

## Task A7: full-text search

Status: implemented with the existing A4 FTS5 index; no duplicate index or migration was needed.

Completed:

- Added a search service and `GET /api/v1/search` with required query, bounded page/page-size pagination, optional UUID document filter, result count, page-level source references, and document metadata.
- Restricted results to documents currently marked `completed`; uploaded, queued, processing, and failed documents are excluded.
- Added a strict query compiler for Unicode terms, quoted phrases, implicit/explicit `AND`, `OR`, and trailing-`*` prefix matching. Malformed, unsupported, or overlong expressions receive structured validation errors; query values stay bound parameters.
- Used FTS5 `bm25()` for relative ranking with deterministic document/page tie-breakers. Snippets are bounded and escape document text while adding only fixed `<mark>` tags.
- Verified insert/update/delete/cascade, atomic replacement, and transaction rollback consistency against the existing external-content FTS5 triggers.
- Documented manual index rebuild and integrity-check SQL, SQLite pagination limitations, and the lexical-search-only scope.

Limitations:

- Search itself is lexical only; it does not provide semantic matching, embeddings, full page-content responses, authentication, or ownership filtering. Cited answers are added separately in Task A8 below.
- SQLite FTS5 deep-offset performance and concurrent workload limits are not benchmarked. Search is intended for the existing local-first SQLite deployment.
- Failed or in-progress reprocessing documents remain excluded based on current status, even when an earlier page set is retained after a failed atomic replacement.

## Phase 3: chunking and embeddings (superseded by A12)

The original plan below is retained as historical design intent. A12
implemented page-level (not chunk-level) vectors, three embedding providers,
and two vector stores with generation-isolated re-indexing.

Objectives:

- Add page-aware chunking.
- Store parser, page, text, chunk position, and source metadata.
- Add SentenceTransformers/BGE-M3 embedding provider.
- Evaluate a local vector-storage option and choose the database backend before implementing vector queries; do not presume PostgreSQL/pgvector.
- Record embedding model and dimensions to prevent silent incompatibility.

Acceptance criteria:

- Chunk results remain traceable to document and 1-based page.
- Configuration changes do not silently migrate existing embeddings.
- Vector search returns real persisted chunks using the explicitly approved storage backend.

## Phase 4: retrieval and grounded RAG

Status: Task A8 implemented as stateless lexical retrieval with cited answers.
Lexical remains the default; A12 adds an explicit semantic retrieval option.

Completed:

- Reused A7's completed-document FTS5 service and BM25 ordering; no second index, embeddings, or vector database was introduced.
- Added a typed answer service, deterministic context builder, provider protocol, strict output validation, and `POST /api/v1/answers`.
- Added an opt-in OpenAI Chat Completions provider using strict JSON Schema output. The app starts without credentials and never infers a provider from a key alone.
- Bounded retrieved page count, individual page text, total serialized context, question length, output tokens, response body size, and request time.
- Mapped model-returned source IDs only to current retrieved pages; claims without valid citations are removed, and citation metadata comes from stored records.
- Added fake-provider unit, API, timeout/rate-limit, citation-validation, and upload-to-worker-to-answer end-to-end tests.
- Documented that the question and retrieved page text are transmitted to the explicitly configured provider. No conversation or answer persistence was added.

Limitations:

- Retrieval is lexical FTS5, not semantic search; a relevant passage without overlapping terms may be missed.
- Citation membership is verified, but semantic entailment is not. A valid source ID does not prove a claim is supported by that page.
- There is no authentication or ownership isolation. The endpoint must not be treated as user-private in a shared deployment.
- The initial provider is OpenAI only and is disabled by default; generation requires explicit provider selection, credentials, and network access. Provider privacy/retention is outside Texoryn's control.
- Answers are stateless; questions, prompts, and answers are not persisted.
- Prompt-injection instructions in PDFs are treated as untrusted text and the model has no tools, but prompt controls cannot guarantee model behavior.

## Phase 5: frontend and deployment

Objectives:

- Add the selected web frontend.
- Add document library, upload, reprocessing, deletion, chat, and citation navigation.
- Add deployment packaging for the approved database and backend; add Redis/ARQ only if durable background processing requires it.
- Keep SQLite as the initial local-first runtime unless a measured requirement approves a backend change.
- Add optional Ollama LLM integration only when enabled. Ollama embeddings are
  already an A12 provider; this does not add Ollama text generation.

Acceptance criteria:

- Documented local startup works.
- No development-machine-specific paths are required.
- Health, readiness, backup, restore, and troubleshooting documentation match behavior.

## Phase 6: optional parsers and production hardening

Objectives:

- Add PyMuPDF provider only after the core adapter is stable.
- Consider Docling and Marker as optional providers.
- Add LangGraph only if a concrete workflow requirement exists.
- Add end-to-end tests, security checks, license review, release packaging, and backup tests.

## Task A11: provider-independent retrieval orchestration

Status: architecture refactor implemented; no semantic or hybrid retrieval.

- Added typed retrieval requests, filters, pagination metadata, ranking
  metadata, provider capabilities, and distinct application-provider and
  database-adapter protocols.
- Added `SearchOrchestrator` as the API and RAG retrieval boundary. It maps
  typed requests onto the configured adapter without embedding SQL or changing
  provider-specific query semantics.
- Kept SQLite FTS5 and PostgreSQL native search implementations independent.
  Their score directions, prefix support, and lexical configurations are
  exposed as metadata; no ranking normalization is performed.
- Routed `/api/v1/search` and cited-answer evidence retrieval through the
  orchestrator while preserving filters, pagination, context limits,
  no-evidence behavior, and citation validation.
- Added focused contract/orchestration tests and provider-independent API
  coverage, including the real PostgreSQL integration setup.
- Updated provider architecture and roadmap documentation. Search
  configuration and public API contracts are unchanged.
- At A11, embeddings and semantic/vector retrieval were not implemented.
  A12 adds optional semantic retrieval; hybrid search, reranking, and query
  transformation remain unimplemented.

## Task A12: optional embeddings and semantic retrieval

**Implementation and validation status:** A12 source, migrations,
command-line controls, and focused tests are present. Final validation
passed: 231 tests, zero skips, including real PostgreSQL/pgvector, Qdrant,
SQLite, migration, API/worker, and CLI/configuration coverage. Ruff lint,
formatting, and `git diff --check` passed. The actual-model multilingual
evaluation passed with sentence-transformers `BAAI/bge-m3`, revision
`5617a9f61b028005a4858fdac845db406aefb181` (1024 dimensions): English,
French, and Arabic queries each ranked their matching-language Paris page
first. This three-case same-language evaluation does not establish
cross-language retrieval quality or broad multilingual performance.

Implemented scope:

- Optional sentence-transformers (`BAAI/bge-m3`, default 1024 dimensions),
  OpenAI, and Ollama embedding adapters with validated vectors.
- pgvector with PostgreSQL and Qdrant with SQLite by default; Qdrant can also
  be selected with PostgreSQL. Lexical-only installs do not require these
  optional extras or services.
- Durable page-index jobs, bounded batches, retries, stable page references,
  isolated staging/active/rollback generations, verified activation, and
  explicit pruning.
- Opt-in semantic search for `/api/v1/search` and cited answers. Lexical
  retrieval remains the default; no hybrid search or reranking was added.
- Semantic dependency/index health and capability reporting. OCR and the Rust
  parser remain unchanged.

Validation is complete. A12 is ready for the approved local commit; do not
push. The Rust `pdf-text-parser/` repository remains outside this application
change.
