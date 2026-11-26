# -*- coding: utf-8 -*-
"""Evidence Timeline Service

聚合多个来源的事件，提供统一时间线视图，用于研究过程复盘。
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal, Optional

from backend.services import research_notes
from backend.services.report_index import get_report_index_store
from backend.tools._item import iter_dict_items, text_or
from backend.utils.iso_time import parse_iso_or_none as _parse_iso_or_none
from backend.utils.quote import safe_float, safe_int


EventType = Literal["report", "alert", "note", "risk", "evidence", "watchlist"]


def _format_iso(dt: datetime) -> str:
    """格式化 datetime 为 ISO 字符串"""
    return dt.isoformat()


def _collect_report_events(
    symbol: str,
    session_id: str,
    from_dt: Optional[datetime],
    to_dt: Optional[datetime],
    limit: int,
) -> list[dict[str, Any]]:
    """从报告索引收集事件"""
    store = get_report_index_store()

    reports = store.list_reports(
        session_id=session_id,
        ticker=symbol,
        sort_by="generated_at_desc",
        limit=limit,
        generated_at_range=(from_dt, to_dt),
    )

    events = []
    for report in iter_dict_items(reports):
        if report.get("error") or report.get("success") is False:
            continue
        if not isinstance(report.get("report_id"), str) or not report["report_id"].strip():
            continue
        occurred_at = _parse_iso_or_none(report.get("generated_at"))
        if not occurred_at:
            continue

        # 判断严重度
        quality_state = report.get("quality_state")
        confidence = safe_float(report.get("confidence_score"))
        if confidence is not None and not 0 <= confidence <= 1:
            confidence = None

        severity = "low"
        if quality_state == "block":
            severity = "critical"
        elif quality_state == "warn":
            severity = "high"
        elif confidence and confidence >= 0.8:
            severity = "medium"

        events.append({
            "id": f"report_{report['report_id']}",
            "symbol": symbol,
            "event_type": "report",
            # title/summary 列可空：.get(k, 默认) 只对缺键生效，NULL 值会拿到
            # None → None[:200] 抛 TypeError / "生成报告：None" 漏到 UI。
            "title": f"生成报告：{report.get('title') or '未命名报告'}",
            "summary": text_or(report.get("summary"))[:200],
            "occurred_at": _format_iso(occurred_at),
            "severity": severity,
            "source": "report_index",
            "target_route": f"/reports?report_id={report['report_id']}",
            "related_report_id": report["report_id"],
            "evidence": {
                "confidence": confidence,
                "citation_count": max(0, safe_int(report.get("citation_count"), 0) or 0),
                "freshness_status": report.get("freshness_status"),
                "quality_state": quality_state,
            },
        })

    return events


def _collect_note_events(
    symbol: str,
    session_id: str,
    user_id: str,
    from_dt: Optional[datetime],
    to_dt: Optional[datetime],
    limit: int,
) -> list[dict[str, Any]]:
    """从研究笔记收集事件"""
    notes = research_notes.list_notes(
        session_id=session_id,
        user_id=user_id,
        ticker=symbol,
        limit=limit,
        updated_at_range=(from_dt, to_dt),
    )

    events = []
    for note in iter_dict_items(notes):
        if not isinstance(note.get("note_id"), str) or not note["note_id"].strip():
            continue
        # 使用 updated_at 作为事件时间
        occurred_at = _parse_iso_or_none(note.get("updated_at"))
        if not occurred_at:
            continue

        # 笔记事件通常是中等重要性
        severity = "medium"

        # 如果标签中包含"风险"、"警告"等关键词，提升严重度
        tags = note.get("tags", [])
        if isinstance(tags, str):
            tags = [tags]
        tags = [tag for tag in tags if isinstance(tag, str)] if isinstance(tags, list) else []
        if any(keyword in " ".join(tags).lower() for keyword in ["风险", "警告", "问题", "风控"]):
            severity = "high"

        events.append({
            "id": f"note_{note['note_id']}",
            "symbol": symbol,
            "event_type": "note",
            "title": f"研究笔记：{note.get('title') or '未命名笔记'}",
            "summary": text_or(note.get("content"))[:200],
            "occurred_at": _format_iso(occurred_at),
            "severity": severity,
            "source": "research_notes",
            "target_route": f"/notes?note_id={note['note_id']}",
            "related_note_id": note["note_id"],
        })

    return events


def get_timeline(
    symbol: str,
    session_id: str,
    user_id: str,
    event_type: Optional[EventType] = None,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """获取指定标的的事件时间线

    Args:
        symbol: 股票代码
        session_id: 会话 ID
        user_id: 用户 ID
        event_type: 事件类型过滤（可选）
        from_date: 开始日期（ISO 格式，可选）
        to_date: 结束日期（ISO 格式，可选）
        limit: 返回数量限制

    Returns:
        事件列表，按 occurred_at 倒序排序
    """
    if limit <= 0:
        return []
    # 解析时间范围
    from_dt = _parse_iso_or_none(from_date)
    to_dt = _parse_iso_or_none(to_date)

    # 收集所有事件
    all_events: list[dict[str, Any]] = []

    # 根据 event_type 决定收集哪些来源
    if event_type is None or event_type == "report":
        all_events.extend(_collect_report_events(symbol, session_id, from_dt, to_dt, limit))

    if event_type is None or event_type == "note":
        all_events.extend(_collect_note_events(symbol, session_id, user_id, from_dt, to_dt, limit))

    # TODO: 未来添加更多来源
    # if event_type is None or event_type == "alert":
    #     all_events.extend(_collect_alert_events(symbol, ...))
    # if event_type is None or event_type == "risk":
    #     all_events.extend(_collect_risk_events(symbol, ...))

    # 按 occurred_at 倒序排序
    all_events.sort(key=lambda e: _parse_iso_or_none(e.get("occurred_at")) or datetime.min.replace(tzinfo=timezone.utc), reverse=True)

    # 应用 limit
    return all_events[:limit]
