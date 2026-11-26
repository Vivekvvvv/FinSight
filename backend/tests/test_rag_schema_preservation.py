# -*- coding: utf-8 -*-
from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace

import pytest

import backend.rag.hybrid_service as hybrid_service
from backend.rag.embedder import EmbeddingService


class _FakePostgresConnection:
    def __init__(self, existing_dim: int | None) -> None:
        self.existing_dim = existing_dim
        self.documents = ["existing user research"] if existing_dim is not None else []
        self.statements: list[str] = []

    def execute(self, statement):
        sql = " ".join(str(statement).split())
        self.statements.append(sql)
        if sql.startswith("DROP TABLE"):
            self.documents.clear()
        row = (self.existing_dim,) if self.existing_dim is not None else None
        return SimpleNamespace(scalar=lambda: True, fetchone=lambda: row)


class _FakePostgresEngine:
    def __init__(self, connection: _FakePostgresConnection) -> None:
        self.connection = connection

    @contextmanager
    def begin(self):
        documents = list(self.connection.documents)
        try:
            yield self.connection
        except BaseException:
            self.connection.documents[:] = documents
            raise


def _service(monkeypatch, connection, configured_dim):
    monkeypatch.setattr(
        hybrid_service,
        "create_engine",
        lambda *_args, **_kwargs: _FakePostgresEngine(connection),
    )
    return hybrid_service.HybridRAGService(
        backend="postgres",
        vector_dim=configured_dim,
        rrf_k=60,
        postgres_dsn="postgresql://unused",
        embedder=EmbeddingService(force_backend="hash"),
    )


@pytest.mark.parametrize("existing_dim, configured_dim", [(1024, 96), (96, 1024)])
def test_dimension_change_preserves_documents_and_rejects_ingestion(
    monkeypatch, existing_dim, configured_dim
):
    connection = _FakePostgresConnection(existing_dim)
    service = _service(monkeypatch, connection, configured_dim)

    with pytest.raises(ValueError, match="vector dimension mismatch") as caught:
        service.ingest_documents([])

    assert f"existing={existing_dim}" in str(caught.value)
    assert f"configured={configured_dim}" in str(caught.value)
    assert connection.documents == ["existing user research"]
    assert not service._store._schema_ready
    assert not any(
        sql.startswith(("DROP", "CREATE TABLE", "ALTER", "INSERT", "DELETE"))
        for sql in connection.statements
    )

    # 恢复匹配的配置后可以重试初始化，原资料仍然保留。
    recovered = _service(monkeypatch, connection, existing_dim)
    assert recovered.ingest_documents([]) == {"indexed": 0, "skipped": 0}
    assert recovered._store._schema_ready
    assert connection.documents == ["existing user research"]


@pytest.mark.parametrize("existing_dim", [None, 96])
def test_schema_initialization_accepts_new_or_matching_tables(monkeypatch, existing_dim):
    connection = _FakePostgresConnection(existing_dim)
    original_documents = list(connection.documents)
    service = _service(monkeypatch, connection, 96)

    assert service.ingest_documents([]) == {"indexed": 0, "skipped": 0}

    assert service._store._schema_ready
    assert connection.documents == original_documents
    assert any(sql.startswith("CREATE TABLE IF NOT EXISTS") for sql in connection.statements)
    assert not any(sql.startswith("DROP") for sql in connection.statements)

    statement_count = len(connection.statements)
    service.ingest_documents([])
    assert len(connection.statements) == statement_count
