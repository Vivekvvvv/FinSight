# -*- coding: utf-8 -*-
"""
tests/test_notes_rag.py
单元测试：研究笔记 RAG 向量化与语义搜索
"""
import json
import math
import sqlite3
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest


# ── _cosine 测试 ──────────────────────────────────────────────────────────────

def test_cosine_identical_vectors():
    from backend.services.notes_rag import _cosine
    v = [1.0, 2.0, 3.0]
    assert abs(_cosine(v, v) - 1.0) < 1e-9


def test_cosine_orthogonal_vectors():
    from backend.services.notes_rag import _cosine
    a = [1.0, 0.0, 0.0]
    b = [0.0, 1.0, 0.0]
    assert abs(_cosine(a, b)) < 1e-9


def test_cosine_zero_vector_returns_zero():
    from backend.services.notes_rag import _cosine
    assert _cosine([0.0, 0.0], [1.0, 2.0]) == 0.0


def test_cosine_mismatched_dimensions_return_zero():
    from backend.services.notes_rag import _cosine

    assert _cosine([1.0], [1.0, 2.0]) == 0.0
    assert _cosine([], []) == 0.0


def test_cosine_opposite_vectors():
    from backend.services.notes_rag import _cosine
    v = [1.0, 2.0]
    neg = [-1.0, -2.0]
    assert abs(_cosine(v, neg) - (-1.0)) < 1e-9


def test_notes_embedding_uses_real_embedding_service(monkeypatch):
    from backend.rag.embedder import EmbeddingService
    from backend.services import notes_rag

    service = EmbeddingService(force_backend="hash")
    monkeypatch.setattr(notes_rag, "_get_embedder", lambda: service)

    embedding = notes_rag._embed("AAPL revenue growth")

    assert embedding is not None
    model_name, vector = embedding
    assert model_name == "hash"
    assert len(vector) == service.dim
    assert all(math.isfinite(value) for value in vector)
    assert any(value != 0 for value in vector)


def test_real_embedding_roundtrip_preserves_note_search_isolation(tmp_path, monkeypatch):
    from backend.rag.embedder import EmbeddingService
    from backend.services import notes_rag, research_notes

    db_path = tmp_path / "notes.db"
    monkeypatch.setattr(notes_rag, "_DB_PATH", db_path)
    monkeypatch.setattr(research_notes, "_DB_PATH", db_path)
    monkeypatch.setattr(notes_rag, "_table_ready", False)
    service = EmbeddingService(force_backend="hash")
    monkeypatch.setattr(notes_rag, "_get_embedder", lambda: service)
    expected = research_notes.create_note("session", "user", "AAPL revenue growth")
    research_notes.create_note("session", "other-user", "AAPL revenue growth")
    research_notes.create_note("other-session", "user", "AAPL revenue growth")
    deleted = research_notes.create_note("session", "user", "AAPL revenue growth")
    assert research_notes.delete_note(deleted)

    hits = notes_rag.semantic_search_notes("session", "user", "AAPL revenue growth")

    assert notes_rag.notes_semantic_search_available("AAPL revenue growth")
    assert [note["note_id"] for note in hits] == [expected]
    assert hits[0]["similarity"] == pytest.approx(1.0)
    with notes_rag._conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM notes_vectors").fetchone()[0] == 4


@pytest.mark.parametrize("stored_space", ["other_model", "other_dimension", "legacy"])
def test_notes_do_not_rank_incompatible_embeddings_and_can_rebuild(tmp_path, monkeypatch, stored_space):
    from backend.rag.embedder import EmbeddingResult
    from backend.services import notes_rag, research_notes

    db_path = tmp_path / "notes.db"
    monkeypatch.setattr(notes_rag, "_DB_PATH", db_path)
    monkeypatch.setattr(research_notes, "_DB_PATH", db_path)
    monkeypatch.setattr(notes_rag, "_table_ready", False)
    configuration = ["bge-m3", [1.0, 0.0]]
    if stored_space == "other_dimension":
        configuration[:] = ["hash", [1.0, 0.0, 0.0]]

    embedder = SimpleNamespace(
        encode=lambda _texts: EmbeddingResult(
            dense=[configuration[1]], sparse=[], model_name=configuration[0], dim=len(configuration[1]),
        ),
    )
    monkeypatch.setattr(notes_rag, "_get_embedder", lambda: embedder)
    if stored_space == "legacy":
        with sqlite3.connect(db_path) as conn:
            conn.execute("CREATE TABLE notes_vectors (note_id TEXT PRIMARY KEY, vector_json TEXT NOT NULL, updated_at TEXT NOT NULL)")
        with monkeypatch.context() as scope:
            scope.setattr(notes_rag, "vectorize_note", lambda *_args: True)
            note_id = research_notes.create_note("session", "user", "revenue growth")
        with notes_rag._conn() as conn:
            conn.execute("INSERT INTO notes_vectors VALUES (?, ?, ?)", (note_id, "[1.0, 0.0]", "2025-01-01"))
    else:
        note_id = research_notes.create_note("session", "user", "revenue growth")
    configuration[:] = ["hash", [1.0, 0.0]]
    embedder.model_name, embedder.dim = "hash", 2

    hits, mode = notes_rag.search_notes_with_mode("session", "user", "revenue")
    assert mode == "keyword"
    assert [note["note_id"] for note in hits] == [note_id]
    assert "similarity" not in hits[0]
    assert notes_rag.vectorize_all_notes("session", "user") == {"vectorized": 1, "failed": 0, "total": 1}
    hits, mode = notes_rag.search_notes_with_mode("session", "user", "revenue")
    assert mode == "semantic"
    assert hits[0]["note_id"] == note_id
    assert hits[0]["similarity"] == pytest.approx(1.0)
    assert notes_rag.vectorize_all_notes("session", "user")["total"] == 0


def test_failed_note_reindex_hides_stale_vector_and_allows_rebuilding(tmp_path, monkeypatch):
    from backend.rag.embedder import EmbeddingResult
    from backend.services import notes_rag, research_notes

    db = tmp_path / "notes.db"
    monkeypatch.setattr(notes_rag, "_DB_PATH", db)
    monkeypatch.setattr(research_notes, "_DB_PATH", db)
    monkeypatch.setattr(notes_rag, "_table_ready", False)
    unavailable = False

    def encode(texts):
        vectors = [] if unavailable and texts[0] == "new title" else [[1.0, 0.0]]
        return EmbeddingResult(vectors, [], model_name="hash", dim=2)

    monkeypatch.setattr(notes_rag, "_get_embedder", lambda: SimpleNamespace(
        encode=encode, model_name="hash", dim=2,
    ))
    note_id = research_notes.create_note("session", "user", "old title")
    unavailable = True
    assert research_notes.update_note(note_id, title="new title")
    assert notes_rag.search_notes_with_mode("session", "user", "old title") == ([], "keyword")
    assert notes_rag.vectorize_all_notes("session", "user") == {"vectorized": 0, "failed": 1, "total": 1}
    assert research_notes.get_note(note_id)["title"] == "new title"
    assert notes_rag.vectorize_note(note_id, "old title", "") is False

    unavailable = False
    assert notes_rag.vectorize_all_notes("session", "user") == {"vectorized": 1, "failed": 0, "total": 1}
    results, mode = notes_rag.search_notes_with_mode("session", "user", "new title")
    assert mode == "semantic"
    assert [note["note_id"] for note in results] == [note_id]


# ── vectorize_note 测试 ────────────────────────────────────────────────────────

def test_vectorize_note_returns_false_when_embedder_unavailable():
    """EmbeddingService 不可用时应静默返回 False，不抛异常"""
    with patch("backend.services.notes_rag._embed", return_value=None):
        from backend.services.notes_rag import vectorize_note
        result = vectorize_note("note_001", "标题", "内容")
    assert result is False


def test_vectorize_note_returns_true_when_embedder_available(tmp_path):
    """EmbeddingService 可用时应写入 SQLite 并返回 True"""
    import backend.services.notes_rag as rag_module
    from backend.services import research_notes
    fake_vec = ("hash", [0.1, 0.2, 0.3])

    db_path = tmp_path / "test_notes.db"
    with patch.object(research_notes, "_DB_PATH", db_path), \
         patch.object(rag_module, "_DB_PATH", db_path), \
         patch.object(rag_module, "_table_ready", False), \
         patch("backend.services.notes_rag._embed", return_value=fake_vec):
        note_id = research_notes.create_note("session", "user", "测试标题", "测试内容")
        result = rag_module.vectorize_note(note_id, "测试标题", "测试内容")

    assert result is True


def test_vectorize_note_write_error_log_is_redacted(monkeypatch, caplog):
    import backend.services.notes_rag as rag_module

    secret = "PRIVATE postgres://notes:secret@db/vector"

    def _fail_conn():
        raise RuntimeError(secret)

    monkeypatch.setattr(rag_module, "_init", lambda: None)
    monkeypatch.setattr(rag_module, "_embed", lambda _text: ("hash", [0.1]))
    monkeypatch.setattr(rag_module, "_conn", _fail_conn)

    assert rag_module.vectorize_note("note-private", "title", "content") is False
    assert secret not in caplog.text
    assert "RuntimeError" in caplog.text


def test_notes_embedding_error_log_is_redacted(monkeypatch, caplog):
    import backend.services.notes_rag as rag_module

    secret = "PRIVATE postgres://notes:secret@db/embed"

    class _FailingEmbedder:
        def encode(self, _texts):
            raise RuntimeError(secret)

    caplog.set_level("DEBUG")
    monkeypatch.setattr(rag_module, "_get_embedder", lambda: _FailingEmbedder())

    assert rag_module._embed("private note") is None
    assert secret not in caplog.text
    assert "RuntimeError" in caplog.text


# ── semantic_search_notes fallback 测试 ──────────────────────────────────────

@pytest.mark.parametrize("vector", [[float("nan")], [float("inf")], ["bad"]])
def test_embed_rejects_invalid_vectors(monkeypatch, vector):
    import backend.services.notes_rag as rag_module

    embedder = MagicMock()
    embedder.encode.return_value.dense = [vector]
    monkeypatch.setattr(rag_module, "_get_embedder", lambda: embedder)

    assert rag_module._embed("text") is None


def test_embed_rejects_boolean_vector_components(monkeypatch):
    import backend.services.notes_rag as rag_module

    embedder = MagicMock()
    embedder.encode.return_value.dense = [[True, 0.1]]
    monkeypatch.setattr(rag_module, "_get_embedder", lambda: embedder)

    assert rag_module._embed("text") is None


def test_semantic_search_falls_back_to_keyword_when_no_embedder():
    """embed 返回 None 时应调用关键词搜索作为降级"""
    keyword_results = [{"note_id": "1", "title": "关键词命中"}]

    with patch("backend.services.notes_rag._embed", return_value=None), \
         patch("backend.services.research_notes.search_notes", return_value=keyword_results) as mock_kw:
        from backend.services.notes_rag import semantic_search_notes
        result = semantic_search_notes("sid", "uid", "关键词查询", limit=5)

    assert result == keyword_results


def test_search_availability_mirrors_the_same_predicate_as_search(monkeypatch):
    """notes_semantic_search_available 必须和 semantic_search_notes 同口径：
    它说可用就必须真的走向量检索，说不可用就必须真的落到关键词检索，
    否则 API 层透出的 search_mode 会撒谎（finsight-silent-success-forbidden）。
    """
    import backend.services.notes_rag as rag_module

    monkeypatch.setattr(rag_module, "_init", lambda: None)
    monkeypatch.setattr(rag_module, "_vector_search", lambda *_a, **_k: [{"note_id": "vec"}])
    monkeypatch.setattr(
        "backend.services.research_notes.search_notes",
        lambda **_kwargs: [{"note_id": "kw"}],
    )

    monkeypatch.setattr(rag_module, "_embed", lambda _text: ("hash", [0.5, 0.5]))
    assert rag_module.notes_semantic_search_available("query") is True
    assert rag_module.semantic_search_notes("sid", "uid", "query") == [{"note_id": "vec"}]

    monkeypatch.setattr(rag_module, "_embed", lambda _text: None)
    assert rag_module.notes_semantic_search_available("query") is False
    assert rag_module.semantic_search_notes("sid", "uid", "query") == [{"note_id": "kw"}]


def test_vector_search_sanitizes_corrupt_vector_and_tags(monkeypatch, caplog):
    import backend.services.notes_rag as rag_module

    row = (
        "note-1",
        "[NaN]",
        "title",
        "content",
        "AAPL",
        "{bad-json",
        "2026-01-01",
        "2026-01-01",
    )
    connection = MagicMock()
    connection.execute.return_value.fetchall.return_value = [row]
    context = MagicMock()
    context.__enter__.return_value = connection
    context.__exit__.return_value = False
    monkeypatch.setattr(rag_module, "_conn", lambda: context)

    result = rag_module._vector_search("sid", "uid", [1.0], 10, "hash")

    assert result[0]["similarity"] == 0.0
    assert result[0]["tags"] == []
    assert "invalid stored note vector" in caplog.text
    assert "invalid stored note tags" in caplog.text


def test_vector_search_rejects_non_finite_tags(monkeypatch, caplog):
    import backend.services.notes_rag as rag_module

    row = (
        "note-1",
        "[1.0]",
        "title",
        "content",
        "AAPL",
        "[NaN]",
        "2026-01-01",
        "2026-01-01",
    )
    connection = MagicMock()
    connection.execute.return_value.fetchall.return_value = [row]
    context = MagicMock()
    context.__enter__.return_value = connection
    context.__exit__.return_value = False
    monkeypatch.setattr(rag_module, "_conn", lambda: context)

    result = rag_module._vector_search("sid", "uid", [1.0], 10, "hash")

    assert result[0]["tags"] == []
    assert "invalid stored note tags" in caplog.text


# ── vectorize_all_notes 测试 ──────────────────────────────────────────────────

def test_vectorize_all_notes_returns_stats_dict():
    """返回值必须包含 vectorized/failed/total 三个键"""
    with patch("backend.services.notes_rag._embed", return_value=None):
        # 没有可向量化的笔记时，返回全 0
        import backend.services.notes_rag as rag_module
        with patch.object(rag_module, "_conn") as mock_conn:
            mock_cursor = MagicMock()
            mock_cursor.fetchall.return_value = []
            mock_conn.return_value.__enter__ = MagicMock(return_value=mock_cursor)
            mock_conn.return_value.__exit__ = MagicMock(return_value=False)
            mock_cursor.execute.return_value = mock_cursor

            result = rag_module.vectorize_all_notes("sid", "uid")

    assert "vectorized" in result
    assert "failed" in result
    assert "total" in result
