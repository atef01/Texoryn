# Texoryn

Texoryn is a planned self-hosted, local-first PDF intelligence and retrieval-augmented generation (RAG) platform. This repository now contains the minimum Python API foundation; document processing and RAG are not implemented.

## Current status

Implemented:

- FastAPI application entry point.
- Validated environment-based settings.
- JSON structured application logging and consistent API error responses.
- `GET /health` and `GET /version`.
- Async Rust parser adapter with explicit executable/PDFium configuration, subprocess timeout handling, bounded output, and strict JSONL validation.
- Settings, API, and parser-contract tests.

Not implemented: PDF upload, persistence, background processing, search, embeddings, RAG, authentication, and a frontend. The adapter can process an explicitly supplied PDF path, but it is not yet connected to an API upload or document workflow. It always passes `--ocr never`; OCR is not implemented.

## Architecture decisions

- **API:** FastAPI was selected in the original project architecture and retained. The API layer owns HTTP routes and response schemas; services produce system information; `app/core/config.py` owns configuration; `app/infrastructure/` owns operational integrations such as logging.
- **Configuration:** Pydantic Settings reads `TEXORYN_*` environment variables and validates values at startup. No `.env` file is loaded implicitly.
- **Logging:** The application uses Python's standard logging library with JSON-formatted records; no separate logging service or library is required.
- **Environment separation:** Interactive API docs are available in development and disabled in production. Production requires explicit parser and PDFium paths. The current endpoints do not invoke the parser.
- **Parser boundary:** The Rust parser remains an external dependency and Texoryn's default PDF extraction provider. Python owns subprocess execution, timeout/cleanup, JSONL validation, and typed result normalization. The adapter requires explicitly configured runtime paths and never downloads or silently discovers a parser or PDFium library.
- **OCR:** Disabled for the initial application workflow. Text-layer and OCR health must remain independent when OCR support is implemented.

## Prerequisites

- Python 3.11 or newer.
- `uv` or Python's built-in `venv` and `pip`.
- For future parser integration only: the external Rust parser release and an explicitly configured compatible PDFium runtime. The local PDFium binary is not verified for production redistribution.

The health/version API and its tests do not require PDFium, Tesseract, network access, a database, or external services.

## Development setup

From `texoryn-app/`:

```bash
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[dev]"
python -m app
```

The service listens on `127.0.0.1:8000` by default. In development, interactive API documentation is at `http://127.0.0.1:8000/docs`.

Alternatively, run the ASGI application with:

```bash
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Run tests and checks with:

```bash
pytest
ruff check .
ruff format --check .
```

## Configuration

Settings are read from process environment variables with the `TEXORYN_` prefix. Defaults are suitable for local development. Paths must be absolute.

| Variable | Default | Description |
|---|---|---|
| `TEXORYN_ENVIRONMENT` | `development` | `development`, `test`, or `production`. |
| `TEXORYN_HOST` | `127.0.0.1` | Bind address. |
| `TEXORYN_PORT` | `8000` | Bind port, 1–65535. |
| `TEXORYN_LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR`, or `CRITICAL`. |
| `TEXORYN_DATA_DIR` | `~/.local/share/texoryn` | Application data root. |
| `TEXORYN_DOCUMENT_STORAGE_DIR` | `<data-dir>/documents` | Reserved document storage location; no upload code uses it yet. |
| `TEXORYN_MAX_UPLOAD_SIZE_BYTES` | `26214400` | Reserved upload limit (25 MiB); no upload endpoint uses it yet. |
| `TEXORYN_PARSER_EXECUTABLE` | unset | Absolute executable path. Optional in development; required in production. |
| `TEXORYN_PDFIUM_DIR` | unset | Explicit absolute PDFium directory. Optional in development; required in production. No path is auto-discovered and an invalid configured directory is rejected. |
| `TEXORYN_PARSER_TIMEOUT_SECONDS` | `1860` | Outer parser subprocess timeout in seconds. |
| `TEXORYN_PARSER_OUTPUT_MAX_BYTES` | `134217728` | Maximum parser JSONL output size (128 MiB default, 512 MiB maximum). |

Development API startup does not need parser paths. To configure the local parser runtime explicitly for future integration, export absolute paths, for example:

```bash
export TEXORYN_PARSER_EXECUTABLE="/absolute/path/to/pdf-text-parser/target/release/texoryn"
export TEXORYN_PDFIUM_DIR="/absolute/path/to/pdf-text-parser/pdfium/lib"
```

These settings do not make the local runtime production-ready. The bundled PDFium currently targets Linux x86-64 and has not been approved for redistribution. Production requires both parser settings, but artifact provenance and deployment packaging remain separate release gates. The configured data directory must be writable; the adapter creates temporary output and an isolated per-invocation cache there.

## API responses

Successful endpoints use the envelope `{"status":"ok","data":...}`. Errors use `{"status":"error","error":{"code":"...","message":"..."}}`. `/health` is a liveness check only; it does not claim that a parser, database, OCR runtime, or other future dependency is healthy. `/version` reports the application package version and configured environment.

## Current limitations

- No upload, persistence, task queue, search, embeddings, LLM/RAG, authorization, or user interface.
- The parser adapter is not yet connected to an HTTP upload or persisted document workflow.
- OCR and Tesseract are not used; the local trained-data bundle lacks French data, and `auto` OCR requires Arabic, French, and English data.
- The adapter enforces a POSIX process-group cleanup boundary; on non-POSIX platforms it can terminate only the direct parser child.
- The Rust integration contract is documented in `docs/integrations/rust-pdf-parser.md`; the parser source is in the separate `../pdf-text-parser/` repository and must not be copied into this repository.
- Project license remains undecided. No license file is included.
