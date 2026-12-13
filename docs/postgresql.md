# PostgreSQL provider

## Status and prerequisites

The PostgreSQL adapter uses the existing SQLAlchemy models, document
transactions, durable processing queue, and API/worker composition roots.
SQLite remains the default. PostgreSQL is selected explicitly and never
silently substituted for SQLite.

All five A10 real-service integration tests passed against PostgreSQL 16.16
in the official `postgres:16` image, using an isolated, temporary test
database. This validates PostgreSQL 16.16 only; other PostgreSQL versions have
not been tested. The test runner receives its URL through
`TEXORYN_A10_TEST_DATABASE_URL`; application runtime configuration uses
`TEXORYN_DATABASE_URL`.

Use an externally managed PostgreSQL instance; Docker Compose deployment is
future work. The `psycopg` 3 driver is included as a project dependency. The
exact minimum PostgreSQL release and tested version range remain unestablished
beyond the tested PostgreSQL 16.16 instance. Native text search must be enabled
in the server build; Texoryn uses PostgreSQL's built-in `simple`
configuration, not an optional extension.

## Configuration

Select the matching database and search providers in schema-version-1 YAML:

```yaml
version: 1

database:
  provider: postgresql

search:
  provider: postgresql_fts
```

Provide the full SQLAlchemy-compatible URL only in the process environment:

```text
TEXORYN_DATABASE_URL=postgresql://user:password@host:5432/database
```

The application normalizes the URL to the psycopg 3 SQLAlchemy driver. The
URL must identify a database; credentials, TLS parameters, and other
connection options remain environment-only. Do not put this URL in YAML,
command-line arguments, logs, health responses, capability responses, or
committed files. API, worker, and Alembic processes must receive the same
connection environment.

Valid combinations are:

| Database | Search | Behavior |
|---|---|---|
| `sqlite` | `sqlite_fts` | Default SQLite file and FTS5 index. |
| `postgresql` | `postgresql_fts` | PostgreSQL relational provider and native full-text search. |

Mismatched or missing PostgreSQL configuration fails before application
resources are created. No fallback occurs. `database.path` and
`TEXORYN_DATABASE_PATH` apply only to SQLite.

The PostgreSQL engine uses SQLAlchemy pooling with pre-ping, bounded
connection establishment, and explicit disposal on API/worker shutdown and
initialization failure.

## Migrations and data

Run Alembic explicitly after selecting the provider and setting
`TEXORYN_DATABASE_URL`:

```bash
alembic upgrade head
alembic downgrade -1
```

SQLite migrations retain their FTS5 virtual table and triggers. PostgreSQL
uses the same Alembic history with dialect-specific constraints and native
search objects. On PostgreSQL, the initial schema migration adds
`document_pages.search_vector`, backfills it from `text_norm`, makes it
non-null, creates a GIN index, and installs a trigger that keeps it current
when page text is inserted or replaced. Downgrade removes the trigger,
function, index, vector column, and application tables in dependency order.

Migrations are not run automatically during startup. PostgreSQL selection
does not copy, transform, or delete an existing SQLite database. SQLite to
PostgreSQL data migration requires a separate export/import procedure with
backup, row-count, checksum, relationship, and lifecycle verification.

## Search behavior

The PostgreSQL search adapter uses:

- `tsvector` generated from normalized page text with PostgreSQL's `simple`
  configuration.
- A GIN index maintained transactionally by a database trigger.
- `websearch_to_tsquery` for safe bound query input.
- `ts_rank_cd` for relevance ordering, with document ID and page number as
  stable tie-breakers.
- `ts_headline` for snippets; returned text is escaped and only fixed `<mark>`
  tags are added.

Only pages belonging to documents in `completed` state are returned. The
existing search result shape, document filter, bounded pagination, page
references, and API endpoint are preserved.

Search is not behaviorally identical to SQLite FTS5:

- PostgreSQL uses its own token parser and `simple` dictionary. The
  configuration lowercases/tokenizes but does not apply French stemming,
  Arabic morphology, or stop-word removal. Results require matching indexed
  token forms; language-aware morphological matching is not provided.
- Phrase parsing, punctuation handling, and token boundaries may differ from
  FTS5's `unicode61` tokenizer.
- `ts_rank_cd` is a higher-is-better PostgreSQL score and is not comparable to
  FTS5 BM25 scores.
- `ts_headline` fragment selection and highlighting differ from FTS5
  `snippet()`.
- Terms, quoted phrases, implicit/explicit AND, and OR are supported.
  PostgreSQL search rejects trailing-asterisk prefix queries with a
  structured unsupported-syntax error; it does not silently ignore the
  operator. NOT and NEAR remain unsupported.
- Real PostgreSQL 16.16 integration tests passed for exact-token searches in
  Arabic (`مرحبا`) and French (`français`). This confirms token matching only;
  stemming, morphology, transliteration, and broader language coverage are
  not supported or validated.

## Queue concurrency

The database remains the source of truth for processing jobs. PostgreSQL
claims queued work with a row lock using `SELECT ... FOR UPDATE SKIP LOCKED`,
then updates the job and document in the same transaction. Stale leases are
recovered under row locks before a new claim is returned. Existing bounded
retry counts, lease semantics, ownership checks, and atomic page/document/job
completion remain in the shared queue service. SQLite retains its conditional
update claim behavior.

## Health and capabilities

Database health performs a bounded `SELECT 1` and verifies the required
application tables without returning connection details. Search health checks
the PostgreSQL text-search configuration, vector column, and GIN index using
read-only statements. Capability discovery reports `postgresql` and
`postgresql_fts` as the active providers and continues to report semantic,
hybrid, and vector search as unsupported.

## Integration testing

Set `TEXORYN_A10_TEST_DATABASE_URL` to an isolated PostgreSQL test database,
then run:

```bash
pytest tests/test_postgresql.py
```

The test fixture creates a uniquely named temporary schema, runs real Alembic
migrations there, and drops only that generated schema on teardown. The test
role therefore needs permission to connect and create/drop schemas. Do not
point this variable at a production database. Tests cover fresh migration and
downgrade/upgrade, schema constraints, transactional replacement rollback,
search/index consistency, Arabic and French exact-token queries, API/worker
composition, concurrent job claims, and stale-lease recovery.

The PostgreSQL suite is skipped when the test URL is unset; a skipped suite is
not PostgreSQL validation. The five integration tests passed against
PostgreSQL 16.16. The project still makes no compatibility claim for other
versions.

## Known limitations

- Only PostgreSQL 16.16 has been integration-tested; compatibility with other
  PostgreSQL versions remains unverified.
- `simple` tokenization does not provide Arabic stemming or French stemming.
- Search ranking and snippets differ from SQLite FTS5; prefix search is
  explicitly unsupported by the PostgreSQL adapter.
- PostgreSQL and SQLite data are not automatically synchronized or migrated.
- Docker Compose deployment, database provisioning, backup automation,
  distributed worker liveness, authentication, and multi-user isolation are
  outside A10.
- The Rust parser remains Texoryn's default PDF extraction provider. OCR
  remains disabled; PNG encoding failure, missing bundled French trained
  data, and `auto` requiring Arabic and French data remain unresolved.
