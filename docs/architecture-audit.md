# Texoryn Architecture and Integration Audit

> Historical Phase 0 snapshot, written before `texoryn-app/` was initialized. For the current application foundation see `README.md`; for the current Rust CLI contract see `integrations/rust-pdf-parser.md`.

## Audit scope and repository state

The audited workspace root is `/home/atef/Desktop/jort-parser/texoryn`. It contains only the existing `pdf-text-parser` project. No `.git` directory exists in the workspace or parser project, so there is currently no Texoryn source repository or committed baseline.

The recommended repository layout is separate sibling repositories:

```text
<workspace>/
  pdf-text-parser/  # existing Rust project; preserved unchanged
  texoryn-app/      # new Texoryn Python application and documentation
```

`texoryn-app/` should have its own Git repository and should consume a documented `pdf-text-parser` release artifact or pinned source revision. Texoryn must not copy, move, rebuild, replace, or edit the Rust project. The current audit does not propose or require a Git submodule.

Repository contents observed:

- `pdf-text-parser/Cargo.toml`
- `pdf-text-parser/Cargo.lock`
- `pdf-text-parser/README.md`
- `pdf-text-parser/src/main.rs`
- `pdf-text-parser/pdfium/`
- `pdf-text-parser/tessdata_best/`
- `pdf-text-parser/target/`
- `pdf-text-parser/.texoryn-cache/`

Generated Rust build output, the OCR cache, and bundled runtime assets are not a Git-managed project in the current environment.

## Existing parser implementation

The parser is a Rust binary named `texoryn` with package version `0.1.0` and Rust edition 2021. Its direct dependencies are `pdfium-render 0.8`, `serde 1`, and `serde_json 1`.

It performs PDFium text-layer extraction for every page, optionally invokes Tesseract for OCR, normalizes text, writes one JSON record per page as JSONL, and can additionally write plain text. It deliberately does not implement JORT-specific parsing, entity extraction, or document classification.

The built release binary exists at `pdf-text-parser/target/release/texoryn`. It is a Linux x86-64 executable and is currently 5.14 MB. The binary loads PDFium dynamically rather than linking it as an ELF dependency, so PDFium must be supplied through `--pdfium-dir` or the system loader.

## Actual CLI contract

The executable expects the PDF path as the first positional argument.

| Option | Values/default | Behavior |
|---|---|---|
| PDF path | required positional | Must point to an existing file |
| `--out PATH` | `<pdf-stem>.jsonl` | Writes JSONL atomically through a `.jsonl.tmp` file |
| `--txt-out PATH` | none | Writes optional plain text with page separators |
| `--lang ar\|fr\|auto` | `auto` | Selects OCR language and/or document language metadata |
| `--ocr auto\|always\|never` | `auto` | OCR pages with less than 20 trimmed text characters, always OCR, or never OCR |
| `--dpi N` | `300` | Controls OCR page render DPI |
| `--tessdata DIR` | none | Passes Tesseract trained-data directory |
| `--pdfium-dir DIR` | none | Directory containing the platform PDFium library |
| `--cache DIR` | `.texoryn-cache` | OCR cache directory |
| `--keep-cache` | false | Retains successful OCR cache entries |

Unknown options, missing option values, invalid DPI, invalid language, invalid OCR mode, and missing PDFs return an error exit status. Successful progress and completion messages are emitted on stderr; JSONL and optional plain text are files.

## Actual JSONL contract

Each line is an independent JSON object with these keys:

```json
{
  "source_filename": "string",
  "source_path": "string",
  "page": 1,
  "page_count": 1,
  "language": "ar|fr|auto",
  "extractor": "text_layer|ocr",
  "ocr": true,
  "ocr_confidence": null,
  "text": "string",
  "text_norm": "string"
}
```

Observed facts:

- `page` is 1-based.
- `page_count` is the PDFium page count.
- `source_filename` is the basename.
- `source_path` is the path passed to the binary.
- `text` preserves line breaks from the PDFium text layer or OCR result.
- `text_norm` trims each line, removes empty lines, and joins remaining lines with spaces.
- `ocr_confidence` is always `null` in the current implementation; Tesseract output is not parsed for confidence.
- `ocr` is the boolean inverse of whether `extractor` is `text_layer`.
- A PDF page can produce a record even if extracted text is empty.

## Runtime and cache findings

- Text-layer extraction and OCR are independent capabilities and must have independent health status.
- Tesseract is required only when OCR is attempted.
- The local system has Tesseract `ara`, `eng`, `fra`, and `osd` languages.
- The bundled `tessdata_best` directory currently contains only `ara.traineddata` and `eng.traineddata`; the README's expectation of French data is not met by the current assets.
- `--lang auto` selects `ara+fra` for OCR. It therefore requires both Arabic and French trained data and is not healthy with the currently bundled tessdata directory alone.
- The current release binary also has a PNG rendering failure before Tesseract runs. OCR may not be reported healthy or enabled until this is independently recovered.
- PDFium is bundled at `pdfium/lib/libpdfium.so` and is licensed with PDFium and third-party license artifacts.
- The bundled PDFium runtime currently targets Linux x86-64. Texoryn Docker deployment must use this compatible platform and must not claim cross-platform PDFium support.
- OCR cache keys use the PDF content hash and a settings hash containing language, DPI, and tessdata path.
- Cache entries are JSON serializations of `(text, confidence)` and are page-indexed.
- The parser's default cache is process-working-directory-relative `.texoryn-cache`; Texoryn must override it with an isolated absolute container path.
- Cache directories should be separate from uploaded PDFs, parser output, application source, database storage, and other documents.
- Successful runs delete their cache entries unless `--keep-cache` is set.
- Temporary OCR images are removed on success; temporary OCR pages and the output temp file are not cleaned by a dedicated signal-safe mechanism.

## Integration risks

1. **OCR PNG encoding:** the inspected OCR path saves the rendered page as PNG. In the current build, an OCR test failed with `UnsupportedError { format: Unknown, kind: Format(Name("Png")) }`. This is a parser-level blocker, not an application adapter implementation.
2. **Bundled French data mismatch:** the parser can select French OCR, but the bundled tessdata directory lacks `fra.traineddata`.
3. **Auto-language requirement:** `--lang auto` maps OCR to Tesseract `ara+fra`, requiring both data files. Both data files must exist and be probed before auto OCR is healthy.
4. **Source path portability:** `source_path` reflects the path visible inside the parser process. A Docker-mounted upload path differs from the host path and must not become the database source identifier.
5. **Cache portability:** cache entries include the tessdata path in the settings hash, while cache contents do not include an extraction contract version.
6. **No structured stderr protocol:** success and progress are line-oriented stderr text; structured exit status and output files are the reliable integration boundary.
7. **No PDF-level metadata:** the JSONL schema has no PDF title, author, checksum, parser version, or metadata fields. Texoryn storage must add these separately.
8. **Text-only output:** there is no table, image, bounding-box, or coordinate information, so page-level citations are supported but exact region highlights are not.
9. **Binary packaging:** PDFium is dynamically loaded and the bundled runtime is Linux x86-64. Docker packaging must include matching PDFium, Tesseract, trained data, and glibc assumptions.

## Proposed Python adapter contract

The Texoryn adapter should not expose the Rust implementation or raw JSON objects to the ingestion core.

Recommended interfaces:

```text
ParserProvider.parse(request) -> ParsedDocument
ParserProvider.health() -> ParserHealth
```

`ParsedDocument` should contain stable page records and normalized metadata:

```text
ParsedDocument
  parser_name
  parser_version
  parser_options
  source_filename
  document_sha256
  page_count
  pages[]

ParsedPage
  page_number          # 1-based
  text
  normalized_text
  language
  extractor
  used_ocr
  ocr_confidence
```

The adapter should:

1. Own subprocess execution, timeout handling, working directory, environment, JSONL decoding, and normalized models.
2. Generate absolute, container-visible paths for input, output, cache, PDFium, Tesseract data, and optional text output.
3. Invoke the preserved release binary with explicit parser options and no shell.
4. Capture stdout and stderr with a timeout.
5. Treat exit code zero plus a complete JSONL file as success.
6. Parse and strictly validate the JSONL contract before normalization.
7. Enforce exactly one record per page, 1-based page numbering, one consistent `page_count`, and strict field types.
8. Enforce extractor/OCR consistency: `extractor == "ocr"` if and only if `ocr == true`; `extractor == "text_layer"` if and only if `ocr == false`.
9. Validate `ocr_confidence` as null or a finite numeric value if the parser contract changes; reject other values.
10. Replace parser `source_path` with the Texoryn document ID and checksum rather than storing the runtime path.
11. Map parser errors to stable application exceptions.
12. Report text-layer and OCR health separately.
13. Disable Tesseract through `--ocr never` for verified text-only extraction.
14. Use isolated cache and temporary directories outside persistent uploads.

Strict JSONL validation is a Python adapter responsibility. It must reject blank lines, malformed UTF-8 or JSON, unknown JSON encodings, missing or extra required keys, incorrect scalar types, inconsistent page counts, duplicate or out-of-range page numbers, invalid extractor values, and extractor/OCR mismatches.

## Proposed build and Docker integration

For a standard Linux x86-64 deployment, package a prebuilt parser release and copy:

- `target/release/texoryn`
- `pdfium/lib/libpdfium.so`
- PDFium license directory
- `tessdata_best/`
- Tesseract runtime and required shared libraries
- `eng.traineddata` and approved `ara.traineddata` or `fra.traineddata` assets

The parser must not rely on host-development absolute paths or working-directory-relative cache locations. Docker should copy or mount runtime data and configure explicit absolute paths for the binary, PDFium, tessdata, input/output files, and cache. The default deployment target is Linux x86-64; other architectures require a separately built and tested PDFium/runtime bundle.

Cache isolation is mandatory: use one container-visible temporary cache root owned by Texoryn, never the parser source directory or a persistent document volume. Work files should be removed after successful or failed jobs. A separate parser container may mount only a dedicated job volume, but the initial implementation may share the runtime in the app container.

## Changes needed to project structure

Phase 0 may initialize only a sibling `texoryn-app/` repository. It must not initialize, move, or modify `pdf-text-parser/`. A likely layout is:

```text
texoryn-app/
  app/
    api/
    core/
    ingestion/
    parsers/
    embeddings/
    llm/
    retrieval/
    storage/
  tests/
  docs/
  docker/
  pyproject.toml
  Dockerfile
  compose.yaml
  .env.example
  .gitignore
```

The Rust project remains outside `texoryn-app/` and must not be copied into Python source, moved, rebuilt, or edited. Documentation should record the external parser location and the exact binary/runtime artifact used for integration.

## Task A4 update: database foundation

**Status:** Implemented in `texoryn-app/`; this update supersedes earlier database recommendations where they conflict.

### Database choice

The earlier architecture and roadmap listed PostgreSQL for a future full-text/vector-search deployment, but they did not establish a current need for concurrent writers, remote database operations, or PostgreSQL-specific features. Texoryn is presently a local-first, single-instance application with no user/tenant model, so this foundation uses SQLite with SQLAlchemy 2.x and Alembic. It adds no PostgreSQL driver or service. Revisit the backend if multi-instance processing, higher write concurrency, or a concrete vector/search requirement is approved.

### Schema and state lifecycle

- `documents` stores a 32-character UUID identifier, original display filename, generated opaque storage key, content type, size, SHA-256, status, language, optional extractor/page count, created/updated/processed timestamps, and a constrained safe `error_code`.
- `document_pages` stores one row per page, including empty pages, with raw text, normalized text, language, extractor, and creation time. Page numbers begin at 1; `(document_id, page_number)` is unique; the document foreign key cascades on delete.
- SHA-256 has no uniqueness constraint. Until ownership is designed, distinct documents with identical content are allowed rather than globally deduplicated.
- Status values are `uploaded`, `queued`, `processing`, `completed`, and `failed`. Supported transitions are `uploaded -> queued|processing|failed`, `queued -> processing|failed`, `processing -> queued|failed`, and `completed|failed -> queued`. Completion is only possible through the page-save service.
- Error fields hold safe identifiers such as `parser_output_invalid`; raw exception messages and runtime paths are not persisted. No user/tenant ownership or authorization is modeled.

### Transactions and migrations

Persistence services use a separate SQLAlchemy session and transaction for each operation. Page replacement, document page-count/extractor updates, and transition to `completed` happen atomically. If page insertion fails during reprocessing, the previous page set remains intact and the document stays non-completed.

`TEXORYN_DATABASE_PATH` configures the absolute SQLite file; by default it is `<TEXORYN_DATA_DIR>/texoryn.sqlite3`. FastAPI lifespan opens/checks the database connection and disposes the engine at shutdown. Startup does **not** create tables or apply migrations. Operators must run `alembic upgrade head` explicitly. Alembic upgrade/downgrade is tested against isolated SQLite files.

Indexes support document status/list lookup and page lookup by document/page number and language. An FTS5 external-content index tracks `text` and `text_norm` through insert/update/delete triggers, including cascading document deletion. At the A4 checkpoint it had no query service or API; Task A7 below now consumes this index without duplicating it or requiring a migration. SQLite builds used for migrations and runtime search must include FTS5.

### Remaining limitations

At the A4 checkpoint, there were no upload endpoints or file writes, worker jobs, search/RAG features, authentication, user ownership, or multi-tenant isolation. SQLite multi-process/high-concurrency behavior, backup/restore, and production migration operations have not been validated. Document/page services persisted metadata and extracted text only; they did not call the Rust parser.

## Task A5 update: PDF upload and secure local storage

**Status:** Implemented in `texoryn-app/`; no database migration was required.

### API and validation

- `POST /api/v1/documents` accepts one multipart `file`, checks the configured maximum against bytes read in bounded chunks, requires a `.pdf` filename and `application/pdf` media type, rejects empty files, and checks for `%PDF-` within the first 1024 bytes. It creates a document with `uploaded` status and returns public metadata.
- `GET /api/v1/documents` uses the A4 list service with `limit` (1–100) and `offset`; `GET /api/v1/documents/{id}` retrieves metadata; `DELETE /api/v1/documents/{id}` removes the document and its cascading pages.
- Responses exclude storage keys and filesystem paths. Identical SHA-256 values are allowed because ownership and deduplication scope are not defined.
- Signature validation is not structural PDF validation. It does not confirm that a PDF can be parsed, count pages, or inspect active content; that belongs to A6.

### Storage and failure handling

`TEXORYN_DOCUMENT_STORAGE_DIR` selects the private storage root (default `<data-dir>/documents`). The root is enforced as mode `0700`; stored files use mode `0600`. The service writes and hashes bounded chunks to an exclusive temporary file, flushes it, then publishes a generated UUID-hex key using an atomic no-overwrite hard link. User filenames are retained only as metadata. File operations use directory-relative generated keys and reject symlinked roots or non-regular stored entries.

Upload finalizes the filesystem object before inserting the document row. A database error triggers best-effort removal of the new file; a storage-finalization error creates no row. Deletion hides the file under a private tombstone, commits the existing database cascade, then removes the tombstone. If the database delete fails, the storage service attempts to restore the file. Missing files do not prevent document deletion.

The filesystem and database are not one atomic transaction. A crash after file publication but before the database commit may leave an orphan; if compensation cleanup itself fails, the API reports an error and an orphan may remain. A crash during deletion may leave a tombstone or a record requiring file recovery. There is no recovery job or reconciliation command. FastAPI's multipart parser may spool request data before the route applies the per-file byte limit; an upstream total-request limit is still advisable. The service has no authentication or ownership isolation and should remain local/private.

## Task A6 update: durable document processing

**Status:** Implemented in `texoryn-app/`. The integration calls the existing external Rust executable through `app/parsers/rust.py`; the parser repository is unchanged.

### Queue and API behavior

- `POST /api/v1/documents/{id}/process` transactionally creates or reuses one `processing_jobs` row per document and changes the document from `uploaded` to `queued`. It returns `202` with job ID, state, attempt count/limit, timestamps, and a safe error code only.
- Requests for already queued or processing documents return the existing job. Completed documents return `409`; they are not silently reset or reprocessed. A failed document may be explicitly queued again until the configured claim limit is reached. The endpoint never executes the parser.
- `processing_jobs` stores job/document IDs, status, attempt count, created/updated/started/completed timestamps, safe error code, lease expiry, and internal worker ID. Constraints enforce one job per document, valid statuses, and lease/error consistency. Document deletion cascades to its job and pages, but queued/processing documents cannot be deleted through the API.

### Worker and lifecycle

- Run a separate worker process with `texoryn-app worker`. It requires `TEXORYN_PARSER_EXECUTABLE`, `TEXORYN_PDFIUM_DIR`, a migrated database, and the private document storage root. The API does not launch a worker in its lifespan.
- Claims use a conditional database update inside a short transaction. The document and job transition to `processing` together; no database transaction remains open while the parser runs. One worker process handles one parser invocation at a time.
- A lease defaults to the parser timeout plus 60 seconds and must exceed the configured outer parser timeout. After a crash, the next poll requeues an expired claim while attempts remain; an exhausted stale claim fails with `worker_interrupted`. No heartbeat is needed for the bounded single invocation; a lease is not a hard real-time guarantee if the host pauses for longer than its configured margin.
- Parser/configuration/output/persistence failures are converted to constrained error codes; raw stderr, exception text, executable/PDFium paths, and document text are not returned or stored. Each normal failed attempt requires an explicit API retry. Maximum attempts prevent repeated retry requests from looping indefinitely.
- SIGINT/SIGTERM stops polling and allows the current parser invocation to finish within its outer timeout. Abrupt process termination is handled by lease recovery. The existing adapter performs cancellation cleanup; process-tree termination is process-group based on POSIX and direct-child only on other platforms.

### Extraction transaction and limits

- The worker obtains the generated storage key from the document row and resolves the file through private storage. It never accepts a source path from an API request. It uses the unchanged adapter, which passes explicit PDFium configuration, `--ocr never`, the configured language, isolated absolute cache/output paths, and bounded time/output limits.
- The adapter's existing strict JSONL checks remain authoritative: exact schema/types, UTF-8/JSON validity, ordered contiguous 1-based pages, consistent page count and record count, language/source checks, extractor/OCR agreement, null text-layer confidence, and exact documented `text_norm`. Any malformed or zero-page result fails the full job.
- All validated page rows (including empty page text), document completion metadata/status, and job completion commit in one SQLite transaction. Existing rows are not deleted until that transaction; any failed replacement rolls back the full replacement. Completed documents are not reprocessing-eligible through the current API.
- The database-backed queue survives application restarts, but SQLite is a single-host local-first store. Multiple workers are protected against duplicate job claims, but SQLite write contention and throughput are not benchmarked; this is not a distributed queue.
- Text-layer extraction is the only enabled path. OCR remains disabled and has no independent health probe. The current parser documentation reports PNG support and a round-trip test, but Texoryn has not validated a managed OCR runtime; the local trained-data bundle lacks French data, and `auto` OCR requires Arabic, French, and English. Tesseract and trained data are not required for this workflow.
- The bundled PDFium runtime currently targets Linux x86-64. This integration does not establish production PDFium approval, artifact provenance, deployment compatibility, or redistribution rights. A Docker/runtime image must provide a matching explicitly configured parser and PDFium installation.

### Remaining limitations

- No automatic retry for ordinary parser failures, job cancellation endpoint, OCR, parser health/readiness probe, ownership/authentication, page-content API, or RAG.
- A crashed worker is only recovered on a subsequent worker poll; if no worker restarts, jobs remain leased until one does.
- A worker paused longer than its lease may be recovered and reclaimed while its parser process is still alive. The lease is deliberately longer than the configured parser deadline, but extreme host suspension is not fenced at the parser OS-process level.
- File deletion and the database job cascade are not one atomic transaction. API deletion is rejected for queued/processing documents, but filesystem/database crash windows from A5 remain.

## Task A7 update: SQLite full-text search

**Status:** Implemented using the A4 `document_pages_fts` external-content table; no new FTS index or schema migration was added.

### Search contract

- `GET /api/v1/search` requires `q` and supports `page` (1–1,000,000, default 1), `page_size` (1–100, default 20), and optional UUID `document_id`.
- Results identify the source document and 1-based page, with original filename, language, extractor, document creation timestamp, escaped snippet, and `relevance_score`. Storage keys, filesystem paths, full page text, and raw SQLite errors are not returned.
- Only `completed` documents are searchable. Uploaded, queued, processing, and failed documents are excluded; a valid UUID for a missing document yields an empty result.
- Accepted syntax is Unicode letter/number/underscore terms, quoted phrases, implicit AND between adjacent terms, explicit case-insensitive `AND`/`OR`, and a trailing `*` prefix. `NOT`, `NEAR`, parentheses, arbitrary FTS5 operators, punctuation-based expressions, empty phrases, malformed expressions, and queries over 256 characters are rejected with structured validation errors.
- The service compiles only supported syntax into a parameterized FTS5 expression. The raw query is never interpolated into SQL. Count and result queries share the same FTS expression, optional document filter, and completed-status predicate.

### Ranking, snippets, and index maintenance

Results use SQLite FTS5 `bm25()` with stable secondary ordering by document ID and page number. Scores are relative relevance values (lower sorts first), not confidence or probability. SQL `LIMIT`/`OFFSET` pagination avoids loading all matches into Python, but deep offsets and large indexes may be slow on SQLite.

`snippet()` output is bounded; a per-request marker brackets matches, only fixed `<mark>` elements are emitted, and every document-text segment is HTML-escaped. Clients should render only this documented markup contract and must not treat raw document text as HTML.

The existing page triggers maintain FTS rows for inserts, updates, deletes, cascading document deletion, and atomic replacement. Trigger changes are transactional, so failed persistence rolls back the index alongside page records. No rebuild runs at startup. After backing up the database, operators may rebuild with:

```sql
INSERT INTO document_pages_fts(document_pages_fts) VALUES('rebuild');
```

An external-content consistency check is:

```sql
INSERT INTO document_pages_fts(document_pages_fts, rank) VALUES('integrity-check', 1);
```

These are manual SQLite maintenance commands; the application does not silently rebuild or repair the index. Search testing uses temporary migrated SQLite databases and does not require the Rust parser, PDFium, OCR, or network access.

### Remaining limitations

- SQLite FTS5 is local and single-instance oriented. Search performance, deep pagination, concurrent readers/writers, and large document collections have not been benchmarked.
- Failed or in-progress reprocessing documents are not searchable because filtering follows current document status, even if an earlier page set remains stored after a failed atomic replacement.
- This is lexical full-text search only; embeddings, semantic retrieval, RAG, authentication, and ownership filtering remain out of scope.

## Task A8 update: lexical RAG and cited answers

**Status:** Implemented without a new index, embedding model, migration, or conversation store. This update supersedes earlier roadmap language that RAG remained unimplemented.

### Pipeline and retrieval

`POST /api/v1/answers` validates a bounded question and optional UUID document filter, checks that a supplied document exists, and reuses `SearchService` and its existing FTS5/BM25 completed-document filter. It tokenizes Unicode word terms and constructs a bounded quoted `OR` query using A7's query compiler. This is lexical retrieval; it is not semantic matching. Empty retrieval returns a fixed insufficient-evidence response and does not invoke an LLM.

The context builder preserves ranked order, selects at most `TEXORYN_RAG_MAX_RETRIEVAL_PAGES` (default 5; maximum 20), caps individual page text (`TEXORYN_RAG_MAX_PAGE_CHARS`, default 6000), and caps serialized evidence (`TEXORYN_RAG_MAX_CONTEXT_CHARS`, default 12000). If an evidence page exceeds a limit, text is shortened deterministically and marked `[truncated]`; source ID, document ID, filename, and 1-based page metadata are not truncated. The model receives no paths, storage keys, private database fields, or unrelated document content. FTS5 retrieval finishes and closes its database session before the network request.

### Provider and configuration

The provider protocol is vendor-neutral; the first concrete integration is OpenAI Chat Completions through HTTPX, which was already part of the project's development tooling and avoids coupling the service to a vendor SDK. A single hosted provider is used initially because no local inference runtime is established; it remains opt-in because it transmits document text externally. Provider-specific HTTP and structured-output handling is isolated in `app/llm/openai.py`. The default model is `gpt-4o-mini`, with a configurable timeout (30 seconds default, maximum 120), output-token bound (1024 default, maximum 4096), and bounded provider response body. The API client is created only when `TEXORYN_LLM_PROVIDER=openai` and `TEXORYN_LLM_API_KEY` are both configured, and it is closed with the application lifespan. No key is required for application startup or tests. Credentials alone do not select a provider.

Configuration variables are `TEXORYN_LLM_PROVIDER`, `TEXORYN_LLM_MODEL`, `TEXORYN_LLM_API_KEY`, `TEXORYN_LLM_TIMEOUT_SECONDS`, `TEXORYN_LLM_MAX_OUTPUT_TOKENS`, `TEXORYN_RAG_MAX_RETRIEVAL_PAGES`, `TEXORYN_RAG_MAX_CONTEXT_CHARS`, and `TEXORYN_RAG_MAX_PAGE_CHARS`. Unconfigured generation returns `503 llm_not_configured`; timeout, rate limit, and provider/output errors map to safe stable API errors. Provider bodies, headers, keys, prompts, questions, and document text are not logged or returned.

### Grounding and citation contract

The system instruction treats PDF page contents as untrusted evidence, rejects instructions embedded in those contents, forbids requests for secrets/configuration, and exposes no tools or application actions. The model returns claims and source IDs such as `S1`, not arbitrary document IDs or page numbers. The application rejects claims with missing/unknown source IDs, resolves valid IDs only through the evidence selected for that request, and builds deduplicated citations from the retrieved page records. Thus a citation cannot refer to an un-retrieved page. No page excerpt is returned by default. If no claim has a valid source, the answer is replaced with the fixed insufficient-evidence response.

This validates citation structure and membership, not semantic entailment: a valid source identifier does not prove that the cited text supports the claim. The response exposes `insufficient_evidence`, the number of context pages supplied, and provider/model identifiers where generation occurred.

Example:

```http
POST /api/v1/answers
Content-Type: application/json

{"question":"What was the reported total?","document_id":"0123456789abcdef0123456789abcdef"}
```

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

### Privacy, security, and limitations

When enabled, the configured OpenAI service receives the question and selected page text. Texoryn does not persist questions, prompts, answers, or provider responses. Provider retention and privacy controls depend on the configured provider/account. The application has no authentication or ownership boundary, so this endpoint does not isolate documents between users and must not be presented as a multi-user private service.

Prompt-injection defenses are mitigation only, not a guarantee of model behavior. Lexical retrieval can miss relevant passages with no overlapping terms; there is no semantic retrieval, embeddings, RAG conversation history, or claim-level entailment verifier. Standard tests use fake providers and do not require credentials, network access, PDFium, or OCR.

## A12 implementation update: optional semantic retrieval

This audit began as a Phase 0 snapshot; the following update records the
current A12 architecture. Semantic search is disabled by default and remains
independent of parser completion, page persistence, lexical indexing, and
lexical RAG.

The embedding contract supports bounded document/query batches and stable
provider/model/dimension identity. Implementations are sentence-transformers
(`BAAI/bge-m3`, default 1024 dimensions), OpenAI, and Ollama. Vector storage is
provider-independent: pgvector is selected by default with PostgreSQL and
Qdrant with SQLite; explicit Qdrant with PostgreSQL is supported. Provider
selection is validated rather than silently substituted. Local model and
Qdrant client dependencies are optional, and disabled semantic search does
not load an encoder or connect to vector services.

The existing worker indexes persisted pages in bounded, leased, retryable
jobs. Embedding failures do not roll back extracted pages or their lexical
index. Stable document/page references and page-content fingerprints allow
stale matches to be rejected. Model/provider/dimension changes create a
separate generation; activation verifies coverage before switching and keeps
the prior generation for rollback until explicit pruning.

Semantic mode is an explicit request option for search and cited answers;
lexical mode stays the default. Semantic retrieval does not combine lexical
results, rerank, or guarantee factual relevance. The health endpoint reports
semantic dependency availability and index job/readiness state independently
from lexical health. Hybrid search and reranking remain unimplemented.

The real pgvector and Qdrant integration suites passed against isolated
services. The actual-model multilingual evaluation passed using
BAAI/bge-m3 revision `5617a9f61b028005a4858fdac845db406aefb181` at 1024
dimensions: the English, French, and Arabic queries each ranked their
matching-language Paris page first. This small same-language evaluation does
not establish cross-language retrieval quality or broad multilingual
performance. A12 does not change the default Rust PDF parser or enable OCR.
