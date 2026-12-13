# Texoryn Python Application Implementation Audit

> Historical pre-Task-A2 snapshot. The application foundation has since been implemented; see `README.md` and `docs/implementation-roadmap.md` for current status.

**Audit date:** 2026-12-13
**Scope:** Read-only audit of `texoryn-app/` and its documented integration with the sibling Rust parser. No application or parser source was changed.

## Executive finding

The correct local Python application Git root is `/home/atef/Desktop/jort-parser/texoryn/texoryn-app`. The Python project is at Phase 0 only: package initializers, project metadata, a README, and architecture documents exist, but there is no application entry point, runtime dependency, API, parser adapter, persistence layer, test case, or end-to-end workflow.

The first workflow cannot run today. Its implementation can begin: a text-layer-first vertical slice can use the existing Rust parser with OCR explicitly disabled. Before implementing the adapter, reconcile the stale app integration document with the current Rust parser contract. OCR is not required to deliver that initial text-layer workflow and should remain independently gated.

The Git root is locally verified, but `git remote -v` returned no remotes. The local checkout therefore cannot be confirmed as connected to the expected GitHub repository `atef01/Texoryn`. Git reports no commits on `master`; all existing project files are untracked. No existing uncommitted changes were overwritten.

## Repository and evidence

The audited repository is:

```text
/home/atef/Desktop/jort-parser/texoryn/texoryn-app
```

Its source/configuration/test tree contains:

```text
app/
  __init__.py
  api/__init__.py
  core/__init__.py
  embeddings/__init__.py
  ingestion/__init__.py
  llm/__init__.py
  parsers/__init__.py
  retrieval/__init__.py
  storage/__init__.py
tests/__init__.py
docs/
  architecture-audit.md
  implementation-roadmap.md
  integrations/rust-pdf-parser.md
README.md
pyproject.toml
.gitignore
```

All Python files are package/test docstrings only (414 bytes total). The docs describe intended or previously observed behavior; they are not evidence that the corresponding Python capability exists.

Relevant documentation:

- `README.md` says application implementation has not started and lists the planned architecture.
- `docs/architecture-audit.md` records the intended parser adapter, JSONL contract, and earlier OCR/runtime observations.
- `docs/implementation-roadmap.md` separates parser adapter, OCR recovery, persistence/ingestion, retrieval, and frontend phases.
- `docs/integrations/rust-pdf-parser.md` documents the parser CLI and intended Python contract, but parts of its CLI/runtime description are stale relative to the current sibling parser documentation/source.

The project has no lockfile, requirements file, `.env.example`, Dockerfile/Compose file, migrations directory, or database configuration. `pyproject.toml` sets Python `>=3.11`, setuptools packaging, pytest discovery, and Ruff rules. It declares no application dependencies and no dev dependency group; the pytest/Ruff settings configure tools but do not install or pin them. The license remains undecided, as the README states.

The separate Rust repository is `/home/atef/Desktop/jort-parser/texoryn/pdf-text-parser`, with its own Git root and worktree. Its documented release executable currently exists and is executable at `target/release/texoryn`. It was inspected read-only and not modified.

## Current architecture and implementation inventory

The planned architecture in `README.md` is FastAPI, PostgreSQL/pgvector, Redis/ARQ, parser/embedding/LLM provider abstractions, retrieval, and a local-first interface. The actual Python application currently has no runtime architecture: package directories are placeholders and no components interact.

Classification uses **implemented and tested**, **implemented but insufficiently tested**, **partially implemented**, and **missing**. There is no Python behavior to classify as implemented or tested.

| Area | Current status | Evidence / notes |
|---|---|---|
| Application entry point and API routing | **Missing** | No `main.py`, ASGI app, route modules, or FastAPI dependency. `app/api/__init__.py` is a placeholder. |
| Authentication / authorization | **Missing** | No identities, sessions, permissions, or ownership checks. |
| Database, models, migrations | **Missing** | No ORM/database dependency, connection configuration, model, or migration. |
| Document management and persistence | **Missing** | No document/page records, checksums, status model, or lifecycle operations. |
| Upload and file storage | **Missing** | No upload route, validation, size policy, storage adapter, or deletion behavior. |
| Background processing | **Missing** | No queue, worker, task, retry policy, or status transition. ARQ/Redis are only planned in documentation. |
| Parser integration | **Missing** | `app/parsers/__init__.py` is a placeholder. No executable resolution, subprocess invocation, timeout, output handling, version pin/check, or PDFium configuration. |
| JSONL validation / normalized page models | **Missing** | Requirements are documented, but no validator or models exist. |
| Search, chunking, embeddings, vector storage | **Missing** | `app/retrieval/`, `app/embeddings/`, and storage packages contain only placeholders. No FTS, chunker, embedding provider, or vector query. |
| LLM / RAG / citations | **Missing** | `app/llm/` is a placeholder. No prompt, provider, retrieval-to-answer flow, citation validation, or conversation persistence. |
| Configuration and environment | **Partially implemented** | Python version and tooling configuration exist in `pyproject.toml`; runtime settings, environment parsing, secrets handling, and `.env.example` do not. |
| Logging and application errors | **Missing** | No application logging, error types, request correlation, or error mapping. |
| User interface / status display | **Missing** | No frontend or document status view/API. |
| Tests | **Missing** | Only `tests/__init__.py`; no test functions, fixtures, or test data. |

### Tests and validation coverage

There are no Python tests to run and no test coverage of upload, persistence, parser behavior, JSONL rejection cases, search, RAG, or citations. `pyproject.toml` configures pytest discovery under `tests/`, but does not declare pytest as a dependency. No application test suite was run because there are no test cases and installing or changing tooling is out of scope.

The Rust parser has its own tests and documented runtime checks, but those do not validate Python adapter behavior or the end-to-end app.

## PDF ingestion and parser integration

### Application behavior

Every application-side ingestion item is **missing**: PDF upload, file type and size validation, safe storage naming, document metadata, processing jobs/status, parser invocation, JSONL validation, page persistence, failure recovery, retry/deduplication, and progress reporting.

The README documents a development parser path of `../pdf-text-parser/target/release/texoryn`; no Python code resolves or verifies that path. There is no configurable managed-runtime path, checksum/manifest verification, parser-version check, or packaging contract. The expected parser binary is a development artifact, not proof of a release-managed runtime.

No application subprocess behavior exists. Consequently there is no implementation to assess for argument-vector use versus a shell, process timeout, working directory/environment, output capture limits, exit-code handling, temp-file cleanup, or raw stderr redaction.

### Current Rust contract relevant to the future adapter

Read-only inspection of the sibling parser's current `src/main.rs`, `Cargo.toml`, `docs/cli-reference.md`, `docs/output-schema.md`, and `docs/known-limitations.md` confirms:

- The parser accepts JSONL output through `--out`; records are page-level, ordered, and 1-based.
- `--pdfium-dir` is authoritative when supplied. Explicit selection errors do not fall back to system PDFium. System lookup is used only when the option is omitted, for development compatibility. A managed runtime should pass the verified absolute directory.
- The parser currently exposes resource controls including input size, page count, render limits, total duration, and Tesseract timeout. These do not replace application-level limits or a bounded subprocess lifetime.
- The parser help does not expose a parser `--version` option. Python version identity should therefore come from a pinned artifact/release manifest and digest, not an assumed runtime version command.
- The current JSONL `ocr_confidence` can be a number or `null`; it is not always null. A Python validator must reject non-finite/out-of-range values and preserve the documented semantics.
- The parser retains OCR cache entries; `--keep-cache` is now a compatibility option and does not cause automatic cleanup. The app must own cache isolation, retention, and cleanup policy.

**Integration-document drift at audit time:** the original integration notes said an explicit PDFium bind could fall back to system PDFium; the current parser behavior is fail-closed. They documented only `ar|fr|auto` while the parser also supports `en`; said `auto` selects `ara+fra` while the parser requires `ara+fra+eng`; said successful cache entries are removed by default; and said confidence is always null. Task A2 corrected these details in `docs/integrations/rust-pdf-parser.md`.

The app's older architecture/roadmap documents also describe a PNG encoding failure. The current Rust `Cargo.toml` enables PNG support, and its current `docs/known-limitations.md` says PNG encoding is enabled and covered by an image round-trip test; it reports Arabic OCR manually verified. This audit did not execute parser tests or OCR, so this is a documentation/source inspection, not independent runtime verification.

Current OCR asset limitation, as reported by the Rust parser's current docs: the local bundled tessdata has `ara` and `eng`, but no `fra`; French OCR is unavailable with that bundle, and `auto` requires all three languages. Thus OCR health remains separate from text-layer health and is not ready for a managed runtime based on these local assets. The earliest application adapter should pass `--ocr never` for a verified text-layer-only path until OCR assets/runtime are independently provisioned and probed.

## Search and RAG

No extracted text is persisted. There are no document/page relationships, page-aware chunks, full-text index, embeddings, vector store, retrieval service, LLM provider, prompt construction, answer-grounding checks, citation references, or conversations. Installing or planning a dependency would not establish any of these capabilities; the app currently declares no runtime dependencies at all.

Page citations require preserving the chain from each stored page or chunk to a document ID and 1-based page number. That relationship and all citation validation remain unimplemented.

## Security and reliability findings

No user-facing application endpoint currently exists, so the items below are implementation blockers and future exposure risks, not confirmed exploitable vulnerabilities in a running Python service.

| Severity | Finding | Evidence and consequence |
|---|---|---|
| **Blocker** | No application workflow is implemented. | There is no API, upload, processing, storage, search, or RAG code. The requested workflow cannot run. |
| **High** | No authentication, ownership, or tenant isolation design is implemented. | No user/document ownership exists. Before exposing the app beyond a trusted single-user boundary, define authorization and enforce document access on every operation. |
| **High** | No upload/resource boundary exists. | No validation, size cap, safe generated storage name, quota, or cleanup policy. Future uploads must not use a client filename as a path; apply file/signature validation and bounded storage/processing. The Rust parser has resource limits, but app admission limits and worker/container limits are still required. |
| **High** | Parser execution trust and lifecycle are not implemented. | No pinned executable, checksum/manifest, absolute runtime settings, timeout, shell-free invocation, isolated work/cache directories, or output limits. A managed runtime must supply explicit absolute PDFium configuration; do not rely on system fallback. |
| **High** | Adapter documentation is inconsistent with the current parser. | Stale fallback, OCR-language, confidence, and cache descriptions could cause invalid health checks, false confidence, or unsafe runtime assumptions. Resolve before writing adapter contract tests. |
| **Medium** | No transaction, idempotency, or retry policy exists. | Duplicate submissions or worker retries could duplicate page records or leave a document falsely complete. Persist state transitions and page writes atomically or make them safely repeatable. |
| **Medium** | No logging/error policy exists. | Parser stderr can contain diagnostics and paths. Future logs should be bounded and must not expose document text, secrets, or sensitive host paths to API responses. |
| **Medium** | No artifact/runtime compatibility policy exists. | A development binary path does not establish parser version, ABI, platform compatibility, or redistribution approval. Bind to a release manifest and verified runtime before deployment. |

## Minimum implementation sequence

The smallest useful first version can avoid embeddings and a vector database: PostgreSQL full-text search over page-aware text/snippets can provide initial search and retrieval for grounded RAG. Add vector embeddings only if semantic search is a demonstrated requirement. This retains the planned PostgreSQL/ARQ/Redis direction while avoiding an embedding model in the first vertical slice.

1. **Foundation and contract cleanup.** Add a Python runtime dependency/configuration group, FastAPI entry point, settings validation, health/readiness endpoints, and reconcile `docs/integrations/rust-pdf-parser.md` with the current parser CLI/schema. Pin a supported parser artifact identity and define text-layer versus OCR health separately.
   **Validate:** settings tests for missing/invalid absolute runtime paths; API startup/health tests; contract tests checked against captured current CLI/schema fixtures.

2. **Persistence and storage foundation.** Add migrations and document/page/processing records with stable IDs, checksum, original display name, generated storage path, page number/text, and explicit status/error fields. Define transaction and deletion behavior.
   **Validate:** migration up/down or clean-database tests; repository tests for page/document relations, unique page numbers, and transactional status updates.

3. **Secure upload and status API.** Validate file size and PDF content, create generated storage names, keep storage outside source/runtime/cache directories, create a pending document record, and expose status/progress/error safely. Enforce authorization/ownership before multi-user exposure.
   **Validate:** tests for invalid/non-PDF/oversize input, path-like filenames, duplicate content policy, access control, and status transitions.

4. **Rust parser adapter.** Use an argument list without a shell; pass explicit absolute input/output/cache/PDFium paths; use a bounded timeout and controlled environment; capture and bound stderr; map nonzero exits to stable application errors. Strictly validate UTF-8/JSONL, exact record count, page sequence, consistent page count, required keys/types, extractor values, and `ocr == (extractor == "ocr")`. Normalize records and discard runtime `source_path` as an application identity. Begin with OCR disabled for the text-layer slice.
   **Validate:** fake-executable unit tests for timeout/nonzero/missing output and malformed, blank, duplicate, reordered, wrong-type, inconsistent-count, or extractor-mismatch records; one smoke test using a known text PDF and explicitly configured PDFium. Verify explicit PDFium failure never falls back.

5. **Idempotent ingestion worker.** Enqueue a document once, transition through pending/processing/complete/failed, persist page records safely, and support explicit retry without duplicate pages. Use the already-planned ARQ/Redis worker if durable asynchronous processing is the initial deployment target.
   **Validate:** worker tests for success, parser error, retry, duplicate enqueue, process restart, and atomic status/page persistence.

6. **Page-aware search and retrieval.** Store page text and expose document-scoped search. Use PostgreSQL full-text search first; retain document ID, page number, and source snippet for every result.
   **Validate:** integration tests with multi-page fixtures proving relevant result ranking and exact document/page mapping.

7. **Grounded RAG and citations.** Add the planned local LLM provider behind a small interface; retrieve page-aware passages, construct a constrained evidence prompt, require structured source references, and validate every citation against retrieved/stored pages. Return an explicit insufficient-evidence response.
   **Validate:** tests for valid citations, nonexistent/wrong-document pages, unsupported answers, and retrieval-to-answer source traceability; deterministic mocked-LLM tests plus an opt-in local-model smoke test.

8. **Minimal document/chat interface.** Add the smallest UI that uploads a PDF, displays processing status, searches, asks a question, and renders validated page citations.
   **Validate:** end-to-end test from upload through completion, search, answer, and citation navigation using a known multi-page PDF.

## Can first-workflow implementation begin?

**Yes, as a new implementation phase; no, as an already usable workflow.** The app repository has no source behavior that must be preserved, and the existing architecture gives a starting point. Start with foundation/contract cleanup and text-layer extraction (`--ocr never`). Do not claim OCR readiness based on the old app docs, and do not begin managed deployment until parser artifact identity, PDFium runtime provenance, and explicit runtime paths are settled. The user-facing multi-user deployment also needs an authorization/isolation decision before exposure.

## Audit limitations

This was a static, read-only audit. No application tests existed. No dependencies were installed, migrations run, source files changed, parser tests/builds run, or OCR executed. Parser runtime observations above are attributed to the current sibling source and documentation, not independently reproduced.
