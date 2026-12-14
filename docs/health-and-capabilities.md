# Health and capability discovery

Texoryn separates process liveness, API readiness, dependency status, and
implemented features. A configured provider is not necessarily healthy, and a
healthy dependency does not make an unimplemented feature supported.

## Endpoints

| Endpoint | Purpose | Status behavior |
|---|---|---|
| `GET /health` | Process liveness only; preserves the existing response contract. | `200` while the API can respond. No dependency probes. |
| `GET /health/ready` | Whether the API can perform basic operations. | `200` when required checks pass; `503` otherwise. |
| `GET /health/dependencies` | Sanitized status for configured local providers and extraction modes. | `200` with per-component states, including failures. |
| `GET /api/v1/capabilities` | Versioned read-only feature and provider discovery. | `200` with deterministic schema version 1. |

Liveness remains:

```json
{
  "status": "ok",
  "data": {"service": "texoryn", "environment": "development"}
}
```

Readiness checks connectivity to the configured relational database and the
presence of the application tables needed by API operations, plus local
storage accessibility. It does not require the parser, the selected full-text
search index, OpenAI, or a worker process to serve basic API requests. A
missing/unmigrated schema makes readiness fail. The response contains statuses
only for `database` and `storage`; it does not expose exception details.

```json
{
  "status": "not_ready",
  "data": {
    "ready": false,
    "dependencies": {
      "database": {
        "provider": "sqlite",
        "configured": true,
        "status": "unhealthy",
        "message": "Dependency is unavailable."
      },
      "storage": {
        "provider": "local",
        "configured": true,
        "status": "healthy",
        "message": "Dependency is available."
      }
    }
  }
}
```

## Dependency checks

Every dependency entry uses `provider`, `configured`, `status`, and a sanitized
`message`. Status values are `healthy`, `unhealthy`, `not_configured`, and
`not_applicable`. The detailed endpoint reports:

- **Database (`sqlite` or `postgresql`):** executes `SELECT 1` and checks for
  required application tables using that database's metadata. It makes no
  writes and reports no connection details.
- **Storage (`local`):** checks the configured directory or, if it does not
  yet exist, whether its nearest existing parent is an accessible directory
  from which it can be created. It does not create files, change permissions,
  or return the path.
- **Parser (`rust`):** verifies that the configured executable is a file and
  executable and that the configured PDFium directory contains the expected
  shared library. It does not start a subprocess or parse a document. This
  verifies local asset presence, not successful loading or parser correctness.
- **Search (`sqlite_fts`):** runs a parameterized FTS5 `MATCH` query that
  returns at most one row ID. **Search (`postgresql_fts`):** checks the native
  text-search configuration, vector column, and GIN index with read-only
  queries. Neither probe returns document content or modifies an index.
- **Jobs (`database`):** queries the processing-job table with `LIMIT 0`. This
  confirms queue-schema availability only; it does not establish that a worker
  process is running.
- **LLM (`openai`):** reports whether OpenAI is selected and a non-empty
  environment credential is configured. If configured, status is
  `not_applicable`: Texoryn deliberately makes no HTTP request, so remote
  reachability is unknown. If not selected or missing credentials, status is
  `not_configured`. API readiness is unaffected.
- **Text layer:** reported independently and follows the Rust executable and
  PDFium local-asset check. Normal processing remains configured to use
  `--ocr never`.
- **OCR:** `not_applicable` because the application does not enable OCR. The
  parser's OCR-related protocol fields do not make OCR a Texoryn capability.
  Known blockers remain PNG encoding failure, missing bundled French
  `fra.traineddata`, and `auto` requiring Arabic, French, and English trained
  data. OCR health is not inferred from text-layer health.
- **Semantic search/index:** semantic provider state is reported separately
  from lexical search. When disabled, it is `not_configured`; when enabled,
  the endpoint reports configured embedding identity, whether the embedding
  provider and vector store are locally available, whether an active verified
  generation is ready, and counts of pending/failed indexing and cleanup
  jobs. Checks are bounded and do not download models or generate embeddings.
  An unavailable semantic provider does not change lexical readiness.

Probes are bounded and run off the event loop. Failures produce sanitized
statuses rather than process crashes. The detailed endpoint intentionally
returns `200` even when a component is unhealthy so clients can inspect all
reported components; use `/health/ready` for the serving decision.

## Capability response

The response is wrapped in Texoryn's `status`/`data` API envelope. Version 1
contains a fixed typed set of feature names and the currently selected
provider identifiers:

```json
{
  "status": "ok",
  "data": {
    "version": 1,
    "capabilities": {
      "document_upload": {"supported": true, "configured": true, "available": true},
      "document_listing_and_retrieval": {"supported": true, "configured": true, "available": true},
      "document_deletion": {"supported": true, "configured": true, "available": true},
      "pdf_text_extraction": {"supported": true, "configured": false, "available": false},
      "background_document_processing": {"supported": true, "configured": false, "available": false},
      "full_text_search": {"supported": true, "configured": true, "available": true},
      "cited_rag_answers": {"supported": true, "configured": false, "available": false},
      "ocr": {"supported": false, "configured": false, "available": false},
      "semantic_search": {"supported": true, "configured": false, "available": false},
      "hybrid_search": {"supported": false, "configured": false, "available": false},
      "document_collections": {"supported": false, "configured": false, "available": false},
      "multi_user_authentication": {"supported": false, "configured": false, "available": false}
    },
    "providers": {
      "database": {"provider": "sqlite", "configured": true},
      "storage": {"provider": "local", "configured": true},
      "parser": {"provider": "rust", "configured": false},
      "search": {"provider": "sqlite_fts", "configured": true},
      "jobs": {"provider": "database", "configured": true},
      "llm": {"provider": null, "configured": false},
      "embedding": {"provider": null, "configured": false},
      "vector_store": {"provider": null, "configured": false}
    }
  }
}
```

The example assumes SQLite and that parser paths/OpenAI are not configured.
For PostgreSQL, the corresponding provider entries are `postgresql` and
`postgresql_fts`. When semantic search is configured, `embedding` and
`vector_store` identify the selected providers. Actual provider IDs are read
from validated runtime settings, not selected by this endpoint.

Each capability has three independent meanings:

- **`supported`**: the feature is implemented in this application.
- **`configured`**: the active provider and required local settings are
  selected. For text extraction and processing this includes parser and
  PDFium paths; for cited answers it includes explicit OpenAI selection and a
  non-empty API key.
- **`available`**: the local checks needed for the feature pass. This is not a
  claim that an external OpenAI service is reachable or that a worker process
  is running. OpenAI availability is based only on local configuration and
  database/search health.

Document upload/deletion require database and storage health. Listing and
retrieval require the database. Text extraction requires the parser assets.
Background processing requires database, storage, parser, and queue health;
it does not indicate whether a worker is alive. Full-text search requires the
database and selected search provider (SQLite FTS5 or PostgreSQL native
full-text search). Cited answers require database/search health and local
OpenAI configuration. Semantic search is supported but optional: it is
configured only when enabled and available only when an active generation is
verified, indexing/cleanup has no pending or failed work, and configured
providers are available. Semantic readiness is independent of lexical
readiness. Hybrid search, OCR, collections, and multi-user authentication
remain unsupported and are false in all three fields.

## Security and limitations

Responses contain no secrets, environment values, absolute paths, document
metadata, SQL details, or exception text. Probes make no mutations; a selected
PostgreSQL provider is contacted only for its configured database checks. LLM
health cannot establish remote availability without contacting OpenAI; parser
file checks cannot establish runtime ABI compatibility. The database-backed
queue exposes no worker registry, so worker liveness remains outside this
milestone. The Rust parser stays the default PDF extraction provider; OCR
recovery was not added. Semantic checks avoid external inference requests and
model downloads; OpenAI/Ollama/Qdrant/pgvector reachability reflects only the
bounded local checks performed, not retrieval quality. The default BAAI/bge-m3
Arabic/French/English evaluation passed for three same-language Paris-page
queries using revision `5617a9f61b028005a4858fdac845db406aefb181`; each query
ranked its corresponding page first. This limited result does not establish
cross-language retrieval quality or broad multilingual performance.
