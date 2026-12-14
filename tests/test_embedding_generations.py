"""Generation lifecycle tests for stage, activation, rollback, and pruning guards."""

from collections.abc import Iterable
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select

from app.core.config import Settings
from app.embeddings.contracts import EmbeddingIdentity
from app.embeddings.generations import GenerationManager, GenerationOperationError
from app.infrastructure.database import create_database_engine, create_session_factory
from app.storage.models import EmbeddingGenerationRow, SemanticIndexState
from app.vectorstores.common import compare_generation_pages
from app.vectorstores.contracts import (
    EmbeddingGeneration,
    GenerationVerification,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class _Embedding:
    def __init__(self, identity: EmbeddingIdentity) -> None:
        self.identity = identity
        self.max_batch_size = 8

    def check_available(self) -> bool:
        return True


class _VectorStore:
    def __init__(self) -> None:
        self.generations: set[str] = set()
        self.on_verify = None

    def ensure_generation(self, generation: EmbeddingGeneration) -> None:
        self.generations.add(generation.id)

    def verify_generation(
        self,
        generation: EmbeddingGeneration,
        expected: Iterable[tuple[str, str]],
    ) -> GenerationVerification:
        assert generation.id in self.generations
        if self.on_verify is not None:
            self.on_verify()
        return compare_generation_pages(expected, ())

    def delete_generation(self, generation: EmbeddingGeneration) -> None:
        self.generations.discard(generation.id)


class _Providers:
    def __init__(self) -> None:
        self.store = _VectorStore()
        self.identities: list[EmbeddingIdentity] = []

    def embedding(self, identity: EmbeddingIdentity) -> _Embedding:
        self.identities.append(identity)
        return _Embedding(identity)

    def vector_store(self, generation: EmbeddingGeneration) -> _VectorStore:
        del generation
        return self.store


@pytest.fixture
def database(tmp_path: Path):
    database_path = tmp_path / "generations.sqlite3"
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    config.attributes["database_path"] = database_path
    command.upgrade(config, "head")
    engine = create_database_engine(database_path)
    yield create_session_factory(engine)
    engine.dispose()


def _settings(tmp_path: Path, model: str) -> Settings:
    return Settings(
        environment="test",
        data_dir=tmp_path / "data",
        database_path=tmp_path / "generations.sqlite3",
        document_storage_dir=tmp_path / "documents",
        semantic_enabled=True,
        embedding_model=model,
        embedding_dimension=2,
        vector_store_provider="qdrant",
    )


def test_staging_activates_verified_empty_generation_and_preserves_rollback(
    database,
    tmp_path: Path,
) -> None:
    providers = _Providers()
    manager = GenerationManager(_settings(tmp_path, "model-a"), database, providers)

    first = manager.stage()
    second = GenerationManager(
        _settings(tmp_path, "model-b"),
        database,
        providers,
    ).stage()

    with database() as session:
        state = session.get(SemanticIndexState, 1)
        generations = tuple(
            session.scalars(
                select(EmbeddingGenerationRow).order_by(EmbeddingGenerationRow.created_at)
            )
        )
    assert state is not None
    assert state.active_generation_id == second
    assert state.rollback_generation_id == first
    states = {row.id: row.state for row in generations}
    assert states[first] == "retained"
    assert states[second] == "active"
    assert all(providers.store.generations)

    with pytest.raises(GenerationOperationError, match="cannot be pruned"):
        manager.prune(first)

    verification = manager.rollback()
    assert verification.complete
    with database() as session:
        state = session.get(SemanticIndexState, 1)
    assert state is not None
    assert state.active_generation_id == first
    assert state.rollback_generation_id == second


def test_activation_is_blocked_when_page_epoch_changes_during_external_verification(
    database,
    tmp_path: Path,
) -> None:
    providers = _Providers()

    def concurrent_page_change() -> None:
        with database.begin() as session:
            state = session.get(SemanticIndexState, 1)
            assert state is not None
            state.page_epoch += 1

    providers.store.on_verify = concurrent_page_change
    manager = GenerationManager(_settings(tmp_path, "model-a"), database, providers)
    generation_id = manager.stage()

    with database() as session:
        state = session.get(SemanticIndexState, 1)
    assert state is not None and state.active_generation_id is None

    providers.store.on_verify = None
    verification = manager.activate_if_ready(generation_id)
    assert verification.complete
    with database() as session:
        state = session.get(SemanticIndexState, 1)
    assert state is not None and state.active_generation_id == generation_id
