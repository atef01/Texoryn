# Rust PDF Parser Integration

## Parser identity

- Package: `texoryn`
- Package version: `0.1.0`
- Binary: `target/release/texoryn`
- Source: `src/main.rs`
- Language: Rust 2021 edition
- Primary role: PDFium text extraction with optional Tesseract OCR
- Repository: sibling `../pdf-text-parser/`; it remains external to this application.

This is the existing Rust parser. Texoryn must integrate it rather than replace or recreate it in Python.

## Runtime artifact

The development checkout currently documents `../pdf-text-parser/target/release/texoryn` as the executable. That build-tree path is not a managed release contract. Do not copy or rebuild parser source as part of this application foundation, and do not treat the current local binary or PDFium library as approved for production redistribution.

The Rust `Cargo.toml` currently lists:

- `pdfium-render 0.8`, with `pdfium_latest` and `image`
- `image 0.25` with PNG support
- `serde 1` with derive support
- `serde_json 1`
- `sha2 0.10`

## Executable CLI

```text
texoryn <file.pdf> [options]
```

| Argument | Current behavior |
|---|---|
| `<file.pdf>` | Required first positional argument. Must be a file. |
| `--out PATH` | JSONL destination; defaults to the input path with its extension replaced by `.jsonl`. |
| `--txt-out PATH` | Optional plain-text output. Not required by the Python adapter. |
| `--lang ar\|fr\|en\|auto` | Language label and OCR language selection; default `auto`. |
| `--ocr auto\|always\|never` | OCR policy; default `auto`. Texoryn's initial workflow must pass `never`. |
| `--dpi N` | OCR render resolution; default `300`, bounded by `--min-dpi` and `--max-dpi`. |
| `--max-input-mb N` | Maximum input size in MiB; default `512`. |
| `--max-pages N` | Maximum page count; default `2000`. |
| `--min-dpi N`, `--max-dpi N` | OCR DPI bounds; defaults `36` and `600`. |
| `--max-render-width N`, `--max-render-height N` | Render dimension limits; default `20000` pixels each. |
| `--max-pixels N` | Render pixel limit; default `40000000` pixels per page. |
| `--max-duration SECONDS` | Cooperative whole-document processing deadline; default `1800`. |
| `--ocr-timeout SECONDS` | Per-page Tesseract timeout; default `120`. |
| `--tessdata DIR` | Optional Tesseract trained-data directory. Not needed with `--ocr never`. |
| `--pdfium-dir DIR` | Explicit PDFium directory. When supplied, it is authoritative and never falls back to system PDFium. |
| `--cache DIR` | OCR cache directory; default `.texoryn-cache` relative to the process working directory. |
| `--keep-cache` | Compatibility option; cache entries are always retained whether supplied or not. |
| `-h`, `--help` | Prints usage and exits successfully. |

Unknown options and invalid arguments fail the invocation. The parser stages JSONL output and publishes it only after successful processing. Avoid `--txt-out` in the initial adapter; the Python integration should treat any nonzero process exit as failure even if an output file is present.

## PDFium loading

When `--pdfium-dir` is present, the parser validates the directory and expected library, then loads only that library. Missing, invalid, unreadable, unloadable, or incompatible explicit runtimes return contextual errors; there is no system fallback. If the option is omitted, the parser may use system PDFium for development compatibility.

Texoryn must pass an explicit absolute `--pdfium-dir`; it must never rely on implicit system selection. A missing or invalid configured directory is a configuration error, not a fallback request. The local bundled runtime is Linux x86-64 and is not verified for production redistribution.

Runtime risk: PDFium support is Linux x86-64 for the bundled library. A different architecture or operating system needs a compatible PDFium build.

## Tesseract loading

OCR invokes the external `tesseract` executable. The parser resolves the executable once and reuses it for language preflight, version identification, and OCR. Preflight and the version query are bounded; required model names are checked with `--list-langs` before OCR runs. None of this is needed with `--ocr never`.

For the OCR language:

| Parser language | Tesseract language |
|---|---|
| `ar` | `ara` |
| `fr` | `fra` |
| `en` | `eng` |
| `auto` | `ara+fra+eng` |

For OCR, the parser requests TSV output using Tesseract's `--psm 3` and `--oem 1` options. It parses the TSV and averages valid word-level confidence values for each page.

An explicit parser `--tessdata DIR` is passed to Tesseract as `--tessdata-dir DIR`.

The bundled `tessdata_best` directory currently contains `ara.traineddata` and `eng.traineddata`, not `fra.traineddata`. It cannot satisfy French OCR or `auto` OCR, which requires all three `ara`, `fra`, and `eng` models. The initial application workflow uses `--ocr never`, so it does not require Tesseract or trained data.

## OCR behavior

OCR policy:

- `never`: never OCR; use PDFium text.
- `always`: OCR every page.
- `auto`: OCR when the trimmed text layer is fewer than 20 UTF-8 bytes. `auto` is multilingual OCR mode, not language detection.

The current Rust documentation reports PNG support enabled and covered by an image round-trip test. It also reports an Arabic OCR manual check. These are parser-project reports, not a Texoryn-managed runtime verification. French and multilingual `auto` OCR remain unavailable with the local bundle.

## Independent health statuses

The parser adapter currently performs text-layer extraction only; health probes are not implemented. When added, report independent statuses:

- **Text-layer extraction:** PDFium runtime availability and a text-extraction probe.
- **OCR:** Tesseract availability, PDFium rendering availability, trained-data availability, and an OCR probe.

Text-layer health must not depend on Tesseract or OCR rendering, and OCR health must not depend on text-layer extraction succeeding. The app may remain usable for text-layer documents while OCR is degraded. OCR requests must fail explicitly rather than silently fall back to text-layer extraction.

## OCR cache

The cache directory defaults to `.texoryn-cache` and is working-directory-relative.

Cache entry name:

```text
<pdf-fingerprint>_<settings-fingerprint>_p<page>.json
```

- PDF identity: SHA-256 of PDF content.
- Settings identity: versioned SHA-256 identity including language/model selection, DPI, Tesseract version/options, and hashes of the selected trained-data files.
- Cache value: versioned JSON containing OCR text and confidence, with structural and range validation.

Cache entries are always retained; `--keep-cache` is accepted only for compatibility. The cache is OCR-specific and can contain extracted text. The application must use an isolated absolute cache directory with an explicit retention/cleanup policy when OCR is introduced. `--ocr never` does not require Tesseract OCR data.

The adapter currently passes an absolute cache directory inside its per-invocation temporary workspace under `TEXORYN_DATA_DIR`. It is isolated from parser source, uploaded-file storage, and database storage, and is removed after each invocation. Since the current invocation uses `--ocr never`, no OCR cache entries are expected. If OCR is introduced, define retention and cache-versioning policy before making the cache persistent. The parser's working-directory-relative `.texoryn-cache` default is not used and is unsuitable for Docker or production execution.

## JSONL output schema

One object is emitted per PDF page.

```json
{
  "source_filename": "texoryn-audit.pdf",
  "source_path": "/tmp/texoryn-audit.pdf",
  "page": 1,
  "page_count": 2,
  "language": "en",
  "extractor": "text_layer",
  "ocr": false,
  "ocr_confidence": null,
  "text": "page text",
  "text_norm": "page text"
}
```

Field semantics:

- `source_filename`: file basename; may be empty if it cannot be represented as UTF-8.
- `source_path`: path as supplied to the parser; it may be relative and is not an application identity.
- `page`: 1-based page number.
- `page_count`: PDFium page count.
- `language`: requested label: `ar`, `fr`, `en`, or `auto`; `auto` does not claim single-language detection.
- `extractor`: exactly `text_layer` or `ocr`.
- `ocr`: `true` for OCR extraction.
- `ocr_confidence`: finite number or `null`; OCR confidence is an arithmetic mean of valid Tesseract word-level values on a 0–100 scale, not a calibrated probability. Text-layer pages use `null`.
- `text`: extracted text.
- `text_norm`: lines trimmed, empty lines removed, remaining lines joined with spaces.

## Timeout and process errors

The parser's `--max-duration` is a cooperative parser deadline; it cannot interrupt an in-progress PDFium call or blocking filesystem operation. `--ocr-timeout` limits individual Tesseract calls and is irrelevant with `--ocr never`. Python must also impose an outer subprocess timeout, chosen to exceed the configured parser deadline and cleanup grace.

Successful parser execution exits with status zero. Argument, PDFium, extraction, OCR, serialization, and filesystem failures return nonzero and diagnostics on stderr. Stderr is human-oriented, not a stable machine-readable protocol; Python should map nonzero exits to a stable application error and must not expose raw stderr to API clients. The parser CLI has no parser `--version` option, so a future integration must pin artifact identity and digest outside this CLI.

## Runtime requirements

The runtime must provide:

- the Rust `texoryn` executable at the explicitly configured `TEXORYN_PARSER_EXECUTABLE`;
- the compatible PDFium library in the explicitly configured `TEXORYN_PDFIUM_DIR`;
- an absolute writable `TEXORYN_DATA_DIR` for temporary input-processing artifacts and bounded JSONL output;
- Tesseract and trained data only if OCR is enabled in a future, separately validated workflow.

The adapter validates the configured executable, PDFium directory, and platform-specific library; it never discovers a replacement or downloads a runtime. The bundled PDFium artifact currently targets Linux x86-64 and is not a verified production artifact. A Docker image must supply the application, a compatible parser executable, and PDFium runtime for the image architecture, while preserving the explicit paths and writable isolated data directory. Do not rely on the parser's relative cache default or a host-specific path in the container.

## Plain-text output

When `--txt-out` is supplied, the parser writes:

```text
--- page 1 ---
<text>

--- page 2 ---
<text>
```

Pages with empty normalized text do not add page sections.

The plain-text file is derived output and is not needed for ingestion if JSONL provides the source pages.

## Earlier smoke-check record

The original integration notes recorded a two-page text-PDF smoke check of a local parser binary, including one JSONL record per page and 1-based page values. This historical result is not a test of the Python application, does not verify the current runtime artifact, and must be repeated against an approved parser release before deployment.

## Implemented Python adapter

`app/parsers/rust.py` is the only application module that knows the parser CLI and JSONL contract. `RustParserAdapter` returns immutable typed dataclasses from `models.py`; parser failures use HTTP-independent structured errors from `errors.py`. The A6 processing worker invokes this adapter; it does not duplicate parser command construction or JSONL parsing.

The current invocation is equivalent to:

```text
<configured absolute parser executable>
<absolute-input-path>
--lang <configured-language>
--ocr never
--pdfium-dir <absolute-pdfium-dir>
--cache <absolute per-invocation temporary cache directory>
--max-input-mb <input size rounded up to MiB>
--max-duration <cooperative parser deadline>
--out <absolute-output-path>
```

The adapter uses `asyncio.create_subprocess_exec` with an argument array and a temporary working directory; it does not invoke a shell. It passes no `--tessdata`, `--txt-out`, or OCR rendering options. The default language is `auto`, which the parser echoes as the requested label; because OCR is forced off, it does not trigger Tesseract language selection or language detection.

### Input, runtime, and process handling

- The input must resolve to a readable regular file and must not exceed `TEXORYN_MAX_UPLOAD_SIZE_BYTES`.
- Parser executable and PDFium directory must be configured explicitly. The executable must be executable; the PDFium directory must contain the platform-specific library (`libpdfium.so` on Linux, `libpdfium.dylib` on macOS, or `pdfium.dll` on Windows). Invalid explicit paths fail without fallback.
- The adapter creates a mode-restricted, per-call temporary workspace under `TEXORYN_DATA_DIR`. Output and cache paths are absolute; the workspace is removed after success or failure.
- Python enforces `TEXORYN_PARSER_TIMEOUT_SECONDS` as an outer deadline. The Rust `--max-duration` is cooperative and is capped at 1800 seconds, normally one second shorter than the outer timeout. Timeout and cancellation terminate and reap the child. POSIX runs in a new process session and are terminated as a process group. On non-POSIX systems, cleanup is limited to the direct child and cannot guarantee descendant termination.
- Captured stdout and stderr are capped at 64 KiB and 256 KiB respectively. JSONL has a configurable `TEXORYN_PARSER_OUTPUT_MAX_BYTES` cap (128 MiB default, 512 MiB maximum); records are read incrementally, not loaded from an unbounded file. The validated page records themselves are retained in the returned result.
- Nonzero exit codes become `ParserExecutionError` values with a stable code and exit status. Raw stderr, document text, and absolute internal paths are not included in the error message. The subprocess output is not logged.

### Strict JSONL validation

The adapter rejects missing or unreadable output, empty files, malformed or non-UTF-8 lines, blank lines, duplicate JSON object keys, non-standard JSON constants, truncated lines, and output exceeding the configured limit. Every record must contain exactly the ten documented keys—missing and extra fields both fail.

It also verifies that strings, integer fields (not booleans), and the `ocr` boolean have the expected types; language matches the request; page numbers are contiguous and 1-based; `page_count` is positive and consistent; and the total record count equals `page_count`. `source_path` must equal the absolute input path passed to the parser and is metadata only, never trusted for filesystem access. `extractor` must be `text_layer`, `ocr` must be false, and `ocr_confidence` must be null because OCR is forbidden for this adapter. `text_norm` must exactly equal the parser's documented normalization of `text` (trim each line, remove empty lines, join with spaces). Any violation rejects the entire result; malformed records are never skipped.

The adapter does not validate document checksums or pin a parser version. The Rust CLI has no version option, so a deployable parser artifact still needs external release identity and digest controls.

## A6 document processing worker

The API endpoint `POST /api/v1/documents/{document_id}/process` only enqueues work in the SQLite database and returns `202 Accepted`. It does not invoke the parser in the request. The independent worker is started with:

```bash
texoryn-app worker
```

The worker requires a migrated database and explicit `TEXORYN_PARSER_EXECUTABLE` and `TEXORYN_PDFIUM_DIR` settings. It never searches `PATH` for the parser or system PDFium. It obtains the document's generated storage key from the database, verifies the corresponding regular file through the private storage service, and passes that internal path to `RustParserAdapter.parse()`. API input never supplies a filesystem path. The file remains in the private storage root; the adapter uses its existing isolated per-invocation workspace for absolute JSONL/cache outputs and cleanup.

### Job state and retry behavior

- One durable `processing_jobs` row exists per document. Enqueueing and the document `uploaded -> queued` transition are one transaction. Duplicate requests while queued or processing reuse the existing job.
- Completed documents receive `409` and are not silently reprocessed. A failed document can be explicitly retried by another process request until `TEXORYN_WORKER_MAX_ATTEMPTS` is reached. The count increments at claim time; normal parser failures are terminal until an explicit retry.
- The worker claims a job with a conditional update and changes the document to `processing` in the same short SQLite transaction. No database transaction is held while parsing. The worker then commits all extracted pages, document completion metadata, and job completion together.
- The lease duration defaults to `TEXORYN_PARSER_TIMEOUT_SECONDS + 60` and a configured lease must exceed the parser timeout. A later worker poll requeues an expired claim while attempts remain; an exhausted claim fails with `worker_interrupted`. This permits recovery after restart but is not distributed scheduling or a host-suspension-proof lock.
- `SIGINT`/`SIGTERM` stops polling and allows the current bounded parser invocation to finish. Abrupt shutdown is handled by lease expiry. The adapter terminates/reaps the process group on POSIX; on other platforms it can only guarantee direct-child cleanup.
- Job and document errors contain stable codes only. Raw stderr, exception text, executable/PDFium paths, and extracted page text are not returned by the processing endpoint or stored as error details.

### Extraction behavior and deployment limits

The initial worker passes `--ocr never` through the adapter. Text-layer extraction therefore does not require Tesseract or trained-data files; there is no OCR fallback. The adapter's existing strict JSONL validation remains unchanged, and the complete output must be valid before any page write starts. Page sequence/count, schema, extractor/OCR, and normalization validation are not repeated with weaker rules in the worker.

The worker rejects an empty result, retains legitimate empty-text pages, and persists the parser's exact `text_norm`. An insertion or database failure rolls back page replacement, document completion, and job completion together. Completed documents cannot be reprocessed through the current API; therefore a failed new attempt cannot replace or remove an existing completed page set.

The parser project's current documentation reports PNG support and an image round-trip test. This is not a Texoryn-managed OCR runtime validation. OCR remains disabled; the local trained-data bundle lacks `fra.traineddata`, and `auto` OCR requires `ara`, `fra`, and `eng`. Older application audit notes recorded a PNG encoding failure; that report is historical and does not override the current parser documentation, but must be reconciled by an approved runtime smoke test before OCR can be enabled.

The bundled PDFium runtime currently targets Linux x86-64. The A6 integration and its fake-executable tests do not establish production PDFium approval, artifact provenance, deployment compatibility, or redistribution rights. A Docker/runtime deployment must supply a compatible explicitly configured parser/PDFium pair. SQLite protects claims with short conditional transactions, but multi-host scheduling and high write concurrency are out of scope.
