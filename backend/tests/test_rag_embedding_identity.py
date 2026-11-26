from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import backend.rag.hybrid_service as hybrid
from backend.rag.embedder import EmbeddingResult, SparseVector


class _Embedder:
    model_name = "bge-m3"
    dim = 96
    fallback = False

    def encode(self, texts):
        return EmbeddingResult(
            dense=[[0.5] * self.dim for _ in texts], sparse=[SparseVector() for _ in texts],
            model_name="hash" if self.fallback else self.model_name, dim=self.dim,
        )

    def encode_single(self, text):
        result = self.encode([text])
        return result.dense[0], result.sparse[0]


@pytest.mark.parametrize("backend", ["memory", "postgres"])
@pytest.mark.parametrize("operation", ["ingest", "search"])
def test_runtime_embedding_fallback_cannot_mix_vector_spaces(monkeypatch, backend, operation):
    embedder = _Embedder()
    connection = SimpleNamespace(execute=MagicMock())
    connection.execute.return_value.mappings.return_value.all.return_value = []
    engine = SimpleNamespace(
        begin=MagicMock(side_effect=lambda: nullcontext(connection)),
        connect=MagicMock(side_effect=lambda: nullcontext(connection)),
    )
    monkeypatch.setattr(hybrid, "create_engine", lambda *_args, **_kwargs: engine)
    service = hybrid.HybridRAGService(
        backend=backend, vector_dim=0, rrf_k=60, postgres_dsn="postgresql://unused", embedder=embedder,
    )
    if backend == "postgres":
        monkeypatch.setattr(service._store, "_ensure_schema", lambda: None)
    service.ingest_documents([hybrid.RAGDocument(
        collection="private:user", scope="persistent", source_id="original", content="original research",
    )])
    engine.begin.reset_mock()
    engine.connect.reset_mock()
    embedder.fallback = True

    with pytest.raises(ValueError, match="embedding model mismatch"):
        if operation == "ingest":
            service.ingest_documents([hybrid.RAGDocument(
                collection="private:user", scope="persistent", source_id="new", content="new research",
            )])
        else:
            service.hybrid_search("research", collection="private:user")

    if backend == "memory":
        assert service.count_documents() == 1
        assert service._store._docs[("private:user", "original")]["content"] == "original research"
    else:
        engine.begin.assert_not_called()
        engine.connect.assert_not_called()
