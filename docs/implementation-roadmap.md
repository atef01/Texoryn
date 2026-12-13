# Texoryn Implementation Roadmap

## Current implementation status

Phase 0 repository setup is complete. Tasks A2 and A3 established the FastAPI foundation and an independently tested Rust parser adapter. The adapter is not yet connected to an upload or persisted document workflow. Persistence, ingestion, retrieval, and the user interface remain unimplemented.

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

Status: foundation and parser adapter implemented; runtime health probes and upload integration remain pending.

Completed:

- FastAPI application bootstrap, validated settings, structured logging, and health/version endpoints.
- Async Rust adapter using explicit parser and PDFium paths, an argument array without a shell, `--ocr never`, and `--lang auto`.
- Python-managed timeout/cancellation handling, bounded process streams and JSONL output, temporary workspace cleanup, and typed parser result/error models.
- Strict JSONL validation for exact fields and types, UTF-8/JSON validity, 1-based contiguous pages, consistent page count and record count, normalization, and text-layer/OCR consistency.
- Fake-executable tests that do not need PDFium, Tesseract, network access, or external services.

Still required in this phase:

- Add independent text-layer and OCR health statuses/probes; `/health` is currently a liveness endpoint only.
- Establish and verify the external parser artifact identity and digest for deployable environments.
- Add deployment packaging only after the parser/PDFium artifact and licensing gates are resolved.

The adapter currently validates a fake executable contract, not a real parser/PDFium runtime. It can be called with a local PDF path, but no HTTP route, upload flow, database record, or user-facing processing status exists yet.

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

## Phase 2: persistence and document ingestion

Objectives:

- Add PostgreSQL and Alembic.
- Add document, document page, ingestion run, and error persistence.
- Implement document fingerprinting and duplicate detection.
- Implement upload validation and local storage.
- Add ARQ and Redis background processing.
- Process parser output without coupling core ingestion to a subprocess implementation.

Acceptance criteria:

- Upload creates a persistent document record.
- Reprocessing is reproducible and explicitly tracked.
- Deleting a document removes indexed and persisted document data.
- Parser or worker failures leave actionable status and errors.

## Phase 3: chunking and embeddings

Objectives:

- Add page-aware chunking.
- Store parser, page, text, chunk position, and source metadata.
- Add SentenceTransformers/BGE-M3 embedding provider.
- Add pgvector storage and a vector abstraction.
- Record embedding model and dimensions to prevent silent incompatibility.

Acceptance criteria:

- Chunk results remain traceable to document and 1-based page.
- Configuration changes do not silently migrate existing embeddings.
- Vector search returns real persisted chunks.

## Phase 4: retrieval and grounded RAG

Objectives:

- Add retrieval engine and provider-independent LLM interface.
- Add Ollama as the local default.
- Add grounded answer prompts and citation validation.
- Persist conversations and messages.
- Validate every citation against document and page records.

Acceptance criteria:

- Answers only use retrieved evidence.
- Citation page numbers exist in the source document.
- Unsupported answers are explicitly identified.
- Conversations persist across restarts.

## Phase 5: frontend and deployment

Objectives:

- Add the selected web frontend.
- Add document library, upload, reprocessing, deletion, chat, and citation navigation.
- Add Docker Compose for PostgreSQL, pgvector, Redis, ARQ, backend, and optional frontend.
- Add optional Ollama integration only when enabled.

Acceptance criteria:

- Documented local startup works.
- No development-machine-specific paths are required.
- Health, readiness, backup, restore, and troubleshooting documentation match behavior.

## Phase 6: optional parsers and production hardening

Objectives:

- Add PyMuPDF provider only after the core adapter is stable.
- Consider Docling and Marker as optional providers.
- Add OpenAI and Anthropic only when explicitly configured.
- Add LangGraph only if a concrete workflow requirement exists.
- Add end-to-end tests, security checks, license review, release packaging, and backup tests.

## Next implementation approval point

The next implementation task should define upload and document-record behavior before connecting the adapter to an API route. Keep the existing adapter as the default Rust PDF extraction provider; do not begin OCR recovery, persistence, or deployment packaging without their own scoped approval.
