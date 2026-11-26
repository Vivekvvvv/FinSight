# -*- coding: utf-8 -*-
"""
研究笔记 RAG 向量化与语义搜索

使用现有 EmbeddingService，将笔记内容向量化存入 SQLite，
支持余弦相似度语义检索。EmbeddingService 不可用时降级为关键词搜索。
"""
from __future__ import annotations

import contextlib
import json
import logging
import math
import sqlite3
import threading
from pathlib import Path
from typing import Any, Iterator

from backend.utils.strict_json import json_loads_strict

logger = logging.getLogger(__name__)

# 必须与 research_notes.py 的 _DB_PATH 指向同一个文件：
# _vector_search / vectorize_all_notes 会跨 notes_vectors 与 research_notes 两表 JOIN。
_DB_PATH = Path("./data/research_notes.db")
_lock = threading.RLock()


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"invalid JSON constant: {value}")


@contextlib.contextmanager
def _conn() -> Iterator[sqlite3.Connection]:
    # 裸 Connection 作 with ctxmanager 只提交不关闭，句柄泄漏到外层函数结束
    # （Windows 上还会挡住 os.replace）。保持 with-conn 语义后关闭。
    _DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(str(_DB_PATH), timeout=30, isolation_level=None)
    try:
        c.execute("PRAGMA journal_mode=WAL")
        yield c
        c.commit()
    except BaseException:
        c.rollback()
        raise
    finally:
        c.close()


def _ensure_table() -> None:
    from backend.services.research_notes import _ensure_tables

    with _lock, _conn() as c:
        _ensure_tables(c)
        c.execute("BEGIN IMMEDIATE")
        c.execute("""
            CREATE TABLE IF NOT EXISTS notes_vectors (
                note_id   TEXT PRIMARY KEY,
                vector_json TEXT NOT NULL,
                updated_at  TEXT NOT NULL,
                model_name TEXT,
                vector_dim INTEGER
            )
        """)
        columns = {row[1] for row in c.execute("PRAGMA table_info(notes_vectors)")}
        if "model_name" not in columns:
            c.execute("ALTER TABLE notes_vectors ADD COLUMN model_name TEXT")
        if "vector_dim" not in columns:
            c.execute("ALTER TABLE notes_vectors ADD COLUMN vector_dim INTEGER")


_table_ready = False

def _init() -> None:
    global _table_ready
    if not _table_ready:
        _ensure_table()
        _table_ready = True


# ── 嵌入工具 ──────────────────────────────────────────────────────────────────

def _get_embedder():
    try:
        from backend.rag.embedder import get_embedding_service
        return get_embedding_service()
    except Exception as exc:
        logger.debug('embedding service unavailable')
        return None


def _embed(text: str) -> tuple[str, list[float]] | None:
    embedder = _get_embedder()
    if not embedder:
        return None
    try:
        result = embedder.encode([text])
        vecs = result.dense
        if vecs and vecs[0]:
            if any(isinstance(value, bool) for value in vecs[0]):
                return None
            vector = [float(value) for value in vecs[0]]
            if not all(math.isfinite(value) for value in vector):
                logger.warning("embedding service returned a non-finite vector")
                return None
            if isinstance(result.model_name, str) and result.model_name and result.dim == len(vector):
                return result.model_name, vector
    except Exception as e:
        logger.debug("embed failed: %s", type(e).__name__)
    return None


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


# ── 公共接口 ──────────────────────────────────────────────────────────────────

def vectorize_note(
    note_id: str, title: str, content: str, *, expected_space: tuple[str, int] | None = None,
) -> bool:
    """生成笔记向量并存储，失败时静默返回 False"""
    _init()
    text = f"{title}\n{content}".strip()
    embedding = _embed(text)
    if embedding is None:
        return False
    model_name, vec = embedding
    if expected_space is not None and (model_name, len(vec)) != expected_space:
        return False
    try:
        with _lock, _conn() as c:
            cursor = c.execute(
                """INSERT INTO notes_vectors (note_id, vector_json, updated_at, model_name, vector_dim)
                   SELECT note_id, ?, updated_at, ?, ?
                   FROM research_notes
                   WHERE note_id = ? AND deleted = 0 AND title = ? AND COALESCE(content, '') = ?
                   ON CONFLICT (note_id) DO UPDATE SET
                       vector_json = excluded.vector_json, updated_at = excluded.updated_at,
                       model_name = excluded.model_name, vector_dim = excluded.vector_dim""",
                (json.dumps(vec), model_name, len(vec), note_id, title, content),
            )
            return cursor.rowcount == 1
    except Exception as e:
        logger.warning("vectorize_note failed: %s", type(e).__name__)
        return False


def notes_semantic_search_available(query: str) -> bool:
    """独立探测能否生成查询向量，不查库。"""
    return _embed(query) is not None


def semantic_search_notes(
    session_id: str,
    user_id: str,
    query: str,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """语义搜索笔记，向量不可用时降级为关键词搜索。"""
    results, _ = search_notes_with_mode(session_id, user_id, query, limit)
    return results


def search_notes_with_mode(
    session_id: str,
    user_id: str,
    query: str,
    limit: int = 10,
) -> tuple[list[dict[str, Any]], str]:
    """返回笔记及本次请求实际使用的检索模式。"""
    _init()
    embedding = _embed(query)
    if embedding is not None:
        model_name, q_vec = embedding
        hits = _vector_search(session_id, user_id, q_vec, limit, model_name)
        if hits:
            return hits, "semantic"

    from backend.services.research_notes import search_notes
    return search_notes(session_id=session_id, user_id=user_id, query=query, limit=limit), "keyword"


def _vector_search(
    session_id: str,
    user_id: str,
    q_vec: list[float],
    limit: int,
    model_name: str,
) -> list[dict[str, Any]]:
    # 仅比较同模型、同维度的向量。旧索引的模型未知，等待重新向量化。
    with _lock, _conn() as c:
        rows = c.execute("""
            SELECT nv.note_id, nv.vector_json,
                   rn.title, rn.content, rn.ticker, rn.tags_json,
                   rn.created_at, rn.updated_at
            FROM notes_vectors nv
            JOIN research_notes rn ON rn.note_id = nv.note_id
            WHERE rn.session_id = ? AND rn.user_id = ? AND rn.deleted = 0
              AND nv.model_name = ? AND nv.vector_dim = ?
              AND nv.updated_at >= rn.updated_at
        """, (session_id, user_id, model_name, len(q_vec))).fetchall()

    if not rows:
        return []

    scored: list[tuple[float, dict]] = []
    for row in rows:
        note_id, vec_json, title, content, ticker, tags_json, created_at, updated_at = row
        try:
            doc_vec = json_loads_strict(vec_json)
            score = _cosine(q_vec, doc_vec)
            if not math.isfinite(score):
                raise ValueError("non-finite similarity")
        except Exception as exc:
            logger.warning('invalid stored note vector')
            score = 0.0
        try:
            tags = json_loads_strict(tags_json or "[]")
            if not isinstance(tags, list):
                raise ValueError("tags must be a list")
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            logger.warning('invalid stored note tags')
            tags = []
        scored.append((score, {
            "note_id": note_id,
            "title": title,
            "content": content,
            "ticker": ticker,
            "tags": tags,
            "created_at": created_at,
            "updated_at": updated_at,
            "similarity": round(score, 4),
        }))

    scored.sort(key=lambda x: x[0], reverse=True)
    return [item for _, item in scored[:limit]]


def vectorize_all_notes(session_id: str, user_id: str) -> dict[str, int]:
    """补建当前模型缺失或不兼容的笔记索引。"""
    _init()
    embedder = _get_embedder()
    space = (embedder.model_name, embedder.dim) if embedder is not None else None
    model_name, dim = space if space is not None else (None, None)
    with _lock, _conn() as c:
        rows = c.execute("""
            SELECT rn.note_id, rn.title, rn.content
            FROM research_notes rn
            LEFT JOIN notes_vectors nv ON nv.note_id = rn.note_id
            WHERE rn.session_id = ? AND rn.user_id = ? AND rn.deleted = 0
              AND (nv.model_name IS NOT ? OR nv.vector_dim IS NOT ?
                   OR nv.note_id IS NULL OR nv.updated_at < rn.updated_at)
        """, (session_id, user_id, model_name, dim)).fetchall()

    ok = failed = 0
    for note_id, title, content in rows:
        if space is not None and vectorize_note(note_id, title or "", content or "", expected_space=space):
            ok += 1
        else:
            failed += 1
    return {"vectorized": ok, "failed": failed, "total": len(rows)}
