# -*- coding: utf-8 -*-
"""Research Notes Storage Service

为每个 ticker 提供独立的研究笔记本，支持 Markdown 和图片。
"""
from __future__ import annotations

import contextlib
import json
import logging
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

from backend.utils.iso_time import iso_utc_microseconds, utc_microseconds
from backend.utils.strict_json import json_loads_strict

# 数据库路径
_DB_PATH = Path("./data/research_notes.db")
_db_lock = threading.RLock()
logger = logging.getLogger(__name__)


def _parse_tags(value: object) -> list[str]:
    if not value:
        return []
    try:
        parsed = json_loads_strict(value)
        if not isinstance(parsed, list):
            raise ValueError("tags must be a list")
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        logger.warning('invalid stored research note tags')
        return []
    return [tag.strip()[:64] for tag in parsed[:20] if isinstance(tag, str) and tag.strip()]


def _get_conn() -> sqlite3.Connection:
    _DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(_DB_PATH), timeout=30, isolation_level=None)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=30000")
    except BaseException:
        conn.close()
        raise
    return conn


def _ensure_tables(conn: sqlite3.Connection) -> None:
    """确保笔记表存在"""
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS research_notes (
            note_id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            ticker TEXT,
            title TEXT NOT NULL,
            content TEXT DEFAULT '',
            tags_json TEXT DEFAULT '[]',
            deleted INTEGER DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_notes_session_ticker
            ON research_notes(session_id, ticker, updated_at DESC)
            WHERE deleted = 0;

        CREATE INDEX IF NOT EXISTS idx_notes_user
            ON research_notes(user_id, updated_at DESC)
            WHERE deleted = 0;
    """)


@contextlib.contextmanager
def _connect() -> Iterator[sqlite3.Connection]:
    # 裸 Connection 作 with ctxmanager 只提交不关闭，句柄泄漏到外层函数结束
    # （Windows 上还会挡住 os.replace）。保持 with-conn 语义后关闭。
    conn = _get_conn()
    try:
        _ensure_tables(conn)
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def _close_all_connections():
    """关闭所有数据库连接（用于测试清理）"""
    # SQLite 不需要显式关闭连接池，context manager 会自动关闭
    pass


def create_note(
    session_id: str,
    user_id: str,
    title: str,
    content: str = "",
    ticker: Optional[str] = None,
    tags: Optional[list[str]] = None,
) -> str:
    """创建笔记

    Args:
        session_id: 会话 ID
        user_id: 用户 ID
        title: 笔记标题
        content: Markdown 内容
        ticker: 关联标的（可选）
        tags: 标签列表

    Returns:
        note_id
    """
    note_id = f"note_{uuid.uuid4().hex[:12]}"
    now = datetime.now(timezone.utc).isoformat()
    tags_json = json.dumps(tags or [], ensure_ascii=False)

    with _db_lock, _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""
            INSERT INTO research_notes (
                note_id, session_id, user_id, ticker,
                title, content, tags_json,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            note_id, session_id, user_id, ticker,
            title, content, tags_json,
            now, now
        ))
        conn.commit()

    # 异步向量化（失败不影响主流程）
    try:
        from backend.services.notes_rag import vectorize_note as _vn
        if not _vn(note_id, title, content or ""):
            logger.warning('note vectorization failed')
    except Exception:
        # create_note 返回的只是 note_id，没有别的通道告诉调用方"这条笔记
        # 永远不会出现在语义搜索结果里"（project 规则 2）。
        logger.warning('note vectorization failed')

    return note_id


def update_note(
    note_id: str,
    title: Optional[str] = None,
    content: Optional[str] = None,
    tags: Optional[list[str]] = None,
    ticker: Optional[str] = None,
) -> bool:
    """更新笔记

    Args:
        note_id: 笔记 ID
        title: 新标题（可选）
        content: 新内容（可选）
        tags: 新标签列表（可选）
        ticker: 新关联标的（可选）

    Returns:
        更新是否成功
    """
    now = datetime.now(timezone.utc).isoformat()
    updates = []
    params = []

    if title is not None:
        updates.append("title = ?")
        params.append(title)

    if content is not None:
        updates.append("content = ?")
        params.append(content)

    if tags is not None:
        updates.append("tags_json = ?")
        params.append(json.dumps(tags, ensure_ascii=False))

    if ticker is not None:
        updates.append("ticker = ?")
        params.append(ticker)

    if not updates:
        return False

    updates.append("updated_at = ?")
    params.append(now)
    params.append(note_id)

    with _db_lock, _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.execute(
            f"UPDATE research_notes SET {', '.join(updates)} WHERE note_id = ? AND deleted = 0",
            params
        )
        conn.commit()
        updated = cursor.rowcount > 0

    # 重新向量化（失败不影响主流程）
    if updated:
        try:
            note = get_note(note_id)
            if note:
                from backend.services.notes_rag import vectorize_note as _vn
                if not _vn(note_id, note.get("title", ""), note.get("content", "")):
                    logger.warning('note re-vectorization failed')
        except Exception:
            # 同 create_note：重向量化失败必须留痕，否则改完笔记后它的
            # 语义检索命中的还是旧内容且无从排查（项目规则 2）。
            logger.warning('note re-vectorization failed')

    return updated


def delete_note(note_id: str) -> bool:
    """删除笔记（软删除）

    Args:
        note_id: 笔记 ID

    Returns:
        删除是否成功
    """
    now = datetime.now(timezone.utc).isoformat()

    with _db_lock, _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.execute(
            "UPDATE research_notes SET deleted = 1, updated_at = ? WHERE note_id = ? AND deleted = 0",
            (now, note_id)
        )
        conn.commit()
        return cursor.rowcount > 0


def get_note(note_id: str) -> Optional[dict[str, Any]]:
    """获取单条笔记

    Args:
        note_id: 笔记 ID

    Returns:
        笔记字典，如果不存在返回 None
    """
    with _db_lock, _connect() as conn:
        row = conn.execute("""
            SELECT note_id, session_id, user_id, ticker,
                   title, content, tags_json,
                   created_at, updated_at
            FROM research_notes
            WHERE note_id = ? AND deleted = 0
        """, (note_id,)).fetchone()

        if not row:
            return None

        return {
            "note_id": row[0],
            "session_id": row[1],
            "user_id": row[2],
            "ticker": row[3],
            "title": row[4],
            "content": row[5],
            "tags": _parse_tags(row[6]),
            "created_at": row[7],
            "updated_at": row[8],
        }


def list_notes(
    session_id: str,
    user_id: str,
    ticker: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
    *,
    updated_at_range: tuple[datetime | None, datetime | None] | None = None,
) -> list[dict[str, Any]]:
    """列出笔记

    Args:
        session_id: 会话 ID
        user_id: 用户 ID
        ticker: 筛选标的（可选）
        limit: 返回数量限制
        offset: 偏移量
        updated_at_range: 可选的更新时间范围，边界包含在内

    Returns:
        笔记列表（按更新时间倒序）
    """
    sql = """
        SELECT note_id, session_id, user_id, ticker, title, content, tags_json, created_at, updated_at
        FROM research_notes
        WHERE session_id = ? AND user_id = ? AND deleted = 0
    """
    args: list[Any] = [session_id, user_id]
    if ticker:
        sql += " AND ticker = ? COLLATE NOCASE"
        args.append(ticker)
    order = "updated_at"
    if updated_at_range is not None:
        order = "iso_utc_microseconds(updated_at)"
        sql += " AND iso_utc_microseconds(updated_at) IS NOT NULL"
        start, end = updated_at_range
        if start is not None:
            sql += " AND iso_utc_microseconds(updated_at) >= ?"
            args.append(utc_microseconds(start))
        if end is not None:
            sql += " AND iso_utc_microseconds(updated_at) <= ?"
            args.append(utc_microseconds(end))
    sql += f" ORDER BY {order} DESC LIMIT ? OFFSET ?"
    args.extend([limit, offset])

    with _db_lock, _connect() as conn:
        if updated_at_range is not None:
            conn.create_function("iso_utc_microseconds", 1, iso_utc_microseconds, deterministic=True)
        rows = conn.execute(sql, args).fetchall()

        result = []
        for row in rows:
            result.append({
                "note_id": row[0],
                "session_id": row[1],
                "user_id": row[2],
                "ticker": row[3],
                "title": row[4],
                "content": row[5],
                "tags": _parse_tags(row[6]),
                "created_at": row[7],
                "updated_at": row[8],
            })

        return result


def search_notes(
    session_id: str,
    user_id: str,
    query: str,
    limit: int = 20,
    *,
    ticker: Optional[str] = None,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """搜索笔记（标题和内容）

    Args:
        session_id: 会话 ID
        user_id: 用户 ID
        query: 搜索关键词
        limit: 返回数量限制
        ticker: 筛选标的（可选）
        offset: 偏移量

    Returns:
        匹配的笔记列表
    """
    escaped_query = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    search_pattern = f"%{escaped_query}%"

    with _db_lock, _connect() as conn:
        rows = conn.execute("""
            SELECT note_id, session_id, user_id, ticker,
                   title, content, tags_json,
                   created_at, updated_at
            FROM research_notes
            WHERE session_id = ? AND user_id = ?
              AND deleted = 0
              AND (? IS NULL OR ticker = ? COLLATE NOCASE)
              AND (title LIKE ? ESCAPE '\\' OR content LIKE ? ESCAPE '\\')
            ORDER BY updated_at DESC
            LIMIT ? OFFSET ?
        """, (session_id, user_id, ticker or None, ticker or None, search_pattern, search_pattern, limit, offset)).fetchall()

        result = []
        for row in rows:
            result.append({
                "note_id": row[0],
                "session_id": row[1],
                "user_id": row[2],
                "ticker": row[3],
                "title": row[4],
                "content": row[5],
                "tags": _parse_tags(row[6]),
                "created_at": row[7],
                "updated_at": row[8],
            })

        return result


__all__ = [
    "create_note",
    "update_note",
    "delete_note",
    "get_note",
    "list_notes",
    "search_notes",
]
