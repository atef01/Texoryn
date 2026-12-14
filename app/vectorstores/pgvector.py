"""PostgreSQL pgvector storage with one table and HNSW index per generation."""

import re
from collections.abc import Iterable, Sequence

from sqlalchemy import Engine, bindparam, text
from sqlalchemy.exc import SQLAlchemyError

from app.embeddings.contracts import validate_embedding
from app.vectorstores.common import (
    compare_generation_pages,
    generation_table_name,
    pgvector_index_strategy,
    validate_generation,
    validate_page_vectors,
)
from app.vectorstores.contracts import (
    EmbeddingGeneration,
    GenerationVerification,
    PageVector,
    VectorMatch,
    VectorStore,
    VectorStoreCapabilities,
    VectorStoreError,
)

_MINIMUM_EXTENSION_VERSION = (0, 7)
_UUID_HEX = re.compile(r"^[0-9a-f]{32}$")
_FINGERPRINT = re.compile(r"^[0-9a-f]{64}$")


class PgVectorStore(VectorStore):
    """Provision isolated pgvector relations without per-generation Alembic revisions."""

    def __init__(self, engine: Engine) -> None:
        if engine.dialect.name != "postgresql":
            raise VectorStoreError(
                "provider_database_mismatch",
                "pgvector requires the configured PostgreSQL database.",
            )
        self._engine = engine

    @property
    def capabilities(self) -> VectorStoreCapabilities:
        return VectorStoreCapabilities(
            provider="pgvector",
            index_strategy="hnsw_vector_or_halfvec",
            minimum_dimension=1,
            maximum_dimension=4000,
            supports_document_filter=True,
        )

    def check_available(self) -> bool:
        try:
            with self._engine.connect() as connection:
                self._check_extension(connection)
            return True
        except (SQLAlchemyError, VectorStoreError):
            return False

    def ensure_generation(self, generation: EmbeddingGeneration) -> None:
        validate_generation(generation, "pgvector")
        strategy = pgvector_index_strategy(generation.identity.dimension)
        if generation.index_strategy != strategy:
            raise VectorStoreError(
                "index_strategy_mismatch",
                "Generation index strategy does not match its embedding dimension.",
            )
        table_name = generation_table_name(generation)
        quote = self._engine.dialect.identifier_preparer.quote
        table = quote(table_name)
        document_index = quote(f"ix_texoryn_vectors_doc_{generation.id}")
        vector_index = quote(f"ix_texoryn_hnsw_{generation.id}")
        dimension = generation.identity.dimension
        expression, operator_class = _index_expression(dimension, strategy)
        try:
            with self._engine.begin() as connection:
                connection.exec_driver_sql(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (generation.id,),
                )
                self._check_extension(connection)
                exists = connection.execute(
                    text("SELECT to_regclass(:table_name) IS NOT NULL"),
                    {"table_name": table_name},
                ).scalar_one()
                if not exists:
                    connection.exec_driver_sql(
                        f"CREATE TABLE {table} ("
                        "page_id varchar(32) PRIMARY KEY, "
                        "document_id varchar(32) NOT NULL, "
                        "page_number integer NOT NULL CHECK (page_number > 0), "
                        "content_fingerprint varchar(64) NOT NULL, "
                        f"embedding vector({dimension}) NOT NULL, "
                        "FOREIGN KEY (page_id) REFERENCES document_pages(id) ON DELETE CASCADE"
                        ")"
                    )
                else:
                    self._verify_table(connection, table_name, dimension)
                connection.exec_driver_sql(
                    f"CREATE INDEX IF NOT EXISTS {document_index} ON {table} (document_id)"
                )
                connection.exec_driver_sql(
                    f"CREATE INDEX IF NOT EXISTS {vector_index} ON {table} "
                    f"USING hnsw ({expression} {operator_class})"
                )
                self._verify_indexes(connection, table_name, generation.id, strategy)
        except VectorStoreError:
            raise
        except SQLAlchemyError:
            raise VectorStoreError(
                "generation_provision_failed",
                "pgvector generation provisioning failed; retry after resolving the "
                "database error.",
                retryable=True,
            ) from None

    def upsert(
        self,
        generation: EmbeddingGeneration,
        vectors: Sequence[PageVector],
    ) -> None:
        validate_generation(generation, "pgvector")
        records = validate_page_vectors(generation, vectors)
        if not records:
            return
        table = self._quoted_table(generation)
        statement = text(
            f"INSERT INTO {table} "
            "(page_id, document_id, page_number, content_fingerprint, embedding) "
            "VALUES (:page_id, :document_id, :page_number, :fingerprint, "
            "CAST(:vector AS vector)) "
            "ON CONFLICT (page_id) DO UPDATE SET "
            "document_id = EXCLUDED.document_id, page_number = EXCLUDED.page_number, "
            "content_fingerprint = EXCLUDED.content_fingerprint, "
            "embedding = EXCLUDED.embedding"
        )
        parameters = [
            {
                "page_id": item.page_id,
                "document_id": item.document_id,
                "page_number": item.page_number,
                "fingerprint": item.content_fingerprint,
                "vector": _vector_literal(item.vector),
            }
            for item in records
        ]
        try:
            with self._engine.begin() as connection:
                connection.execute(statement, parameters)
        except SQLAlchemyError:
            raise VectorStoreError(
                "vector_upsert_failed",
                "pgvector could not store the embedding batch.",
                retryable=True,
            ) from None

    def search(
        self,
        generation: EmbeddingGeneration,
        vector: Sequence[float],
        *,
        limit: int,
        document_id: str | None = None,
    ) -> tuple[VectorMatch, ...]:
        validate_generation(generation, "pgvector")
        query_vector = validate_embedding(vector, dimension=generation.identity.dimension)
        if type(limit) is not int or not 1 <= limit <= 100:
            raise VectorStoreError("invalid_limit", "Vector retrieval limit must be from 1 to 100.")
        if document_id is not None and not _UUID_HEX.fullmatch(document_id):
            raise VectorStoreError("invalid_document_id", "Document identifier is invalid.")
        table = self._quoted_table(generation)
        strategy = pgvector_index_strategy(generation.identity.dimension)
        dimension = generation.identity.dimension
        query_expression, _ = _index_expression(dimension, strategy)
        where = "WHERE document_id = :document_id" if document_id is not None else ""
        parameters: dict[str, object] = {
            "vector": _vector_literal(query_vector),
            "limit": limit,
        }
        if document_id is not None:
            parameters["document_id"] = document_id
        statement = text(
            f"SELECT document_id, page_id, page_number, content_fingerprint, "
            f"1 - ({query_expression} <=> "
            f"CAST(:vector AS {_query_vector_type(strategy, dimension)})) AS similarity "
            f"FROM {table} {where} "
            f"ORDER BY {query_expression} <=> "
            f"CAST(:vector AS {_query_vector_type(strategy, dimension)}) "
            "LIMIT :limit"
        )
        try:
            with self._engine.connect() as connection:
                rows = connection.execute(statement, parameters)
                return tuple(
                    VectorMatch(
                        document_id=row.document_id,
                        page_id=row.page_id,
                        page_number=row.page_number,
                        content_fingerprint=row.content_fingerprint,
                        similarity=float(row.similarity),
                    )
                    for row in rows
                )
        except SQLAlchemyError:
            raise VectorStoreError(
                "vector_search_failed",
                "pgvector retrieval failed.",
                retryable=True,
            ) from None

    def verify_generation(
        self,
        generation: EmbeddingGeneration,
        expected: Iterable[tuple[str, str]],
    ) -> GenerationVerification:
        validate_generation(generation, "pgvector")
        table = self._quoted_table(generation)
        try:
            with self._engine.connect() as connection:
                rows = connection.execute(text(f"SELECT page_id, content_fingerprint FROM {table}"))
                actual = tuple((row.page_id, row.content_fingerprint) for row in rows)
        except SQLAlchemyError:
            raise VectorStoreError(
                "generation_verification_failed",
                "pgvector generation verification failed.",
                retryable=True,
            ) from None
        return compare_generation_pages(expected, actual)

    def verify_pages(
        self,
        generation: EmbeddingGeneration,
        expected: Iterable[tuple[str, str]],
    ) -> GenerationVerification:
        validate_generation(generation, "pgvector")
        expected_items = tuple(expected)
        if not expected_items:
            return compare_generation_pages((), ())
        identifiers = tuple(page_id for page_id, _ in expected_items)
        table = self._quoted_table(generation)
        statement = text(
            f"SELECT page_id, content_fingerprint FROM {table} WHERE page_id IN :page_ids"
        ).bindparams(bindparam("page_ids", expanding=True))
        try:
            with self._engine.connect() as connection:
                rows = connection.execute(statement, {"page_ids": identifiers})
                actual = tuple((row.page_id, row.content_fingerprint) for row in rows)
        except SQLAlchemyError:
            raise VectorStoreError(
                "generation_verification_failed",
                "pgvector page verification failed.",
                retryable=True,
            ) from None
        return compare_generation_pages(expected_items, actual)

    def delete_pages(self, generation: EmbeddingGeneration, page_ids: Sequence[str]) -> None:
        validate_generation(generation, "pgvector")
        identifiers = _validated_page_ids(page_ids)
        if not identifiers:
            return
        table = self._quoted_table(generation)
        statement = text(f"DELETE FROM {table} WHERE page_id IN :page_ids").bindparams(
            bindparam("page_ids", expanding=True)
        )
        try:
            with self._engine.begin() as connection:
                connection.execute(statement, {"page_ids": identifiers})
        except SQLAlchemyError:
            raise VectorStoreError(
                "vector_delete_failed",
                "pgvector could not delete the requested pages.",
                retryable=True,
            ) from None

    def delete_document(self, generation: EmbeddingGeneration, document_id: str) -> None:
        validate_generation(generation, "pgvector")
        if not _UUID_HEX.fullmatch(document_id):
            raise VectorStoreError("invalid_document_id", "Document identifier is invalid.")
        table = self._quoted_table(generation)
        try:
            with self._engine.begin() as connection:
                connection.execute(
                    text(f"DELETE FROM {table} WHERE document_id = :document_id"),
                    {"document_id": document_id},
                )
        except SQLAlchemyError:
            raise VectorStoreError(
                "vector_delete_failed",
                "pgvector could not delete the requested document.",
                retryable=True,
            ) from None

    def delete_generation(self, generation: EmbeddingGeneration) -> None:
        validate_generation(generation, "pgvector")
        if generation.state == "active":
            raise VectorStoreError(
                "active_generation_protected",
                "The active vector generation cannot be deleted.",
            )
        table = self._quoted_table(generation)
        try:
            with self._engine.begin() as connection:
                connection.exec_driver_sql(f"DROP TABLE IF EXISTS {table}")
        except SQLAlchemyError:
            raise VectorStoreError(
                "generation_delete_failed",
                "pgvector generation cleanup failed; retry after resolving the database error.",
                retryable=True,
            ) from None

    def _quoted_table(self, generation: EmbeddingGeneration) -> str:
        validate_generation(generation, "pgvector")
        return self._engine.dialect.identifier_preparer.quote(generation_table_name(generation))

    def _check_extension(self, connection) -> None:
        version = connection.execute(
            text("SELECT extversion FROM pg_extension WHERE extname = 'vector'")
        ).scalar_one_or_none()
        if version is None:
            raise VectorStoreError(
                "pgvector_extension_missing",
                "The pgvector extension is not installed; run the application migrations "
                "on a PostgreSQL server with pgvector available.",
            )
        match = re.match(r"^(\d+)\.(\d+)", version)
        if match is None or tuple(map(int, match.groups())) < _MINIMUM_EXTENSION_VERSION:
            raise VectorStoreError(
                "pgvector_version_unsupported",
                "pgvector 0.7.0 or newer is required for the configured index strategy.",
            )

    def _verify_table(self, connection, table_name: str, dimension: int) -> None:
        actual_type = connection.execute(
            text(
                "SELECT format_type(attribute.atttypid, attribute.atttypmod) "
                "FROM pg_attribute AS attribute "
                "WHERE attribute.attrelid = to_regclass(:table_name) "
                "AND attribute.attname = 'embedding' AND NOT attribute.attisdropped"
            ),
            {"table_name": table_name},
        ).scalar_one_or_none()
        if actual_type != f"vector({dimension})":
            raise VectorStoreError(
                "generation_schema_mismatch",
                "Existing pgvector generation has an incompatible vector dimension.",
            )

    def _verify_indexes(
        self,
        connection,
        table_name: str,
        generation_id: str,
        strategy: str,
    ) -> None:
        indexes = {
            row.indexname: row.indexdef.lower()
            for row in connection.execute(
                text(
                    "SELECT indexname, indexdef FROM pg_indexes "
                    "WHERE schemaname = current_schema() AND tablename = :table_name"
                ),
                {"table_name": table_name},
            )
        }
        doc_index = f"ix_texoryn_vectors_doc_{generation_id}"
        vector_index = f"ix_texoryn_hnsw_{generation_id}"
        expected_operator = (
            "vector_cosine_ops" if strategy == "hnsw_vector" else "halfvec_cosine_ops"
        )
        if doc_index not in indexes or vector_index not in indexes:
            raise VectorStoreError(
                "generation_index_missing",
                "pgvector generation is missing a required index.",
            )
        if (
            "using hnsw" not in indexes[vector_index]
            or expected_operator not in indexes[vector_index]
        ):
            raise VectorStoreError(
                "generation_index_mismatch",
                "Existing pgvector generation has an incompatible HNSW index.",
            )


def _index_expression(dimension: int, strategy: str) -> tuple[str, str]:
    if strategy == "hnsw_vector":
        return "embedding", "vector_cosine_ops"
    if strategy == "hnsw_halfvec":
        return f"(embedding::halfvec({dimension}))", "halfvec_cosine_ops"
    raise VectorStoreError("invalid_index_strategy", "pgvector index strategy is unsupported.")


def _query_vector_type(strategy: str, dimension: int) -> str:
    if strategy == "hnsw_vector":
        return "vector"
    if strategy == "hnsw_halfvec":
        return f"halfvec({dimension})"
    raise VectorStoreError("invalid_index_strategy", "pgvector index strategy is unsupported.")


def _vector_literal(vector: Sequence[float]) -> str:
    return "[" + ",".join(format(value, ".9g") for value in vector) + "]"


def _validated_page_ids(page_ids: Sequence[str]) -> tuple[str, ...]:
    identifiers = tuple(page_ids)
    if any(
        not isinstance(page_id, str) or not _UUID_HEX.fullmatch(page_id) for page_id in identifiers
    ):
        raise VectorStoreError("invalid_page_id", "Page identifier is invalid.")
    return identifiers
